// Package files implements streaming Direct Machine /v1/files/* HTTP handlers
// strictly bounded to a configured root directory via Go's os.Root.
//
// Endpoints (all require control-plane Bearer auth mounted by the caller):
//   - GET  /v1/files/list?path=<rel>
//   - GET  /v1/files/read?path=<rel>&offset=<int64>&limit=<int64>
//   - PUT  /v1/files/write?path=<rel>&mkdir=true|false
//   - POST /v1/files/upload?path=<rel>&mkdir=true|false
//   - GET  /v1/files/download?path=<rel>
//
// Security and streaming invariants:
//   - All filesystem operations pass through *os.Root (opened via os.OpenRoot),
//     enforcing OS-level containment (openat2/RESOLVE_BENEATH on Linux) so both
//     lexical traversal (.., non-root absolute paths) and symlink escapes fail
//     closed with 403 path_escape.
//   - Mutating operations (PUT /v1/files/write, POST /v1/files/upload) enforce
//     the configured access mode ("rw" | "ro") and fail closed with 403 read_only
//     when Mode == "ro".
//   - File reads, writes, multipart uploads, and downloads stream directly via
//     io.Copy / io.CopyN / req.MultipartReader without buffering full payloads in
//     memory, and writes commit atomically via temp file + os.Root.Rename.
package files
