//! Local completed commands and file/archive transfers, without sandbox isolation.
//! Unix process groups are killed on cancellation.

use std::{
    fs,
    io::ErrorKind as IoErrorKind,
    path::PathBuf,
    process::Stdio,
    sync::{Arc, Mutex},
};

use async_trait::async_trait;
use futures::StreamExt;
use opensol_core::{
    BoundedOutput, ByteStream, ConnectionCapabilities, Error, ErrorKind, ExecRequest, ExecResult,
    ExitStatus, Result, TransferCapabilities, raw::ConnectionAccess,
};
use tokio::{
    io::{AsyncRead, AsyncReadExt, AsyncWriteExt},
    process::Command as TokioCommand,
};

use crate::{tar_util, util::deadline};

/// Local access has no target identity or creation settings.
#[derive(Clone, Copy, Debug, Default, serde::Serialize, serde::Deserialize)]
pub struct LocalConfig {}

/// Executes argv locally, inheriting the parent environment with the command's explicit overlay.
#[derive(Clone, Copy, Debug, Default)]
pub struct Local;

#[cfg(unix)]
struct ProcessGroup(nix::unistd::Pid);

#[cfg(unix)]
impl Drop for ProcessGroup {
    fn drop(&mut self) {
        let _ = nix::sys::signal::killpg(self.0, nix::sys::signal::Signal::SIGKILL);
    }
}

fn io_error(error: std::io::Error, operation: &str) -> Error {
    let kind = match error.kind() {
        IoErrorKind::NotFound => ErrorKind::NotFound,
        IoErrorKind::PermissionDenied => ErrorKind::Permission,
        IoErrorKind::AlreadyExists => ErrorKind::Conflict,
        IoErrorKind::InvalidInput | IoErrorKind::IsADirectory | IoErrorKind::NotADirectory => {
            ErrorKind::InvalidArgument
        }
        _ => ErrorKind::Transport,
    };
    Error::new(kind, "local", operation, "local I/O failed")
}

async fn drain_bounded<R: AsyncRead + Unpin>(
    mut reader: Option<R>,
    capture: Arc<Mutex<BoundedOutput>>,
    is_stdout: bool,
) -> Result<()> {
    let Some(reader) = reader.as_mut() else {
        return Ok(());
    };
    let mut chunk = [0u8; 8192];
    loop {
        let count = reader
            .read(&mut chunk)
            .await
            .map_err(|error| io_error(error, "exec"))?;
        if count == 0 {
            return Ok(());
        }
        let mut guard = capture
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        if is_stdout {
            guard.push_stdout(&chunk[..count]);
        } else {
            guard.push_stderr(&chunk[..count]);
        }
    }
}

pub(crate) fn local_connection_capabilities() -> ConnectionCapabilities {
    ConnectionCapabilities {
        stdin: Some(opensol_core::InputConstraints::BYTES),
        timeout: true,
        separate_stderr: true,
        cancellation: opensol_core::ExecCancellation::RequestTargetTermination,
        transfer: Some(TransferCapabilities {
            file: true,
            archive: true,
        }),
    }
}

#[async_trait]
impl ConnectionAccess for Local {
    fn backend(&self) -> &'static str {
        "local"
    }

    fn capabilities(&self) -> ConnectionCapabilities {
        local_connection_capabilities()
    }

    async fn exec(&self, request: ExecRequest) -> Result<ExecResult> {
        deadline(request.timeout, "local", "exec", async move {
            let mut command = TokioCommand::new(&request.command.argv[0]);
            command
                .args(&request.command.argv[1..])
                .envs(&request.command.env)
                .stdin(Stdio::piped())
                .stdout(Stdio::piped())
                .stderr(Stdio::piped())
                .kill_on_drop(true);
            if let Some(cwd) = &request.command.cwd {
                command.current_dir(cwd);
            }
            #[cfg(unix)]
            command.process_group(0);
            let mut child = command.spawn().map_err(|e| io_error(e, "exec"))?;
            #[cfg(unix)]
            let _group = ProcessGroup(nix::unistd::Pid::from_raw(child.id().ok_or_else(|| {
                Error::new(
                    ErrorKind::Backend,
                    "local",
                    "exec",
                    "spawn returned no process id",
                )
            })? as i32));
            let stdin = child.stdin.take();
            let stdout = child.stdout.take();
            let stderr = child.stderr.take();
            let capture = Arc::new(Mutex::new(BoundedOutput::new(request.max_output_bytes)));
            let write = async move {
                if let Some(mut stdin) = stdin {
                    match stdin.write_all(&request.stdin).await {
                        Ok(()) => {}
                        Err(error) if error.kind() == IoErrorKind::BrokenPipe => {}
                        Err(error) => return Err(io_error(error, "exec")),
                    }
                }
                Ok(())
            };
            let read_stdout = drain_bounded(stdout, capture.clone(), true);
            let read_stderr = drain_bounded(stderr, capture.clone(), false);
            let (_, _, _, status) = tokio::try_join!(write, read_stdout, read_stderr, async {
                child.wait().await.map_err(|e| io_error(e, "exec"))
            })?;
            #[cfg(unix)]
            let signal = {
                use std::os::unix::process::ExitStatusExt;
                status.signal()
            };
            #[cfg(not(unix))]
            let signal = None;
            let output = capture
                .lock()
                .unwrap_or_else(std::sync::PoisonError::into_inner)
                .clone();
            Ok(output.into_result(ExitStatus {
                code: status.code(),
                signal,
            }))
        })
        .await
    }

    async fn download_file(&self, path: &str) -> Result<Vec<u8>> {
        let target = PathBuf::from(path);
        tokio::task::spawn_blocking(move || {
            let meta = fs::metadata(&target).map_err(|e| io_error(e, "download_file"))?;
            if meta.is_dir() {
                return Err(Error::invalid(
                    "local",
                    "download_file",
                    "target path is a directory, not a regular file",
                ));
            }
            fs::read(&target).map_err(|e| io_error(e, "download_file"))
        })
        .await
        .map_err(|_| Error::new(ErrorKind::Backend, "local", "download_file", "task failed"))?
    }

    async fn upload_file(&self, path: &str, data: Vec<u8>) -> Result<()> {
        let target = PathBuf::from(path);
        tokio::task::spawn_blocking(move || {
            if let Ok(meta) = fs::metadata(&target)
                && meta.is_dir()
            {
                return Err(Error::invalid(
                    "local",
                    "upload_file",
                    "target path is a directory, not a regular file",
                ));
            }
            if let Some(parent) = target.parent()
                && !parent.as_os_str().is_empty()
            {
                fs::create_dir_all(parent).map_err(|e| io_error(e, "upload_file"))?;
            }
            fs::write(&target, data).map_err(|e| io_error(e, "upload_file"))
        })
        .await
        .map_err(|_| Error::new(ErrorKind::Backend, "local", "upload_file", "task failed"))?
    }

    async fn export_archive(&self, path: &str) -> Result<ByteStream> {
        let target = PathBuf::from(path);
        let archive = tokio::task::spawn_blocking(move || {
            tar_util::pack_path(&target, "local", "export_archive")
        })
        .await
        .map_err(|_| Error::new(ErrorKind::Backend, "local", "export_archive", "task failed"))??;
        let stream = async_stream::try_stream! {
            for chunk in archive.chunks(64 * 1024) {
                yield chunk.to_vec();
            }
        };
        Ok(Box::pin(stream))
    }

    async fn import_archive(&self, path: &str, mut archive: ByteStream) -> Result<()> {
        let target = PathBuf::from(path);
        let mut bytes = Vec::new();
        while let Some(chunk) = archive.next().await {
            bytes.extend_from_slice(&chunk?);
        }
        tokio::task::spawn_blocking(move || {
            tar_util::unpack_into_dir(&target, &bytes, "local", "import_archive")
        })
        .await
        .map_err(|_| Error::new(ErrorKind::Backend, "local", "import_archive", "task failed"))?
    }
}
