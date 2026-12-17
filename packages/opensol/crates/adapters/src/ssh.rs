//! System OpenSSH transport. Host verification and SSH agent/config handling remain with OpenSSH.
//! Remote targets require a POSIX shell, `env`, and `/usr/bin/nice` supporting `-n 0 --` for
//! `exec`, plus `cat`, `mkdir`, `dirname`, `basename`, and `tar` for Layer-2 file/archive transfer.

use std::{path::PathBuf, process::Stdio, time::Duration};

use async_trait::async_trait;
use futures::StreamExt;
use opensol_core::{
    ByteStream, Command, Connection, ConnectionCapabilities, Error, ErrorKind, ExecRequest,
    ExecResult, Result, TransferCapabilities, raw::ConnectionAccess,
};
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    process::Command as TokioCommand,
};

use crate::{
    local::Local,
    util::{quote, shell_command},
};

const MAX_STDERR_CAPTURE_BYTES: usize = 64 * 1024;

/// OpenSSH configuration. The SDK never adds StrictHostKeyChecking=no or accepts password prompts.
#[derive(Clone, Debug, serde::Serialize, serde::Deserialize)]
pub struct SshConfig {
    pub destination: String,
    pub port: Option<u16>,
    pub identity_file: Option<PathBuf>,
    pub config_file: Option<PathBuf>,
    pub program: PathBuf,
}

impl SshConfig {
    pub fn new(destination: impl Into<String>) -> Self {
        Self {
            destination: destination.into(),
            port: None,
            identity_file: None,
            config_file: None,
            program: "ssh".into(),
        }
    }
}

/// POSIX remote execution. Killing the SSH client does not prove the remote command was terminated.
#[derive(Clone, Debug)]
pub struct Ssh {
    config: SshConfig,
}

impl Ssh {
    pub fn new(config: SshConfig) -> Result<Self> {
        if config.destination.is_empty()
            || config.destination.starts_with('-')
            || config.destination.contains(['\0', '\n', '\r'])
            || config.port == Some(0)
        {
            return Err(Error::invalid(
                "ssh",
                "configure",
                "invalid SSH destination or port",
            ));
        }
        Ok(Self { config })
    }

    fn base_argv(&self, remote_script: String) -> Vec<String> {
        let mut argv = vec!["-T".into(), "-oBatchMode=yes".into()];
        if let Some(port) = self.config.port {
            argv.extend(["-p".into(), port.to_string()]);
        }
        if let Some(path) = &self.config.identity_file {
            argv.extend(["-i".into(), path.to_string_lossy().into_owned()]);
        }
        if let Some(path) = &self.config.config_file {
            argv.extend(["-F".into(), path.to_string_lossy().into_owned()]);
        }
        argv.extend(["--".into(), self.config.destination.clone(), remote_script]);
        argv
    }

    async fn run_local_ssh(
        &self,
        script: String,
        stdin: Vec<u8>,
        operation: &'static str,
        timeout: Option<Duration>,
        max_output_bytes: Option<usize>,
    ) -> Result<ExecResult> {
        let result = Connection::new(Local)
            .exec(ExecRequest {
                command: Command::new(
                    self.config.program.to_string_lossy(),
                    self.base_argv(script),
                ),
                stdin,
                timeout,
                max_output_bytes,
            })
            .await
            .map_err(|mut error| {
                error.backend = "ssh".into();
                error.operation = operation.into();
                error
            })?;
        if result.exit.code == Some(255) {
            let message = if operation == "exec" {
                "OpenSSH failed (exit 255 is reserved and ambiguous with a remote exit 255)"
            } else {
                "OpenSSH transport failed"
            };
            return Err(Error::new(ErrorKind::Transport, "ssh", operation, message));
        }
        Ok(result)
    }
}

async fn drain_bounded_stderr(
    mut reader: impl tokio::io::AsyncRead + Unpin,
    limit: usize,
) -> Vec<u8> {
    let mut captured = Vec::new();
    let mut buf = [0u8; 8 * 1024];
    loop {
        match reader.read(&mut buf).await {
            Ok(0) | Err(_) => break,
            Ok(n) => {
                if captured.len() < limit {
                    let take = (limit - captured.len()).min(n);
                    captured.extend_from_slice(&buf[..take]);
                }
            }
        }
    }
    captured
}

fn classify_remote_fs_error(stderr: &[u8], operation: &str, default_message: &str) -> Error {
    let text = String::from_utf8_lossy(stderr);
    let kind = if text.contains("No such file") || text.contains("Directory nonexistent") {
        ErrorKind::NotFound
    } else if text.contains("Permission denied") {
        ErrorKind::Permission
    } else if text.contains("File exists") {
        ErrorKind::Conflict
    } else if text.contains("Is a directory")
        || text.contains("Not a directory")
        || text.contains("unsupported file type")
    {
        ErrorKind::InvalidArgument
    } else {
        ErrorKind::Backend
    };
    Error::new(kind, "ssh", operation, default_message)
}

pub(crate) fn ssh_connection_capabilities() -> ConnectionCapabilities {
    ConnectionCapabilities {
        stdin: Some(opensol_core::InputConstraints::BYTES),
        timeout: true,
        separate_stderr: true,
        cancellation: opensol_core::ExecCancellation::NoTargetTerminationGuarantee,
        transfer: Some(TransferCapabilities {
            file: true,
            archive: true,
        }),
    }
}

#[async_trait]
impl ConnectionAccess for Ssh {
    fn backend(&self) -> &'static str {
        "ssh"
    }
    fn capabilities(&self) -> ConnectionCapabilities {
        ssh_connection_capabilities()
    }

    async fn exec(&self, request: ExecRequest) -> Result<ExecResult> {
        let mut script = String::new();
        if let Some(cwd) = &request.command.cwd {
            script.push_str(&format!("cd -- {} && ", quote(cwd)));
        }
        script.push_str("exec ");
        script.push_str(&shell_command(&request.command));
        self.run_local_ssh(
            script,
            request.stdin,
            "exec",
            request.timeout,
            request.max_output_bytes,
        )
        .await
    }

    async fn download_file(&self, path: &str) -> Result<Vec<u8>> {
        // Redirect stdin from the target path instead of passing it to `cat` so a
        // literal filename "-" is never interpreted as standard input.
        let script = format!(
            "LC_ALL=C; export LC_ALL; p={}; if [ -d \"$p\" ]; then printf '%s\\n' 'Is a directory' >&2; exit 1; fi; exec cat < \"$p\"",
            quote(path)
        );
        let result = self
            .run_local_ssh(script, Vec::new(), "download_file", None, None)
            .await?;
        if !result.exit.success() {
            return Err(classify_remote_fs_error(
                &result.stderr,
                "download_file",
                "remote file read failed",
            ));
        }
        Ok(result.stdout)
    }

    async fn upload_file(&self, path: &str, data: Vec<u8>) -> Result<()> {
        let script = format!(
            "LC_ALL=C; export LC_ALL; nl='\n'; p={}; \
             d=$(dirname -- \"$p\"; printf x); d=${{d%?}}; d=${{d%\"$nl\"}}; \
             mkdir -p -- \"$d\" && exec cat >| \"$p\"",
            quote(path)
        );
        let result = self
            .run_local_ssh(script, data, "upload_file", None, None)
            .await?;
        if !result.exit.success() {
            return Err(classify_remote_fs_error(
                &result.stderr,
                "upload_file",
                "remote file write failed",
            ));
        }
        Ok(())
    }

    async fn export_archive(&self, path: &str) -> Result<ByteStream> {
        let script = format!(
            "LC_ALL=C; export LC_ALL; nl='\n'; p={}; trailing=0; \
             while [ \"$p\" != \"/\" ] && [ \"${{p%/}}\" != \"$p\" ]; do p=${{p%/}}; trailing=1; done; \
             if [ -L \"$p\" ]; then printf '%s\\n' 'unsupported file type' >&2; exit 2; \
             elif [ -d \"$p\" ]; then exec tar -cf - -C \"$p\" .; \
             elif [ -f \"$p\" ]; then \
               if [ \"$trailing\" -eq 1 ]; then printf '%s\\n' 'Not a directory' >&2; exit 2; fi; \
               d=$(dirname -- \"$p\"; printf x); d=${{d%?}}; d=${{d%\"$nl\"}}; \
               b=$(basename -- \"$p\"; printf x); b=${{b%?}}; b=${{b%\"$nl\"}}; \
               exec tar -cf - -C \"$d\" -- \"$b\"; \
             elif [ -e \"$p\" ]; then printf '%s\\n' 'unsupported file type' >&2; exit 2; \
             else printf '%s\\n' 'No such file or directory' >&2; exit 1; fi",
            quote(path)
        );
        let mut command = TokioCommand::new(&self.config.program);
        command
            .args(self.base_argv(script))
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .kill_on_drop(true);
        let mut child = command.spawn().map_err(|_| {
            Error::new(
                ErrorKind::Transport,
                "ssh",
                "export_archive",
                "failed to spawn ssh",
            )
        })?;
        let mut stdout = child.stdout.take().ok_or_else(|| {
            Error::new(
                ErrorKind::Backend,
                "ssh",
                "export_archive",
                "missing ssh stdout pipe",
            )
        })?;
        let stderr = child.stderr.take().ok_or_else(|| {
            Error::new(
                ErrorKind::Backend,
                "ssh",
                "export_archive",
                "missing ssh stderr pipe",
            )
        })?;
        let stderr_task = tokio::spawn(drain_bounded_stderr(stderr, MAX_STDERR_CAPTURE_BYTES));

        let stream = async_stream::try_stream! {
            let mut buf = [0u8; 64 * 1024];
            loop {
                let n = stdout.read(&mut buf).await.map_err(|_| {
                    Error::new(
                        ErrorKind::Transport,
                        "ssh",
                        "export_archive",
                        "failed reading ssh archive stream",
                    )
                })?;
                if n == 0 {
                    break;
                }
                yield buf[..n].to_vec();
            }
            let status = child.wait().await.map_err(|_| {
                Error::new(
                    ErrorKind::Transport,
                    "ssh",
                    "export_archive",
                    "failed waiting for ssh process",
                )
            })?;
            let stderr_bytes = stderr_task.await.unwrap_or_default();
            if status.code() == Some(255) {
                Err(Error::new(
                    ErrorKind::Transport,
                    "ssh",
                    "export_archive",
                    "OpenSSH transport failed",
                ))?;
            }
            if !status.success() {
                Err(classify_remote_fs_error(
                    &stderr_bytes,
                    "export_archive",
                    "remote tar export failed",
                ))?;
            }
        };
        Ok(Box::pin(stream))
    }

    async fn import_archive(&self, path: &str, mut archive: ByteStream) -> Result<()> {
        let script = format!(
            "LC_ALL=C; export LC_ALL; mkdir -p -- {} && exec tar -xf - -C {}",
            quote(path),
            quote(path)
        );
        let mut command = TokioCommand::new(&self.config.program);
        command
            .args(self.base_argv(script))
            .stdin(Stdio::piped())
            .stdout(Stdio::null())
            .stderr(Stdio::piped())
            .kill_on_drop(true);
        let mut child = command.spawn().map_err(|_| {
            Error::new(
                ErrorKind::Transport,
                "ssh",
                "import_archive",
                "failed to spawn ssh",
            )
        })?;
        let mut stdin = child.stdin.take().ok_or_else(|| {
            Error::new(
                ErrorKind::Backend,
                "ssh",
                "import_archive",
                "missing ssh stdin pipe",
            )
        })?;
        let stderr = child.stderr.take().ok_or_else(|| {
            Error::new(
                ErrorKind::Backend,
                "ssh",
                "import_archive",
                "missing ssh stderr pipe",
            )
        })?;
        let stderr_task = tokio::spawn(drain_bounded_stderr(stderr, MAX_STDERR_CAPTURE_BYTES));

        let mut write_error: Option<std::io::Error> = None;
        while let Some(chunk) = archive.next().await {
            let bytes = match chunk {
                Ok(bytes) => bytes,
                Err(error) => {
                    let _ = child.kill().await;
                    let _ = stderr_task.await;
                    return Err(error);
                }
            };
            if let Err(io_err) = stdin.write_all(&bytes).await {
                write_error = Some(io_err);
                break;
            }
        }
        drop(stdin);

        let status = child.wait().await.map_err(|_| {
            Error::new(
                ErrorKind::Transport,
                "ssh",
                "import_archive",
                "failed waiting for ssh process",
            )
        })?;
        let stderr_bytes = stderr_task.await.unwrap_or_default();

        if status.code() == Some(255) {
            return Err(Error::new(
                ErrorKind::Transport,
                "ssh",
                "import_archive",
                "OpenSSH transport failed",
            ));
        }
        if !status.success() {
            return Err(classify_remote_fs_error(
                &stderr_bytes,
                "import_archive",
                "remote tar import failed",
            ));
        }
        if let Some(io_err) = write_error
            && io_err.kind() != std::io::ErrorKind::BrokenPipe
        {
            return Err(Error::new(
                ErrorKind::Transport,
                "ssh",
                "import_archive",
                "failed writing archive bytes to ssh stdin",
            ));
        }
        Ok(())
    }
}
