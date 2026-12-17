//! Pure-Rust POSIX ustar/PAX tar helpers for Layer-2 byte and archive transfer.
//!
//! Keeps `opensol-adapters` dependency-free for Docker `/archive` wrapping,
//! directory-contents normalization, and local directory archive streaming,
//! while enforcing header checksums, truncation checks, and symlink-free
//! component-by-component extraction under the destination root.
//!
//! Symlink policy:
//! - Directory exports (`walk_dir`) skip non-regular, non-directory entries
//!   (such as symlinks inside workspaces) rather than dereferencing targets
//!   outside the exported directory; exporting a symlink directly via
//!   `pack_path` is rejected with `InvalidArgument`.
//! - Single-file and directory extraction (`unpack_single_file`,
//!   `unpack_into_dir`) reject symbolic and hard links (`b'2'`, `b'1'`) with
//!   `InvalidArgument`.

use std::collections::HashMap;
#[cfg(feature = "local")]
use std::{
    fs,
    io::ErrorKind as IoErrorKind,
    path::{Component, Path, PathBuf},
};

use opensol_core::{Error, ErrorKind, Result};

const BLOCK_SIZE: usize = 512;
const MAX_USTAR_NAME: usize = 100;
const MAX_USTAR_OCTAL_SIZE: u64 = 0o77777777777; // ~8 GiB

#[cfg(feature = "local")]
fn map_io_error(error: std::io::Error, backend: &str, operation: &str) -> Error {
    let kind = match error.kind() {
        IoErrorKind::NotFound => ErrorKind::NotFound,
        IoErrorKind::PermissionDenied => ErrorKind::Permission,
        IoErrorKind::AlreadyExists => ErrorKind::Conflict,
        IoErrorKind::InvalidInput | IoErrorKind::IsADirectory | IoErrorKind::NotADirectory => {
            ErrorKind::InvalidArgument
        }
        _ => ErrorKind::Transport,
    };
    Error::new(kind, backend, operation, "filesystem transfer I/O failed")
}

fn pad_to_block(buf: &mut Vec<u8>) {
    let rem = buf.len() % BLOCK_SIZE;
    if rem != 0 {
        buf.resize(buf.len() + (BLOCK_SIZE - rem), 0);
    }
}

fn write_octal(field: &mut [u8], value: u64) {
    let width = field.len().saturating_sub(1);
    let formatted = format!("{value:0width$o}");
    let bytes = formatted.as_bytes();
    let start = bytes.len().saturating_sub(width);
    let slice = &bytes[start..];
    let pad = width.saturating_sub(slice.len());
    for byte in &mut field[..pad] {
        *byte = b'0';
    }
    field[pad..pad + slice.len()].copy_from_slice(slice);
    if !field.is_empty() {
        field[field.len() - 1] = 0;
    }
}

fn build_pax_record(key: &str, value: &str) -> String {
    let suffix = format!(" {key}={value}\n");
    let mut total = suffix.len() + 1;
    loop {
        let len_str = total.to_string();
        let next = len_str.len() + suffix.len();
        if next == total {
            return format!("{len_str}{suffix}");
        }
        total = next;
    }
}

fn build_header(
    name: &str,
    mode: u32,
    size: u64,
    typeflag: u8,
    linkname: Option<&str>,
) -> [u8; BLOCK_SIZE] {
    let mut header = [0u8; BLOCK_SIZE];
    let name_bytes = name.as_bytes();
    let copy_len = name_bytes.len().min(MAX_USTAR_NAME);
    header[..copy_len].copy_from_slice(&name_bytes[..copy_len]);
    write_octal(&mut header[100..108], u64::from(mode & 0o7777));
    write_octal(&mut header[108..116], 0);
    write_octal(&mut header[116..124], 0);
    write_octal(&mut header[124..136], size.min(MAX_USTAR_OCTAL_SIZE));
    write_octal(&mut header[136..148], 0);
    header[148..156].fill(b' ');
    header[156] = typeflag;
    if let Some(link) = linkname {
        let link_bytes = link.as_bytes();
        let link_len = link_bytes.len().min(MAX_USTAR_NAME);
        header[157..157 + link_len].copy_from_slice(&link_bytes[..link_len]);
    }
    header[257..263].copy_from_slice(b"ustar\0");
    header[263..265].copy_from_slice(b"00");
    let checksum: u64 = header.iter().map(|&b| u64::from(b)).sum();
    write_octal(&mut header[148..155], checksum);
    header[155] = b' ';
    header
}

fn append_entry(
    out: &mut Vec<u8>,
    name: &str,
    mode: u32,
    typeflag: u8,
    data: &[u8],
    linkname: Option<&str>,
) {
    let mut pax = String::new();
    if name.len() > MAX_USTAR_NAME {
        pax.push_str(&build_pax_record("path", name));
    }
    if let Some(link) = linkname
        && link.len() > MAX_USTAR_NAME
    {
        pax.push_str(&build_pax_record("linkpath", link));
    }
    let size = data.len() as u64;
    if size > MAX_USTAR_OCTAL_SIZE {
        pax.push_str(&build_pax_record("size", &size.to_string()));
    }
    if !pax.is_empty() {
        let pax_bytes = pax.as_bytes();
        let pax_header = build_header(
            "PaxHeaders.0/entry",
            0o644,
            pax_bytes.len() as u64,
            b'x',
            None,
        );
        out.extend_from_slice(&pax_header);
        out.extend_from_slice(pax_bytes);
        pad_to_block(out);
    }
    let header = build_header(name, mode, size, typeflag, linkname);
    out.extend_from_slice(&header);
    out.extend_from_slice(data);
    pad_to_block(out);
}

fn finish_archive(out: &mut Vec<u8>) {
    out.resize(out.len() + BLOCK_SIZE * 2, 0);
}

#[cfg(feature = "docker")]
pub(crate) fn pack_single_file(name: &str, data: &[u8]) -> Vec<u8> {
    let mut out = Vec::with_capacity(BLOCK_SIZE * 3 + data.len());
    append_entry(&mut out, name, 0o644, b'0', data, None);
    finish_archive(&mut out);
    out
}

#[cfg(feature = "local")]
pub(crate) fn pack_path(path: &Path, backend: &str, operation: &str) -> Result<Vec<u8>> {
    // Strip trailing '/' (while preserving "/") so symlink-to-directory targets are
    // inspected via lstat rather than implicitly dereferenced by the OS, while remembering
    // whether a trailing slash was present so regular files fail with InvalidArgument.
    let (inspect_path, had_trailing_slash) = match path.to_str() {
        Some(raw) => {
            let had_slash = raw.len() > 1 && raw.ends_with('/');
            let trimmed = raw.trim_end_matches('/');
            let resolved = if trimmed.is_empty() && raw.starts_with('/') {
                Path::new("/")
            } else if trimmed.is_empty() {
                path
            } else {
                Path::new(trimmed)
            };
            (resolved, had_slash)
        }
        None => (path, false),
    };
    let meta =
        fs::symlink_metadata(inspect_path).map_err(|e| map_io_error(e, backend, operation))?;
    let mut out = Vec::new();
    if meta.is_file() {
        if had_trailing_slash {
            return Err(Error::invalid(backend, operation, "not a directory"));
        }
        let name = inspect_path
            .file_name()
            .and_then(|n| n.to_str())
            .filter(|n| !n.is_empty())
            .ok_or_else(|| Error::invalid(backend, operation, "invalid file name for archive"))?;
        let data = fs::read(inspect_path).map_err(|e| map_io_error(e, backend, operation))?;
        append_entry(&mut out, name, file_mode(&meta), b'0', &data, None);
    } else if meta.is_dir() {
        walk_dir(inspect_path, Path::new(""), &mut out, backend, operation)?;
    } else {
        return Err(Error::invalid(
            backend,
            operation,
            "archive export only supports regular files and directories",
        ));
    }
    finish_archive(&mut out);
    Ok(out)
}

#[cfg(feature = "local")]
fn walk_dir(
    root: &Path,
    rel: &Path,
    out: &mut Vec<u8>,
    backend: &str,
    operation: &str,
) -> Result<()> {
    let current = if rel.as_os_str().is_empty() {
        root.to_path_buf()
    } else {
        root.join(rel)
    };
    let mut entries: Vec<_> = fs::read_dir(&current)
        .map_err(|e| map_io_error(e, backend, operation))?
        .collect::<std::io::Result<Vec<_>>>()
        .map_err(|e| map_io_error(e, backend, operation))?;
    entries.sort_by_key(|entry| entry.file_name());
    for entry in entries {
        let name = entry.file_name();
        let Some(name_str) = name.to_str() else {
            return Err(Error::invalid(
                backend,
                operation,
                "archive path must be valid UTF-8",
            ));
        };
        let entry_rel = rel.join(name_str);
        let rel_str = entry_rel.to_string_lossy().replace('\\', "/");
        let meta =
            fs::symlink_metadata(entry.path()).map_err(|e| map_io_error(e, backend, operation))?;
        let file_type = meta.file_type();
        if file_type.is_dir() {
            let dir_name = if rel_str.ends_with('/') {
                rel_str
            } else {
                format!("{rel_str}/")
            };
            append_entry(out, &dir_name, file_mode(&meta), b'5', &[], None);
            walk_dir(root, &entry_rel, out, backend, operation)?;
        } else if file_type.is_file() {
            let data = fs::read(entry.path()).map_err(|e| map_io_error(e, backend, operation))?;
            append_entry(out, &rel_str, file_mode(&meta), b'0', &data, None);
        }
    }
    Ok(())
}

#[cfg(feature = "local")]
fn file_mode(meta: &fs::Metadata) -> u32 {
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        meta.permissions().mode() & 0o7777
    }
    #[cfg(not(unix))]
    {
        if meta.is_dir() { 0o755 } else { 0o644 }
    }
}

struct TarEntry<'a> {
    path: String,
    mode: u32,
    typeflag: u8,
    data: &'a [u8],
    linkname: Option<String>,
}

fn parse_cstr(bytes: &[u8]) -> String {
    let end = bytes.iter().position(|&b| b == 0).unwrap_or(bytes.len());
    String::from_utf8_lossy(&bytes[..end]).into_owned()
}

fn parse_octal(bytes: &[u8], backend: &str, operation: &str) -> Result<u64> {
    let end = bytes.iter().position(|&b| b == 0).unwrap_or(bytes.len());
    let text = std::str::from_utf8(&bytes[..end]).map_err(|_| {
        Error::new(
            ErrorKind::Backend,
            backend,
            operation,
            "invalid tar octal field",
        )
    })?;
    let trimmed = text.trim_matches(|c: char| c.is_ascii_whitespace());
    if trimmed.is_empty() {
        return Ok(0);
    }
    if !trimmed.bytes().all(|b| matches!(b, b'0'..=b'7')) {
        return Err(Error::new(
            ErrorKind::Backend,
            backend,
            operation,
            "invalid tar octal field",
        ));
    }
    u64::from_str_radix(trimmed, 8).map_err(|_| {
        Error::new(
            ErrorKind::Backend,
            backend,
            operation,
            "invalid tar octal field",
        )
    })
}

fn parse_checksum_octal(bytes: &[u8], backend: &str, operation: &str) -> Result<u64> {
    let end = bytes.iter().position(|&b| b == 0).unwrap_or(bytes.len());
    let text = std::str::from_utf8(&bytes[..end]).map_err(|_| {
        Error::new(
            ErrorKind::Backend,
            backend,
            operation,
            "invalid tar header checksum",
        )
    })?;
    let trimmed = text.trim_matches(|c: char| c.is_ascii_whitespace());
    if trimmed.is_empty() || !trimmed.bytes().all(|b| matches!(b, b'0'..=b'7')) {
        return Err(Error::new(
            ErrorKind::Backend,
            backend,
            operation,
            "invalid tar header checksum",
        ));
    }
    u64::from_str_radix(trimmed, 8).map_err(|_| {
        Error::new(
            ErrorKind::Backend,
            backend,
            operation,
            "invalid tar header checksum",
        )
    })
}

fn parse_tar_number(bytes: &[u8], backend: &str, operation: &str) -> Result<u64> {
    if let Some(&first) = bytes.first()
        && (first & 0x80) != 0
    {
        if (first & 0x40) != 0 {
            return Err(Error::new(
                ErrorKind::Backend,
                backend,
                operation,
                "invalid negative GNU base-256 tar field",
            ));
        }
        let mut value = u64::from(first & 0x7f);
        for &byte in &bytes[1..] {
            value = value
                .checked_mul(256)
                .and_then(|shifted| shifted.checked_add(u64::from(byte)))
                .ok_or_else(|| {
                    Error::new(
                        ErrorKind::Backend,
                        backend,
                        operation,
                        "GNU base-256 tar field overflow",
                    )
                })?;
        }
        return Ok(value);
    }
    parse_octal(bytes, backend, operation)
}

fn verify_header_checksum(header: &[u8], backend: &str, operation: &str) -> Result<()> {
    let stored = parse_checksum_octal(&header[148..156], backend, operation)?;
    let mut unsigned_sum: u64 = 0;
    let mut signed_sum: i64 = 0;
    for (idx, &byte) in header.iter().enumerate() {
        let effective = if (148..156).contains(&idx) {
            b' '
        } else {
            byte
        };
        unsigned_sum += u64::from(effective);
        signed_sum += i64::from(effective as i8);
    }
    let signed_matches = u64::try_from(signed_sum).is_ok_and(|value| value == stored);
    if stored == unsigned_sum || signed_matches {
        Ok(())
    } else {
        Err(Error::new(
            ErrorKind::Backend,
            backend,
            operation,
            "invalid tar header checksum",
        ))
    }
}

fn parse_pax_headers(
    data: &[u8],
    backend: &str,
    operation: &str,
) -> Result<HashMap<String, Vec<u8>>> {
    let mut map = HashMap::new();
    let mut cursor = data;
    while !cursor.is_empty() {
        let Some(space) = cursor.iter().position(|&b| b == b' ') else {
            return Err(Error::new(
                ErrorKind::Backend,
                backend,
                operation,
                "malformed PAX extended header",
            ));
        };
        let len_str = std::str::from_utf8(&cursor[..space]).map_err(|_| {
            Error::new(
                ErrorKind::Backend,
                backend,
                operation,
                "invalid UTF-8 in PAX header length",
            )
        })?;
        if len_str.is_empty() || !len_str.bytes().all(|b| b.is_ascii_digit()) {
            return Err(Error::new(
                ErrorKind::Backend,
                backend,
                operation,
                "invalid PAX record length",
            ));
        }
        let len = len_str.parse::<usize>().map_err(|_| {
            Error::new(
                ErrorKind::Backend,
                backend,
                operation,
                "invalid PAX record length",
            )
        })?;
        if len == 0 || len > cursor.len() || len <= space + 1 {
            return Err(Error::new(
                ErrorKind::Backend,
                backend,
                operation,
                "truncated or out-of-bounds PAX record",
            ));
        }
        let record = &cursor[space + 1..len];
        let Some(trimmed) = record.strip_suffix(b"\n") else {
            return Err(Error::new(
                ErrorKind::Backend,
                backend,
                operation,
                "PAX record missing trailing newline",
            ));
        };
        let Some(eq) = trimmed.iter().position(|&b| b == b'=') else {
            return Err(Error::new(
                ErrorKind::Backend,
                backend,
                operation,
                "PAX record missing key=value separator",
            ));
        };
        if eq == 0 {
            return Err(Error::new(
                ErrorKind::Backend,
                backend,
                operation,
                "PAX record has empty key",
            ));
        }
        let key = std::str::from_utf8(&trimmed[..eq])
            .map_err(|_| {
                Error::new(
                    ErrorKind::Backend,
                    backend,
                    operation,
                    "invalid UTF-8 in PAX key",
                )
            })?
            .to_owned();
        let val = trimmed[eq + 1..].to_vec();
        map.insert(key, val);
        cursor = &cursor[len..];
    }
    Ok(map)
}

fn parse_pax_utf8(bytes: &[u8], backend: &str, operation: &str) -> Result<String> {
    std::str::from_utf8(bytes).map(str::to_owned).map_err(|_| {
        Error::new(
            ErrorKind::Backend,
            backend,
            operation,
            "invalid UTF-8 in PAX header",
        )
    })
}

fn parse_ustar_path(header: &[u8]) -> String {
    let name = parse_cstr(&header[..100]);
    // Only POSIX ustar ("ustar\0") stores a path prefix at bytes 345..500;
    // old-GNU ("ustar ") reuses that region for atime/ctime/sparse metadata.
    let is_posix_ustar = &header[257..263] == b"ustar\0";
    let prefix = if is_posix_ustar {
        parse_cstr(&header[345..500])
    } else {
        String::new()
    };
    if prefix.is_empty() {
        name
    } else {
        format!("{prefix}/{name}")
    }
}

fn parse_ustar_linkname(header: &[u8]) -> Option<String> {
    let raw_link = parse_cstr(&header[157..257]);
    if raw_link.is_empty() {
        None
    } else {
        Some(raw_link)
    }
}

fn parse_tar<'a>(bytes: &'a [u8], backend: &str, operation: &str) -> Result<Vec<TarEntry<'a>>> {
    if bytes.len() < BLOCK_SIZE {
        return Err(Error::new(
            ErrorKind::Backend,
            backend,
            operation,
            "truncated tar archive",
        ));
    }
    let mut entries = Vec::new();
    let mut offset = 0usize;
    let mut pending_pax: HashMap<String, Option<Vec<u8>>> = HashMap::new();
    let mut global_pax: HashMap<String, Vec<u8>> = HashMap::new();
    let mut has_pending_pax = false;
    let mut has_pending_global_pax = false;
    let mut pending_gnu_long_name: Option<String> = None;
    let mut pending_gnu_long_link: Option<String> = None;
    let mut saw_eof = false;

    while offset + BLOCK_SIZE <= bytes.len() {
        let header = &bytes[offset..offset + BLOCK_SIZE];
        if header.iter().all(|&b| b == 0) {
            if has_pending_pax
                || has_pending_global_pax
                || !pending_pax.is_empty()
                || pending_gnu_long_name.is_some()
                || pending_gnu_long_link.is_some()
            {
                return Err(Error::new(
                    ErrorKind::Backend,
                    backend,
                    operation,
                    "dangling tar metadata header before EOF",
                ));
            }
            saw_eof = true;
            break;
        }
        verify_header_checksum(header, backend, operation)?;
        offset += BLOCK_SIZE;

        let typeflag = header[156];
        let is_meta_block = matches!(typeflag, b'x' | b'g' | b'L' | b'K');
        let size_u64 = if !is_meta_block {
            let effective_pax_size = match pending_pax.get("size") {
                Some(Some(bytes)) => Some(bytes.as_slice()),
                Some(None) => None, // POSIX `<len> size=\n` masks global_pax
                None => global_pax.get("size").map(Vec::as_slice),
            };
            if let Some(pax_size_bytes) = effective_pax_size {
                let pax_size = parse_pax_utf8(pax_size_bytes, backend, operation)?;
                if pax_size.is_empty() || !pax_size.bytes().all(|b| b.is_ascii_digit()) {
                    return Err(Error::new(
                        ErrorKind::Backend,
                        backend,
                        operation,
                        "invalid PAX size header",
                    ));
                }
                pax_size.parse::<u64>().map_err(|_| {
                    Error::new(
                        ErrorKind::Backend,
                        backend,
                        operation,
                        "invalid PAX size header",
                    )
                })?
            } else {
                parse_tar_number(&header[124..136], backend, operation)?
            }
        } else {
            parse_tar_number(&header[124..136], backend, operation)?
        };
        let size = usize::try_from(size_u64).map_err(|_| {
            Error::new(
                ErrorKind::Backend,
                backend,
                operation,
                "tar entry size exceeds platform bounds",
            )
        })?;
        let padded = size.checked_next_multiple_of(BLOCK_SIZE).ok_or_else(|| {
            Error::new(
                ErrorKind::Backend,
                backend,
                operation,
                "tar entry size overflow",
            )
        })?;
        if offset
            .checked_add(padded)
            .is_none_or(|end| end > bytes.len())
        {
            return Err(Error::new(
                ErrorKind::Backend,
                backend,
                operation,
                "truncated tar archive entry",
            ));
        }
        let data = &bytes[offset..offset + size];
        offset += padded;

        if typeflag == b'x' {
            for (key, val) in parse_pax_headers(data, backend, operation)? {
                if val.is_empty() {
                    pending_pax.insert(key, None);
                } else {
                    pending_pax.insert(key, Some(val));
                }
            }
            has_pending_pax = true;
            continue;
        }
        if typeflag == b'g' {
            for (key, val) in parse_pax_headers(data, backend, operation)? {
                if val.is_empty() {
                    global_pax.remove(&key);
                } else {
                    global_pax.insert(key, val);
                }
            }
            has_pending_global_pax = true;
            continue;
        }
        if typeflag == b'L' {
            pending_gnu_long_name = Some(parse_cstr(data));
            continue;
        }
        if typeflag == b'K' {
            pending_gnu_long_link = Some(parse_cstr(data));
            continue;
        }

        let mode = (parse_tar_number(&header[100..108], backend, operation)? & 0o7777) as u32;
        let path = match pending_pax.remove("path") {
            Some(Some(pax_path)) => {
                pending_gnu_long_name = None;
                parse_pax_utf8(&pax_path, backend, operation)?
            }
            Some(None) => {
                // POSIX zero-length `path=` masks global_pax -> fall back to GNU/ustar header.
                pending_gnu_long_name
                    .take()
                    .unwrap_or_else(|| parse_ustar_path(header))
            }
            None => {
                if let Some(gnu_name) = pending_gnu_long_name.take() {
                    gnu_name
                } else if let Some(global_path) = global_pax.get("path") {
                    parse_pax_utf8(global_path, backend, operation)?
                } else {
                    parse_ustar_path(header)
                }
            }
        };
        let linkname = match pending_pax.remove("linkpath") {
            Some(Some(pax_link)) => {
                pending_gnu_long_link = None;
                Some(parse_pax_utf8(&pax_link, backend, operation)?)
            }
            Some(None) => {
                // POSIX zero-length `linkpath=` masks global_pax -> fall back to GNU/ustar header.
                pending_gnu_long_link
                    .take()
                    .or_else(|| parse_ustar_linkname(header))
            }
            None => {
                if let Some(gnu_link) = pending_gnu_long_link.take() {
                    Some(gnu_link)
                } else if let Some(global_link) = global_pax.get("linkpath") {
                    Some(parse_pax_utf8(global_link, backend, operation)?)
                } else {
                    parse_ustar_linkname(header)
                }
            }
        };
        pending_pax.clear();
        has_pending_pax = false;
        has_pending_global_pax = false;
        entries.push(TarEntry {
            path,
            mode,
            typeflag,
            data,
            linkname,
        });
    }

    if !saw_eof {
        return Err(Error::new(
            ErrorKind::Backend,
            backend,
            operation,
            "truncated tar archive missing EOF block",
        ));
    }
    Ok(entries)
}

#[cfg(feature = "docker")]
pub(crate) fn unpack_single_file(bytes: &[u8], backend: &str, operation: &str) -> Result<Vec<u8>> {
    let entries = parse_tar(bytes, backend, operation)?;
    for entry in entries {
        if entry.typeflag == b'0' || entry.typeflag == 0 {
            return Ok(entry.data.to_vec());
        }
        if entry.typeflag == b'5' {
            return Err(Error::invalid(
                backend,
                operation,
                "target path is a directory, not a regular file",
            ));
        }
        if entry.typeflag == b'2' || entry.typeflag == b'1' {
            return Err(Error::invalid(
                backend,
                operation,
                "target path is a link, not a regular file",
            ));
        }
    }
    Err(Error::new(
        ErrorKind::NotFound,
        backend,
        operation,
        "archive contained no regular file entry",
    ))
}

/// Normalizes a Docker Engine `GET /containers/{id}/archive` tar stream so
/// directory exports contain relative directory contents (matching `local` and
/// `ssh`), preventing workspace path doubling (`/workspace/workspace/...`) when
/// re-importing into the target directory and exposing top-level subdirectories
/// cleanly to downstream archive filters. Regular-file archives, links, and
/// root exports without a matching basename prefix are preserved faithfully.
#[cfg(feature = "docker")]
pub(crate) fn normalize_docker_archive(
    bytes: &[u8],
    export_path: &str,
    backend: &str,
    operation: &str,
) -> Result<Vec<u8>> {
    let entries = parse_tar(bytes, backend, operation)?;
    let Some(first) = entries.first() else {
        return Ok(bytes.to_vec());
    };
    if first.typeflag != b'5' {
        return Ok(bytes.to_vec());
    }
    let expected_base = export_path
        .trim_end_matches('/')
        .rsplit('/')
        .next()
        .filter(|segment| !segment.is_empty() && *segment != ".");
    let raw_first = first.path.trim_start_matches("./");
    let root_prefix = if raw_first.is_empty() || raw_first == "." {
        None
    } else {
        let dir_name = raw_first.trim_end_matches('/');
        if expected_base != Some(dir_name) {
            return Ok(bytes.to_vec());
        }
        Some(format!("{dir_name}/"))
    };

    let all_nested = entries.iter().skip(1).all(|entry| {
        let normalized = entry.path.trim_start_matches("./");
        match &root_prefix {
            Some(prefix) => normalized.starts_with(prefix.as_str()),
            None => true,
        }
    });
    if !all_nested {
        return Ok(bytes.to_vec());
    }

    let mut out = Vec::with_capacity(bytes.len());
    for entry in entries.into_iter().skip(1) {
        let normalized = entry.path.trim_start_matches("./");
        let stripped = match &root_prefix {
            Some(prefix) => normalized
                .strip_prefix(prefix.as_str())
                .unwrap_or(normalized),
            None => normalized,
        };
        if stripped.is_empty() || stripped == "." || stripped == "./" {
            continue;
        }
        if matches!(entry.typeflag, b'0' | 0 | b'5' | b'1' | b'2') {
            let tf = if entry.typeflag == 0 {
                b'0'
            } else {
                entry.typeflag
            };
            let adjusted_link = if tf == b'1' {
                entry.linkname.as_deref().map(|link| {
                    let norm_link = link.trim_start_matches("./");
                    match &root_prefix {
                        Some(prefix) => norm_link
                            .strip_prefix(prefix.as_str())
                            .unwrap_or(link)
                            .to_string(),
                        None => norm_link.to_string(),
                    }
                })
            } else {
                entry.linkname
            };
            append_entry(
                &mut out,
                stripped,
                entry.mode,
                tf,
                entry.data,
                adjusted_link.as_deref(),
            );
        }
    }
    finish_archive(&mut out);
    Ok(out)
}

#[cfg(feature = "local")]
fn sanitize_relative_path(raw: &str, backend: &str, operation: &str) -> Result<Option<PathBuf>> {
    if raw.contains('\0') || raw.contains('\\') {
        return Err(Error::invalid(
            backend,
            operation,
            "archive entry path contains forbidden characters",
        ));
    }
    let trimmed = raw.trim_start_matches("./");
    if trimmed.is_empty() || trimmed == "." {
        return Ok(None);
    }
    let candidate = Path::new(trimmed);
    let mut clean = PathBuf::new();
    for component in candidate.components() {
        match component {
            Component::Normal(part) => clean.push(part),
            Component::CurDir => {}
            Component::ParentDir | Component::RootDir | Component::Prefix(_) => {
                return Err(Error::invalid(
                    backend,
                    operation,
                    "archive entry escapes destination directory",
                ));
            }
        }
    }
    if clean.as_os_str().is_empty() {
        Ok(None)
    } else {
        Ok(Some(clean))
    }
}

/// Walks and creates `rel_dir` one component at a time under `canonical_root`,
/// rejecting any pre-existing symlink before creating child directories.
#[cfg(feature = "local")]
fn ensure_safe_dir(
    canonical_root: &Path,
    rel_dir: &Path,
    backend: &str,
    operation: &str,
) -> Result<PathBuf> {
    let mut current = canonical_root.to_path_buf();
    for component in rel_dir.components() {
        let Component::Normal(part) = component else {
            return Err(Error::invalid(
                backend,
                operation,
                "archive entry escapes destination directory",
            ));
        };
        current.push(part);
        match fs::symlink_metadata(&current) {
            Ok(meta) => {
                if meta.file_type().is_symlink() {
                    return Err(Error::invalid(
                        backend,
                        operation,
                        "refusing to traverse symlink in destination directory",
                    ));
                }
                if !meta.is_dir() {
                    return Err(Error::invalid(
                        backend,
                        operation,
                        "archive directory path collides with existing file",
                    ));
                }
            }
            Err(error) if error.kind() == IoErrorKind::NotFound => {
                fs::create_dir(&current).map_err(|e| map_io_error(e, backend, operation))?;
            }
            Err(error) => return Err(map_io_error(error, backend, operation)),
        }
    }
    let resolved = fs::canonicalize(&current).map_err(|e| map_io_error(e, backend, operation))?;
    if !resolved.starts_with(canonical_root) {
        return Err(Error::invalid(
            backend,
            operation,
            "archive entry escapes destination directory",
        ));
    }
    Ok(resolved)
}

#[cfg(feature = "local")]
fn apply_unix_mode(path: &Path, mode: u32, is_dir: bool) {
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        if mode != 0 {
            let effective = if is_dir {
                (mode & 0o777) | 0o700
            } else {
                mode & 0o777
            };
            let _ = fs::set_permissions(path, fs::Permissions::from_mode(effective));
        }
    }
    #[cfg(not(unix))]
    {
        let _ = (path, mode, is_dir);
    }
}

#[cfg(feature = "local")]
pub(crate) fn unpack_into_dir(
    dest_dir: &Path,
    bytes: &[u8],
    backend: &str,
    operation: &str,
) -> Result<()> {
    let entries = parse_tar(bytes, backend, operation)?;
    let mut validated: Vec<(Option<PathBuf>, TarEntry<'_>)> = Vec::with_capacity(entries.len());
    for entry in entries {
        let rel = sanitize_relative_path(&entry.path, backend, operation)?;
        match entry.typeflag {
            b'5' | b'0' | 0 => validated.push((rel, entry)),
            b'2' | b'1' => {
                return Err(Error::invalid(
                    backend,
                    operation,
                    "symbolic and hard links are not supported in archive extraction",
                ));
            }
            _ => {
                return Err(Error::invalid(
                    backend,
                    operation,
                    "unsupported tar entry type in archive",
                ));
            }
        }
    }
    fs::create_dir_all(dest_dir).map_err(|e| map_io_error(e, backend, operation))?;
    let canonical_root =
        fs::canonicalize(dest_dir).map_err(|e| map_io_error(e, backend, operation))?;
    for (rel, entry) in validated {
        let Some(rel) = rel else {
            continue;
        };
        match entry.typeflag {
            b'5' => {
                let dir_path = ensure_safe_dir(&canonical_root, &rel, backend, operation)?;
                apply_unix_mode(&dir_path, entry.mode, true);
            }
            b'0' | 0 => {
                let parent_dir = match rel.parent() {
                    Some(parent) if !parent.as_os_str().is_empty() => {
                        ensure_safe_dir(&canonical_root, parent, backend, operation)?
                    }
                    _ => canonical_root.clone(),
                };
                let Some(file_name) = rel.file_name() else {
                    continue;
                };
                let target = parent_dir.join(file_name);
                if let Ok(meta) = fs::symlink_metadata(&target) {
                    if meta.file_type().is_symlink() {
                        return Err(Error::invalid(
                            backend,
                            operation,
                            "refusing to write through symlink in destination directory",
                        ));
                    }
                    if meta.is_dir() {
                        return Err(Error::invalid(
                            backend,
                            operation,
                            "archive file path collides with existing directory",
                        ));
                    }
                }
                fs::write(&target, entry.data).map_err(|e| map_io_error(e, backend, operation))?;
                apply_unix_mode(&target, entry.mode, false);
            }
            _ => unreachable!("pre-validated tar entry type"),
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn checksum_eof_and_truncation_are_enforced() {
        let mut tar = Vec::new();
        append_entry(&mut tar, "hello.txt", 0o755, b'0', b"world", None);
        finish_archive(&mut tar);

        // Truncated header (< 512 bytes) fails.
        assert!(parse_tar(&tar[..100], "test", "unpack").is_err());
        // Truncated entry padding fails.
        assert!(parse_tar(&tar[..BLOCK_SIZE + 5], "test", "unpack").is_err());
        // Missing EOF zero block fails.
        assert!(parse_tar(&tar[..BLOCK_SIZE * 2], "test", "unpack").is_err());
        // Corrupted checksum fails.
        let mut bad = tar.clone();
        bad[0] = b'X';
        assert!(parse_tar(&bad, "test", "unpack").is_err());

        // Dangling PAX or GNU long-name block before EOF fails.
        let mut dangling_pax = Vec::new();
        let pax_payload = build_pax_record("path", "orphan.txt");
        dangling_pax.extend_from_slice(&build_header(
            "PaxHeaders.0/e",
            0o644,
            pax_payload.len() as u64,
            b'x',
            None,
        ));
        dangling_pax.extend_from_slice(pax_payload.as_bytes());
        pad_to_block(&mut dangling_pax);
        finish_archive(&mut dangling_pax);
        assert!(parse_tar(&dangling_pax, "test", "unpack").is_err());

        let mut dangling_gnu = Vec::new();
        let gnu_name = b"orphan.txt\0";
        dangling_gnu.extend_from_slice(&build_header(
            "././@LongLink",
            0o644,
            gnu_name.len() as u64,
            b'L',
            None,
        ));
        dangling_gnu.extend_from_slice(gnu_name);
        pad_to_block(&mut dangling_gnu);
        finish_archive(&mut dangling_gnu);
        assert!(parse_tar(&dangling_gnu, "test", "unpack").is_err());

        // Malformed PAX record fails instead of silently breaking.
        let mut bad_pax = Vec::new();
        let corrupt = b"999 badpax";
        bad_pax.extend_from_slice(&build_header(
            "PaxHeaders.0/bad",
            0o644,
            corrupt.len() as u64,
            b'x',
            None,
        ));
        bad_pax.extend_from_slice(corrupt);
        pad_to_block(&mut bad_pax);
        append_entry(&mut bad_pax, "f.txt", 0o644, b'0', b"x", None);
        finish_archive(&mut bad_pax);
        assert!(parse_tar(&bad_pax, "test", "unpack").is_err());

        let parsed = parse_tar(&tar, "test", "unpack").expect("valid tar");
        assert_eq!(parsed.len(), 1);
        assert_eq!(parsed[0].path, "hello.txt");
        assert_eq!(parsed[0].mode, 0o755);
        assert_eq!(parsed[0].data, b"world");
    }

    #[test]
    fn pax_gnu_long_name_and_base256_size_work_cleanly() {
        let mut tar = Vec::new();
        // 1. Standalone GNU 'L' long name.
        let standalone_gnu = b"very/long/standalone/gnu-name.txt\0";
        tar.extend_from_slice(&build_header(
            "././@LongLink",
            0o644,
            standalone_gnu.len() as u64,
            b'L',
            None,
        ));
        tar.extend_from_slice(standalone_gnu);
        pad_to_block(&mut tar);
        append_entry(&mut tar, "short.txt", 0o644, b'0', b"gnu", None);

        // 2. GNU long name overridden by PAX path + size, with base-256 size field.
        let stale_gnu = b"stale-gnu-name.txt\0";
        tar.extend_from_slice(&build_header(
            "././@LongLink",
            0o644,
            stale_gnu.len() as u64,
            b'L',
            None,
        ));
        tar.extend_from_slice(stale_gnu);
        pad_to_block(&mut tar);

        let pax_payload = format!(
            "{}{}",
            build_pax_record("path", "pax-wins.txt"),
            build_pax_record("size", "4")
        );
        tar.extend_from_slice(&build_header(
            "PaxHeaders.0/e",
            0o644,
            pax_payload.len() as u64,
            b'x',
            None,
        ));
        tar.extend_from_slice(pax_payload.as_bytes());
        pad_to_block(&mut tar);

        let mut hdr = build_header("fallback.txt", 0o644, 0, b'0', None);
        hdr[124..136].fill(0);
        hdr[124] = 0x80;
        hdr[135] = 4;
        hdr[148..156].fill(b' ');
        let sum: u64 = hdr.iter().map(|&b| u64::from(b)).sum();
        write_octal(&mut hdr[148..155], sum);
        hdr[155] = b' ';
        tar.extend_from_slice(&hdr);
        tar.extend_from_slice(b"data");
        pad_to_block(&mut tar);

        // 3. Multi-byte GNU base-256 size without PAX override (515 = 0x0203 bytes).
        let payload_b256 = vec![b'Z'; 515];
        let mut b256 = build_header("base256.txt", 0o644, 0, b'0', None);
        b256[124..136].fill(0);
        b256[124] = 0x80;
        b256[134] = 0x02;
        b256[135] = 0x03;
        b256[148..156].fill(b' ');
        let sum2: u64 = b256.iter().map(|&b| u64::from(b)).sum();
        write_octal(&mut b256[148..155], sum2);
        b256[155] = b' ';
        tar.extend_from_slice(&b256);
        tar.extend_from_slice(&payload_b256);
        pad_to_block(&mut tar);

        // Following entry must NOT inherit stale GNU long name or PAX size.
        append_entry(&mut tar, "next.txt", 0o644, b'0', b"ok", None);
        finish_archive(&mut tar);

        let parsed = parse_tar(&tar, "test", "unpack").expect("parse with pax & gnu");
        assert_eq!(parsed.len(), 4);
        assert_eq!(parsed[0].path, "very/long/standalone/gnu-name.txt");
        assert_eq!(parsed[0].data, b"gnu");
        assert_eq!(parsed[1].path, "pax-wins.txt");
        assert_eq!(parsed[1].data, b"data");
        assert_eq!(parsed[2].path, "base256.txt");
        assert_eq!(parsed[2].data, payload_b256.as_slice());
        assert_eq!(parsed[3].path, "next.txt");
        assert_eq!(parsed[3].data, b"ok");

        // 4. GNU base-256 overflow (>= 2^64) MUST error rather than silently wrapping.
        let overflow_bytes = [0x80, 0x01, 0, 0, 0, 0, 0, 0, 0, 0, 0, 5];
        assert!(parse_tar_number(&overflow_bytes, "test", "unpack").is_err());

        // 5. Negative GNU base-256 (0x40 sign bit set) MUST be rejected specifically as negative
        //    (8-byte input avoids hitting 64-bit overflow first).
        let neg_bytes = [0xff; 8];
        let neg_err = parse_tar_number(&neg_bytes, "test", "unpack").unwrap_err();
        assert!(
            neg_err.message.contains("negative"),
            "unexpected error: {neg_err}"
        );

        // 6. Octal fields reject leading '+' sign.
        assert!(parse_octal(b"+000010\0", "test", "unpack").is_err());

        // 7. Blank/all-zero checksum MUST be rejected even if signed_sum == 0!
        // With header[148..156] treated as spaces (8 * 32 = 256), placing two 0x80 bytes
        // (-128 each as i8) elsewhere yields signed_sum == 0.
        let mut crafted = [0u8; BLOCK_SIZE];
        crafted[0] = 0x80;
        crafted[1] = 0x80;
        assert!(verify_header_checksum(&crafted, "test", "unpack").is_err());
        let mut space_cksum = crafted;
        space_cksum[148..156].fill(b' ');
        assert!(verify_header_checksum(&space_cksum, "test", "unpack").is_err());

        // 8. Empty b'x' and b'g' headers before EOF are rejected as dangling metadata.
        for meta_flag in *b"xg" {
            let mut dangling = Vec::new();
            dangling.extend_from_slice(&build_header("meta", 0o644, 0, meta_flag, None));
            finish_archive(&mut dangling);
            assert!(parse_tar(&dangling, "test", "unpack").is_err());
        }

        // 9. PAX rejects leading '+' in length/size and invalid UTF-8 in key/path/linkpath
        //    (exact record byte lengths so parser reaches the UTF-8 checks rather than truncation).
        assert!(parse_pax_headers(b"+11 path=a\n", "test", "unpack").is_err());
        let bad_key_err = parse_pax_headers(b"10 \xffkey=a\n", "test", "unpack").unwrap_err();
        assert!(
            bad_key_err.message.contains("UTF-8"),
            "expected UTF-8 error for PAX key, got: {bad_key_err}"
        );
        let mut bad_pax_size = Vec::new();
        let plus_size = b"11 size=+4\n";
        bad_pax_size.extend_from_slice(&build_header(
            "PaxHeaders/s",
            0o644,
            plus_size.len() as u64,
            b'x',
            None,
        ));
        bad_pax_size.extend_from_slice(plus_size);
        pad_to_block(&mut bad_pax_size);
        append_entry(&mut bad_pax_size, "f.txt", 0o644, b'0', b"data", None);
        finish_archive(&mut bad_pax_size);
        assert!(parse_tar(&bad_pax_size, "test", "unpack").is_err());

        let mut bad_pax_path = Vec::new();
        let invalid_utf8_path = b"11 path=\xff\xfe\n";
        bad_pax_path.extend_from_slice(&build_header(
            "PaxHeaders/p",
            0o644,
            invalid_utf8_path.len() as u64,
            b'x',
            None,
        ));
        bad_pax_path.extend_from_slice(invalid_utf8_path);
        pad_to_block(&mut bad_pax_path);
        append_entry(&mut bad_pax_path, "f.txt", 0o644, b'0', b"data", None);
        finish_archive(&mut bad_pax_path);
        let bad_path_err = parse_tar(&bad_pax_path, "test", "unpack")
            .err()
            .expect("invalid UTF-8 PAX path fails");
        assert!(
            bad_path_err.message.contains("UTF-8"),
            "expected UTF-8 error for PAX path, got: {bad_path_err}"
        );

        let mut bad_pax_link = Vec::new();
        let invalid_utf8_link = b"15 linkpath=\xff\xfe\n";
        bad_pax_link.extend_from_slice(&build_header(
            "PaxHeaders/l",
            0o644,
            invalid_utf8_link.len() as u64,
            b'x',
            None,
        ));
        bad_pax_link.extend_from_slice(invalid_utf8_link);
        pad_to_block(&mut bad_pax_link);
        append_entry(&mut bad_pax_link, "lnk", 0o777, b'2', b"", Some("ok"));
        finish_archive(&mut bad_pax_link);
        let bad_link_err = parse_tar(&bad_pax_link, "test", "unpack")
            .err()
            .expect("invalid UTF-8 PAX linkpath fails");
        assert!(
            bad_link_err.message.contains("UTF-8"),
            "expected UTF-8 error for PAX linkpath, got: {bad_link_err}"
        );

        // 10. b'g' global PAX defaults persist across subsequent entries unless overridden by b'x'.
        let mut global_tar = Vec::new();
        let g_rec = b"18 linkpath=g_tgt\n";
        global_tar.extend_from_slice(&build_header(
            "PaxHeaders/g",
            0o644,
            g_rec.len() as u64,
            b'g',
            None,
        ));
        global_tar.extend_from_slice(g_rec);
        pad_to_block(&mut global_tar);
        append_entry(&mut global_tar, "l1", 0o777, b'2', b"", Some("hdr_ignored"));
        let x_rec = b"18 linkpath=x_tgt\n";
        global_tar.extend_from_slice(&build_header(
            "PaxHeaders/x",
            0o644,
            x_rec.len() as u64,
            b'x',
            None,
        ));
        global_tar.extend_from_slice(x_rec);
        pad_to_block(&mut global_tar);
        append_entry(&mut global_tar, "l2", 0o777, b'2', b"", Some("hdr_ignored"));
        append_entry(&mut global_tar, "l3", 0o777, b'2', b"", Some("hdr_ignored"));
        finish_archive(&mut global_tar);
        let g_entries = parse_tar(&global_tar, "test", "unpack").unwrap();
        assert_eq!(g_entries.len(), 3);
        assert_eq!(g_entries[0].linkname.as_deref(), Some("g_tgt"));
        assert_eq!(g_entries[1].linkname.as_deref(), Some("x_tgt"));
        assert_eq!(g_entries[2].linkname.as_deref(), Some("g_tgt"));
    }

    #[test]
    fn old_gnu_and_non_ustar_headers_ignore_prefix_bytes() {
        for magic in [*b"ustar \0\0", [0u8; 8]] {
            let mut tar = Vec::new();
            let mut hdr = build_header("plain.txt", 0o644, 2, b'0', None);
            hdr[257..265].copy_from_slice(&magic);
            hdr[345..350].copy_from_slice(b"noise");
            hdr[148..156].fill(b' ');
            let sum: u64 = hdr.iter().map(|&b| u64::from(b)).sum();
            write_octal(&mut hdr[148..155], sum);
            hdr[155] = b' ';
            tar.extend_from_slice(&hdr);
            tar.extend_from_slice(b"hi");
            pad_to_block(&mut tar);
            finish_archive(&mut tar);

            let parsed = parse_tar(&tar, "test", "unpack").expect("non-posix tar");
            assert_eq!(parsed[0].path, "plain.txt");
        }

        // POSIX ustar ("ustar\0") MUST combine prefix + "/" + name.
        let mut posix = Vec::new();
        let mut hdr = build_header("leaf.txt", 0o644, 2, b'0', None);
        hdr[257..263].copy_from_slice(b"ustar\0");
        hdr[345..352].copy_from_slice(b"dir/sub");
        hdr[148..156].fill(b' ');
        let sum: u64 = hdr.iter().map(|&b| u64::from(b)).sum();
        write_octal(&mut hdr[148..155], sum);
        hdr[155] = b' ';
        posix.extend_from_slice(&hdr);
        posix.extend_from_slice(b"ok");
        pad_to_block(&mut posix);
        finish_archive(&mut posix);
        let parsed = parse_tar(&posix, "test", "unpack").expect("posix prefix tar");
        assert_eq!(parsed[0].path, "dir/sub/leaf.txt");
    }

    #[cfg(all(feature = "local", unix))]
    #[test]
    fn unpack_rejects_symlinks_links_before_creating_dest_and_preserves_exec_mode() {
        use std::os::unix::fs::{PermissionsExt, symlink};

        let tmp = tempfile::tempdir().expect("tempdir");
        let outside = tmp.path().join("outside");
        let dest = tmp.path().join("dest");
        fs::create_dir_all(&outside).unwrap();
        fs::create_dir_all(&dest).unwrap();
        symlink(&outside, dest.join("escape")).unwrap();

        let mut evil = Vec::new();
        append_entry(
            &mut evil,
            "escape/nested/pwned.txt",
            0o644,
            b'0',
            b"bad",
            None,
        );
        finish_archive(&mut evil);

        let err = unpack_into_dir(&dest, &evil, "local", "import_archive").unwrap_err();
        assert_eq!(err.kind, ErrorKind::InvalidArgument);
        // Critical: nested directory MUST NOT have been created outside dest!
        assert!(!outside.join("nested").exists());

        // Target file symlink inside dest must also be refused without writing through it.
        let outside_file = outside.join("victim.txt");
        fs::write(&outside_file, b"original").unwrap();
        symlink(&outside_file, dest.join("target_link.txt")).unwrap();
        let mut evil_file = Vec::new();
        append_entry(&mut evil_file, "target_link.txt", 0o644, b'0', b"pwn", None);
        finish_archive(&mut evil_file);
        let err = unpack_into_dir(&dest, &evil_file, "local", "import_archive").unwrap_err();
        assert_eq!(err.kind, ErrorKind::InvalidArgument);
        assert_eq!(fs::read(&outside_file).unwrap(), b"original");

        // Archives containing symlinks (b'2') or hardlinks (b'1') fail BEFORE creating dest_dir.
        for (tf, name) in [(b'2', "sym"), (b'1', "hard")] {
            let uncreated = tmp.path().join(format!("never-created-{name}"));
            let mut link_tar = Vec::new();
            append_entry(&mut link_tar, name, 0o777, tf, b"", Some("target"));
            finish_archive(&mut link_tar);
            let err =
                unpack_into_dir(&uncreated, &link_tar, "local", "import_archive").unwrap_err();
            assert_eq!(err.kind, ErrorKind::InvalidArgument);
            assert!(!uncreated.exists());
        }

        // Valid executable script preserves +x bit and long PAX path (>100 chars).
        let long_name = format!("{}/run.sh", "a".repeat(110));
        let mut good = Vec::new();
        append_entry(
            &mut good,
            &long_name,
            0o755,
            b'0',
            b"#!/bin/sh\necho hi\n",
            None,
        );
        finish_archive(&mut good);

        unpack_into_dir(&dest, &good, "local", "import_archive").expect("valid unpack");
        let extracted = dest.join(&long_name);
        assert_eq!(fs::read(&extracted).unwrap(), b"#!/bin/sh\necho hi\n");
        let mode = fs::metadata(&extracted).unwrap().permissions().mode() & 0o777;
        assert_eq!(mode, 0o755);
    }

    #[cfg(feature = "docker")]
    #[test]
    fn normalize_docker_archive_and_unpack_single_file_contracts() {
        let mut dir_tar = Vec::new();
        append_entry(&mut dir_tar, "workspace/", 0o755, b'5', &[], None);
        append_entry(
            &mut dir_tar,
            "workspace/hello.txt",
            0o755,
            b'0',
            b"hi",
            None,
        );
        append_entry(&mut dir_tar, "workspace/tunnels/", 0o700, b'5', &[], None);
        append_entry(
            &mut dir_tar,
            "workspace/tunnels/tok",
            0o600,
            b'0',
            b"secret",
            None,
        );
        append_entry(
            &mut dir_tar,
            "workspace/link.txt",
            0o777,
            b'2',
            b"",
            Some("hello.txt"),
        );
        append_entry(
            &mut dir_tar,
            "workspace/hard.txt",
            0o644,
            b'1',
            b"",
            Some("workspace/hello.txt"),
        );
        finish_archive(&mut dir_tar);

        // Matching export_path basename strips prefix AND preserves symlink/hardlink entries!
        let normalized =
            normalize_docker_archive(&dir_tar, "/workspace", "docker", "export_archive").unwrap();
        let entries = parse_tar(&normalized, "docker", "export_archive").unwrap();
        let paths: Vec<&str> = entries.iter().map(|e| e.path.as_str()).collect();
        assert_eq!(
            paths,
            vec![
                "hello.txt",
                "tunnels/",
                "tunnels/tok",
                "link.txt",
                "hard.txt"
            ]
        );
        assert_eq!(entries[0].mode, 0o755);
        assert_eq!(entries[3].typeflag, b'2');
        assert_eq!(entries[3].linkname.as_deref(), Some("hello.txt"));
        assert_eq!(entries[4].typeflag, b'1');
        assert_eq!(entries[4].linkname.as_deref(), Some("hello.txt"));

        // Non-matching export_path (e.g. "/" or "/other") does NOT strip an unrelated subdir!
        let kept_root =
            normalize_docker_archive(&dir_tar, "/", "docker", "export_archive").unwrap();
        let root_entries = parse_tar(&kept_root, "docker", "export_archive").unwrap();
        assert_eq!(root_entries[0].path, "workspace/");

        // unpack_single_file contracts: regular file, directory, symlink, hardlink, empty archive.
        let file_tar = pack_single_file("hello.txt", b"solo");
        let preserved = normalize_docker_archive(
            &file_tar,
            "/workspace/hello.txt",
            "docker",
            "export_archive",
        )
        .unwrap();
        assert_eq!(
            unpack_single_file(&preserved, "docker", "download_file").unwrap(),
            b"solo"
        );
        assert_eq!(
            unpack_single_file(&dir_tar, "docker", "download_file")
                .unwrap_err()
                .kind,
            ErrorKind::InvalidArgument
        );
        let mut sym_tar = Vec::new();
        append_entry(&mut sym_tar, "l", 0o777, b'2', b"", Some("target"));
        finish_archive(&mut sym_tar);
        assert_eq!(
            unpack_single_file(&sym_tar, "docker", "download_file")
                .unwrap_err()
                .kind,
            ErrorKind::InvalidArgument
        );
        let mut hard_tar = Vec::new();
        append_entry(&mut hard_tar, "h", 0o644, b'1', b"", Some("target"));
        finish_archive(&mut hard_tar);
        assert_eq!(
            unpack_single_file(&hard_tar, "docker", "download_file")
                .unwrap_err()
                .kind,
            ErrorKind::InvalidArgument
        );
        let empty_tar = vec![0u8; BLOCK_SIZE * 2];
        assert_eq!(
            unpack_single_file(&empty_tar, "docker", "download_file")
                .unwrap_err()
                .kind,
            ErrorKind::NotFound
        );
    }

    #[test]
    fn pax_zero_length_key_deletion_for_global_and_extended_headers() {
        let pax_rec = |k: &str, v: &str| {
            let body = format!("{k}={v}\n");
            let mut len = body.len() + 2;
            loop {
                let s = format!("{len} {body}");
                if s.len() == len {
                    return s.into_bytes();
                }
                len = s.len();
            }
        };

        // 1. Set global PAX defaults for size, path, linkpath, then mask them per-entry via `b'x'`
        //    zero-length deletions (`size=\n`, `path=\n`, `linkpath=\n`), verifying fallback to
        //    ustar headers while global defaults remain active for subsequent entries.
        let mut tar = Vec::new();
        let mut g_set = Vec::new();
        g_set.extend_from_slice(&pax_rec("size", "2"));
        g_set.extend_from_slice(&pax_rec("path", "global.txt"));
        g_set.extend_from_slice(&pax_rec("linkpath", "global-target"));
        append_entry(&mut tar, "pax-g-set", 0o644, b'g', &g_set, None);

        // Entry 1 uses `b'x'` empty deletions to mask global_pax -> falls back to ustar fields.
        let mut x_del = Vec::new();
        x_del.extend_from_slice(&pax_rec("size", ""));
        x_del.extend_from_slice(&pax_rec("path", ""));
        x_del.extend_from_slice(&pax_rec("linkpath", ""));
        append_entry(&mut tar, "pax-x-del", 0o644, b'x', &x_del, None);
        append_entry(
            &mut tar,
            "ustar-file.txt",
            0o644,
            b'0',
            b"hello",
            Some("ustar-link"),
        );

        // Entry 2 has no `b'x'`, so global PAX defaults still apply (`size=2`, `path=global.txt`).
        let mut hdr_g = [0u8; BLOCK_SIZE];
        hdr_g[..11].copy_from_slice(b"ignored.txt");
        hdr_g[100..107].copy_from_slice(b"0000644");
        hdr_g[124..135].copy_from_slice(b"00000000000"); // overridden by global size=2
        hdr_g[156] = b'0';
        hdr_g[257..263].copy_from_slice(b"ustar\0");
        hdr_g[263..265].copy_from_slice(b"00");
        hdr_g[148..156].fill(b' ');
        let sum: u32 = hdr_g.iter().map(|&b| u32::from(b)).sum();
        hdr_g[148..155].copy_from_slice(format!("{sum:06o}\0").as_bytes());
        tar.extend_from_slice(&hdr_g);
        let mut g_payload = [0u8; BLOCK_SIZE];
        g_payload[..2].copy_from_slice(b"OK");
        tar.extend_from_slice(&g_payload);

        // 2. Delete all three keys permanently from `global_pax` via `b'g'` zero-length records!
        let mut g_del = Vec::new();
        g_del.extend_from_slice(&pax_rec("size", ""));
        g_del.extend_from_slice(&pax_rec("path", ""));
        g_del.extend_from_slice(&pax_rec("linkpath", ""));
        append_entry(&mut tar, "pax-g-del", 0o644, b'g', &g_del, None);

        // Entry 3 now falls back to ustar header fields with NO `b'x'` needed!
        append_entry(&mut tar, "after-g-del.txt", 0o644, b'0', b"world!", None);
        finish_archive(&mut tar);

        let entries = parse_tar(&tar, "local", "import_archive").unwrap();
        assert_eq!(entries.len(), 3);
        assert_eq!(entries[0].path, "ustar-file.txt");
        assert_eq!(entries[0].data, b"hello");
        assert_eq!(entries[0].linkname.as_deref(), Some("ustar-link"));

        assert_eq!(entries[1].path, "global.txt");
        assert_eq!(entries[1].data, b"OK");
        assert_eq!(entries[1].linkname.as_deref(), Some("global-target"));

        assert_eq!(entries[2].path, "after-g-del.txt");
        assert_eq!(entries[2].data, b"world!");
        assert_eq!(entries[2].linkname, None);
    }
}
