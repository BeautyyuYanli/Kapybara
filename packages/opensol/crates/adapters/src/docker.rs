//! Docker Engine lifecycle and completed exec via Bollard. Images are not pulled implicitly.
//!
//! Create produces a stopped container; start is explicit. Stop loses process memory. Exec deadline
//! cancellation only closes the attachment: Docker has no individual-exec kill or output replay API.
//! Native completion cancels unconsumed stdin; output is still drained before returning the exit code.

use std::{
    collections::{BTreeMap, HashMap},
    sync::Arc,
    time::Duration,
};

use async_trait::async_trait;
use bollard::{
    Docker, body_full,
    container::LogOutput,
    exec::StartExecResults,
    models::{ContainerCreateBody, ContainerStateStatusEnum, ExecConfig, HostConfig},
    query_parameters::{
        CreateContainerOptions, CreateContainerOptionsBuilder, DownloadFromContainerOptionsBuilder,
        InspectContainerOptions, ListContainersOptionsBuilder, RemoveContainerOptionsBuilder,
        StartContainerOptions, StopContainerOptions, UploadToContainerOptionsBuilder,
    },
};
use futures::StreamExt;
use opensol_core::{
    BoundedOutput, ByteStream, Connection, ConnectionCapabilities, CreateOptions, Error, ErrorKind,
    ExecRequest, ExecResult, ExitStatus, ExposedEndpoint, Result, SandboxInfo, SandboxManager,
    SandboxManagerCapabilities, SandboxRef, SandboxSpec, SandboxState, TransferCapabilities,
    raw::{ConnectionAccess, SandboxManagerAccess},
};
use tokio::io::AsyncWriteExt;

use crate::{tar_util, util::deadline};

/// Engine access only. None uses Bollard's environment/default socket selection.
#[derive(Clone, Debug, Default, serde::Serialize, serde::Deserialize)]
pub struct DockerConfig {
    pub endpoint: Option<String>,
}

/// Native per-container settings; caller controls isolation through Docker's HostConfig.
#[derive(Clone, Default, serde::Serialize, serde::Deserialize)]
pub struct DockerSandboxSpec {
    #[serde(flatten)]
    pub options: CreateOptions,
    pub image: String,
    pub command: Vec<String>,
    pub env: BTreeMap<String, String>,
    pub working_dir: Option<String>,
    pub host_config: Option<HostConfig>,
}

impl From<DockerSandboxSpec> for SandboxSpec {
    fn from(spec: DockerSandboxSpec) -> Self {
        Self::new("docker", spec.options.clone(), spec)
    }
}

impl std::fmt::Debug for DockerSandboxSpec {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        formatter
            .debug_struct("DockerSandboxSpec")
            .field("image", &self.image)
            .field("command", &"[redacted]")
            .field("env", &"[redacted]")
            .field("host_config", &"[configured]")
            .finish()
    }
}

/// Owns an Engine client, not the lifetime of containers it creates.
#[derive(Clone)]
pub struct DockerSandboxManager {
    client: Arc<Docker>,
    daemon_host: String,
}

fn format_url_host(host: &str) -> String {
    if host.contains(':') && !host.starts_with('[') {
        format!("[{host}]")
    } else {
        host.to_string()
    }
}

fn parse_daemon_host(endpoint: Option<&str>) -> String {
    let Some(endpoint) = endpoint else {
        return "127.0.0.1".to_string();
    };
    let rest = endpoint
        .strip_prefix("http://")
        .or_else(|| endpoint.strip_prefix("https://"))
        .or_else(|| endpoint.strip_prefix("tcp://"));
    let Some(rest) = rest else {
        return "127.0.0.1".to_string();
    };
    let authority = rest.split('/').next().unwrap_or("");
    let authority = authority.rsplit('@').next().unwrap_or(authority);
    let host = if let Some(bracketed) = authority.strip_prefix('[') {
        bracketed.split(']').next().unwrap_or("")
    } else {
        authority.split(':').next().unwrap_or("")
    };
    match host {
        "" | "0.0.0.0" | "::" => "127.0.0.1".to_string(),
        other => other.to_string(),
    }
}

impl DockerSandboxManager {
    pub fn new(client: Docker) -> Result<Self> {
        Ok(Self {
            client: Arc::new(client),
            daemon_host: "127.0.0.1".to_string(),
        })
    }

    pub fn new_with_host(client: Docker, daemon_host: impl Into<String>) -> Result<Self> {
        let raw = daemon_host.into();
        let trimmed = raw.trim();
        let host = if trimmed.is_empty() {
            "127.0.0.1".to_string()
        } else {
            trimmed.to_string()
        };
        Ok(Self {
            client: Arc::new(client),
            daemon_host: host,
        })
    }

    pub fn connect_defaults(config: DockerConfig) -> Result<Self> {
        let env_docker_host = if config.endpoint.is_none() {
            std::env::var("DOCKER_HOST").ok()
        } else {
            None
        };
        let daemon_host =
            parse_daemon_host(config.endpoint.as_deref().or(env_docker_host.as_deref()));
        let client = match config.endpoint {
            Some(endpoint) if endpoint.starts_with("unix://") => Docker::connect_with_socket(&endpoint, 120, bollard::API_DEFAULT_VERSION),
            Some(endpoint) if endpoint.starts_with("http://") => Docker::connect_with_http(&endpoint, 120, bollard::API_DEFAULT_VERSION),
            Some(_) => return Err(Error::invalid("docker", "configure", "endpoint must use unix:// or http://; use a native client for other transports")),
            None => Docker::connect_with_defaults(),
        }.map_err(|error| docker_error(error, "connect"))?;
        Self::new_with_host(client, daemon_host)
    }

    pub fn sandboxes(&self) -> SandboxManager {
        SandboxManager::new(self.clone())
    }

    /// Bind a container using the same Engine client, without checking or starting it.
    pub fn connection(&self, resource: &SandboxRef) -> Result<Connection> {
        resource.validate("docker", "connect")?;
        Ok(Connection::new(DockerConnection {
            client: self.client.clone(),
            container: resource.id.clone(),
        }))
    }
}

fn docker_error(error: bollard::errors::Error, operation: &str) -> Error {
    let kind = match error {
        bollard::errors::Error::DockerResponseServerError { status_code, .. } => {
            match status_code {
                400 => ErrorKind::InvalidArgument,
                401 | 403 => ErrorKind::Permission,
                404 => ErrorKind::NotFound,
                409 | 429 => ErrorKind::Conflict,
                408 | 504 => ErrorKind::Timeout,
                _ => ErrorKind::Backend,
            }
        }
        bollard::errors::Error::RequestTimeoutError => ErrorKind::Timeout,
        _ => ErrorKind::Transport,
    };
    Error::new(kind, "docker", operation, "Docker Engine request failed")
}

fn sandbox_info(
    sandbox: SandboxRef,
    native_state: String,
    name: Option<String>,
    labels: Option<HashMap<String, String>>,
) -> SandboxInfo {
    let state = match native_state.as_str() {
        "running" => SandboxState::Running,
        "created" | "exited" | "paused" => SandboxState::Stopped,
        "dead" => SandboxState::Failed,
        "restarting" | "removing" => SandboxState::Pending,
        _ => SandboxState::Unknown,
    };
    SandboxInfo {
        sandbox,
        name: name.map(|name| name.strip_prefix('/').unwrap_or(&name).to_owned()),
        labels: labels.unwrap_or_default().into_iter().collect(),
        state,
        native_state,
        expires_at: None,
        idle_timeout_seconds: None,
    }
}

pub(crate) fn docker_sandbox_manager_capabilities() -> SandboxManagerCapabilities {
    SandboxManagerCapabilities {
        sandbox: opensol_core::SandboxCapabilities {
            port_exposure: true,
            ..SandboxManagerCapabilities::BASIC.sandbox
        },
        ..SandboxManagerCapabilities::BASIC
    }
}

pub(crate) fn docker_connection_capabilities() -> ConnectionCapabilities {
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
impl SandboxManagerAccess for DockerSandboxManager {
    fn backend(&self) -> &'static str {
        "docker"
    }
    fn capabilities(&self) -> SandboxManagerCapabilities {
        docker_sandbox_manager_capabilities()
    }

    async fn list(&self) -> Result<Vec<SandboxInfo>> {
        self.client
            .list_containers(Some(
                ListContainersOptionsBuilder::default().all(true).build(),
            ))
            .await
            .map_err(|error| docker_error(error, "list"))?
            .into_iter()
            .map(|container| {
                let id = container.id.filter(|id| !id.is_empty()).ok_or_else(|| {
                    Error::new(
                        ErrorKind::Backend,
                        "docker",
                        "list",
                        "invalid container identity",
                    )
                })?;
                Ok(sandbox_info(
                    SandboxRef::new("docker", id),
                    container
                        .state
                        .map(|state| state.to_string())
                        .unwrap_or_else(|| "unknown".into()),
                    container.names.and_then(|names| names.into_iter().next()),
                    container.labels,
                ))
            })
            .collect()
    }

    async fn create(&self, spec: SandboxSpec) -> Result<SandboxRef> {
        let config = spec.payload::<DockerSandboxSpec>("docker")?;
        if config.image.is_empty() || config.image.contains('\0') {
            return Err(Error::invalid(
                "docker",
                "create",
                "image is required and must contain no NUL",
            ));
        }
        opensol_core::Command {
            argv: if config.command.is_empty() {
                vec![config.image.clone()]
            } else {
                config.command.clone()
            },
            cwd: config.working_dir.clone(),
            env: config.env.clone(),
        }
        .validate("docker", "create")?;
        let options = &spec.options;
        let query: Option<CreateContainerOptions> = options
            .name
            .as_deref()
            .map(|name| CreateContainerOptionsBuilder::default().name(name).build());
        let config = ContainerCreateBody {
            image: Some(config.image.clone()),
            cmd: if config.command.is_empty() {
                None
            } else {
                Some(config.command.clone())
            },
            env: Some(
                config
                    .env
                    .iter()
                    .map(|(key, value)| format!("{key}={value}"))
                    .collect(),
            ),
            working_dir: config.working_dir.clone(),
            host_config: config.host_config.clone(),
            labels: Some(HashMap::from_iter(options.labels.clone())),
            ..Default::default()
        };
        let response = self
            .client
            .create_container(query, config)
            .await
            .map_err(|error| docker_error(error, "create"))?;
        Ok(SandboxRef::new("docker", response.id))
    }

    async fn inspect(&self, resource: &SandboxRef) -> Result<SandboxInfo> {
        let info = self
            .client
            .inspect_container(&resource.id, None::<InspectContainerOptions>)
            .await
            .map_err(|error| docker_error(error, "inspect"))?;
        let native = info
            .state
            .and_then(|state| state.status)
            .map(|state| state.to_string())
            .unwrap_or_else(|| "unknown".into());
        Ok(sandbox_info(
            resource.clone(),
            native,
            info.name,
            info.config.and_then(|config| config.labels),
        ))
    }

    async fn start(&self, resource: &SandboxRef) -> Result<()> {
        self.client
            .start_container(&resource.id, None::<StartContainerOptions>)
            .await
            .map_err(|error| docker_error(error, "start"))
    }

    async fn stop(&self, resource: &SandboxRef) -> Result<()> {
        self.client
            .stop_container(&resource.id, None::<StopContainerOptions>)
            .await
            .map_err(|error| docker_error(error, "stop"))
    }

    async fn delete(&self, resource: &SandboxRef) -> Result<()> {
        self.client
            .remove_container(
                &resource.id,
                Some(RemoveContainerOptionsBuilder::default().force(true).build()),
            )
            .await
            .map_err(|error| docker_error(error, "delete"))
    }

    async fn expose_port(&self, resource: &SandboxRef, port: u16) -> Result<ExposedEndpoint> {
        let info = self
            .client
            .inspect_container(&resource.id, None::<InspectContainerOptions>)
            .await
            .map_err(|error| docker_error(error, "expose_port"))?;
        let is_running = info.state.as_ref().is_some_and(|s| {
            s.running == Some(true)
                && s.paused != Some(true)
                && s.restarting != Some(true)
                && s.dead != Some(true)
                && s.status == Some(ContainerStateStatusEnum::RUNNING)
        });
        if !is_running {
            return Err(Error::new(
                ErrorKind::Conflict,
                "docker",
                "expose_port",
                "container is not running",
            ));
        }
        let daemon_host = format_url_host(&self.daemon_host);
        if info
            .host_config
            .as_ref()
            .and_then(|hc| hc.network_mode.as_deref())
            == Some("host")
        {
            return Ok(ExposedEndpoint {
                url: format!("http://{daemon_host}:{port}"),
                headers: BTreeMap::new(),
                tls_ca: None,
            });
        }
        let Some(network_settings) = info.network_settings else {
            return Err(Error::new(
                ErrorKind::Conflict,
                "docker",
                "expose_port",
                "container has no network settings",
            ));
        };
        let port_key = format!("{port}/tcp");
        if let Some(Some(bindings)) = network_settings
            .ports
            .as_ref()
            .and_then(|ports| ports.get(&port_key))
        {
            for binding in bindings {
                let Some(host_port) = binding.host_port.as_deref().filter(|p| !p.is_empty()) else {
                    continue;
                };
                let raw_host = binding.host_ip.as_deref().unwrap_or("");
                let host = match raw_host {
                    "" | "0.0.0.0" | "::" => daemon_host.clone(),
                    value => format_url_host(value),
                };
                return Ok(ExposedEndpoint {
                    url: format!("http://{host}:{host_port}"),
                    headers: BTreeMap::new(),
                    tls_ca: None,
                });
            }
        }
        let container_ip = network_settings.networks.as_ref().and_then(|networks| {
            let mut entries: Vec<(&String, _)> = networks.iter().collect();
            entries.sort_by_key(|(a, _)| *a);
            entries.into_iter().find_map(|(_, endpoint)| {
                endpoint
                    .ip_address
                    .as_deref()
                    .filter(|ip| !ip.is_empty())
                    .or_else(|| {
                        endpoint
                            .global_ipv6_address
                            .as_deref()
                            .filter(|ip| !ip.is_empty())
                    })
                    .map(str::to_owned)
            })
        });
        let Some(ip) = container_ip else {
            return Err(Error::new(
                ErrorKind::Conflict,
                "docker",
                "expose_port",
                "container has no reachable address or port mapping",
            ));
        };
        let host = format_url_host(&ip);
        Ok(ExposedEndpoint {
            url: format!("http://{host}:{port}"),
            headers: BTreeMap::new(),
            tls_ca: None,
        })
    }
}

/// Completed commands in an existing container. No lifecycle object is required.
#[derive(Clone)]
pub struct DockerConnection {
    client: Arc<Docker>,
    container: String,
}

impl DockerConnection {
    pub fn new(client: Docker, container: impl Into<String>) -> Result<Self> {
        let container = container.into();
        SandboxRef::new("docker", &container).validate("docker", "connect")?;
        Ok(Self {
            client: Arc::new(client),
            container,
        })
    }

    pub fn connect_defaults(container: impl Into<String>) -> Result<Self> {
        Self::new(
            Docker::connect_with_defaults().map_err(|error| docker_error(error, "connect"))?,
            container,
        )
    }
}

#[async_trait]
impl ConnectionAccess for DockerConnection {
    fn backend(&self) -> &'static str {
        "docker"
    }
    fn capabilities(&self) -> ConnectionCapabilities {
        docker_connection_capabilities()
    }

    async fn exec(&self, request: ExecRequest) -> Result<ExecResult> {
        deadline(request.timeout, "docker", "exec", async {
            let exec = self
                .client
                .create_exec(
                    &self.container,
                    ExecConfig {
                        attach_stdin: Some(!request.stdin.is_empty()),
                        attach_stdout: Some(true),
                        attach_stderr: Some(true),
                        tty: Some(false),
                        cmd: Some(request.command.argv),
                        working_dir: request.command.cwd,
                        env: Some(
                            request
                                .command
                                .env
                                .into_iter()
                                .map(|(key, value)| format!("{key}={value}"))
                                .collect(),
                        ),
                        ..Default::default()
                    },
                )
                .await
                .map_err(|error| docker_error(error, "exec"))?;
            let StartExecResults::Attached {
                mut output,
                mut input,
            } = self
                .client
                .start_exec(&exec.id, None)
                .await
                .map_err(|error| docker_error(error, "exec"))?
            else {
                return Err(Error::new(
                    ErrorKind::Backend,
                    "docker",
                    "exec",
                    "Engine did not return an attached exec",
                ));
            };
            let write = async move {
                if !request.stdin.is_empty() {
                    input.write_all(&request.stdin).await.map_err(|_| {
                        Error::new(
                            ErrorKind::Transport,
                            "docker",
                            "exec",
                            "exec stdin write failed",
                        )
                    })?;
                    input.shutdown().await.map_err(|_| {
                        Error::new(
                            ErrorKind::Transport,
                            "docker",
                            "exec",
                            "exec stdin close failed",
                        )
                    })?;
                }
                Ok::<_, Error>(())
            };
            let max_output_bytes = request.max_output_bytes;
            let read = async {
                let mut capture = BoundedOutput::new(max_output_bytes);
                while let Some(chunk) = output.next().await {
                    match chunk.map_err(|error| docker_error(error, "exec"))? {
                        LogOutput::StdOut { message } | LogOutput::Console { message } => {
                            capture.push_stdout(&message)
                        }
                        LogOutput::StdErr { message } => capture.push_stderr(&message),
                        LogOutput::StdIn { .. } => {}
                    }
                }
                Ok::<_, Error>(capture)
            };
            let completion = async {
                loop {
                    let info = self
                        .client
                        .inspect_exec(&exec.id)
                        .await
                        .map_err(|error| docker_error(error, "exec"))?;
                    if info.running != Some(true) {
                        return info
                            .exit_code
                            .and_then(|code| i32::try_from(code).ok())
                            .map(ExitStatus::code)
                            .ok_or_else(|| {
                                Error::new(
                                    ErrorKind::Backend,
                                    "docker",
                                    "exec",
                                    "Engine returned no exit code",
                                )
                            });
                    }
                    tokio::time::sleep(Duration::from_millis(10)).await;
                }
            };
            tokio::pin!(completion);
            let wait = async {
                tokio::select! {
                    exit = &mut completion => exit,
                    result = write => {
                        if let Err(error) = result {
                            let info = self.client.inspect_exec(&exec.id).await
                                .map_err(|error| docker_error(error, "exec"))?;
                            if info.running == Some(true) {
                                return Err(error);
                            }
                        }
                        completion.await
                    }
                }
            };
            let (exit, capture) = tokio::try_join!(wait, read)?;
            Ok(capture.into_result(exit))
        })
        .await
    }

    async fn download_file(&self, path: &str) -> Result<Vec<u8>> {
        let mut stream = self.client.download_from_container(
            &self.container,
            Some(
                DownloadFromContainerOptionsBuilder::default()
                    .path(path)
                    .build(),
            ),
        );
        let mut tar_bytes = Vec::new();
        while let Some(chunk) = stream.next().await {
            let bytes = chunk.map_err(|error| docker_error(error, "download_file"))?;
            tar_bytes.extend_from_slice(&bytes);
        }
        tar_util::unpack_single_file(&tar_bytes, "docker", "download_file")
    }

    async fn upload_file(&self, path: &str, data: Vec<u8>) -> Result<()> {
        if path.ends_with('/') {
            return Err(Error::invalid(
                "docker",
                "upload_file",
                "target path must name a file, not a directory",
            ));
        }
        let is_absolute = path.starts_with('/');
        let segments: Vec<&str> = path.split('/').filter(|seg| !seg.is_empty()).collect();
        if segments.is_empty() || segments.iter().any(|seg| *seg == "." || *seg == "..") {
            return Err(Error::invalid(
                "docker",
                "upload_file",
                "target path must name a file",
            ));
        }
        // Start from the file's direct parent directory so --read-only rootfs containers
        // with writable mounts succeed without touching "/", walking upward only when
        // intermediate parent directories do not exist yet (HTTP 404 archive path miss).
        for prefix_len in (0..segments.len()).rev() {
            let target_dir = if is_absolute {
                if prefix_len == 0 {
                    "/".to_string()
                } else {
                    format!("/{}", segments[..prefix_len].join("/"))
                }
            } else if prefix_len == 0 {
                ".".to_string()
            } else {
                segments[..prefix_len].join("/")
            };
            let tar_path = segments[prefix_len..].join("/");
            let tar_bytes = tar_util::pack_single_file(&tar_path, &data);
            let res = self
                .client
                .upload_to_container(
                    &self.container,
                    Some(
                        UploadToContainerOptionsBuilder::default()
                            .path(&target_dir)
                            .no_overwrite_dir_non_dir("true")
                            .build(),
                    ),
                    body_full(bytes::Bytes::from(tar_bytes)),
                )
                .await;
            match res {
                Ok(()) => return Ok(()),
                Err(error) => {
                    let missing_archive_path = matches!(
                        &error,
                        bollard::errors::Error::DockerResponseServerError {
                            status_code: 404,
                            message,
                        } if !message
                            .trim_start()
                            .to_ascii_lowercase()
                            .starts_with("no such container")
                    );
                    if prefix_len > 0 && missing_archive_path {
                        continue;
                    }
                    return Err(docker_error(error, "upload_file"));
                }
            }
        }
        Err(Error::invalid(
            "docker",
            "upload_file",
            "target path must name a file",
        ))
    }

    async fn export_archive(&self, path: &str) -> Result<ByteStream> {
        let mut stream = self.client.download_from_container(
            &self.container,
            Some(
                DownloadFromContainerOptionsBuilder::default()
                    .path(path)
                    .build(),
            ),
        );
        let mut tar_bytes = Vec::new();
        while let Some(chunk) = stream.next().await {
            let bytes = chunk.map_err(|error| docker_error(error, "export_archive"))?;
            tar_bytes.extend_from_slice(&bytes);
        }
        let normalized =
            tar_util::normalize_docker_archive(&tar_bytes, path, "docker", "export_archive")?;
        let chunks: Vec<Result<Vec<u8>>> = normalized
            .chunks(64 * 1024)
            .map(|chunk| Ok(chunk.to_vec()))
            .collect();
        Ok(Box::pin(futures::stream::iter(chunks)))
    }

    async fn import_archive(&self, path: &str, mut archive: ByteStream) -> Result<()> {
        let mut tar_bytes = Vec::new();
        while let Some(chunk) = archive.next().await {
            tar_bytes.extend_from_slice(&chunk?);
        }
        self.client
            .upload_to_container(
                &self.container,
                Some(
                    UploadToContainerOptionsBuilder::default()
                        .path(path)
                        .build(),
                ),
                body_full(bytes::Bytes::from(tar_bytes)),
            )
            .await
            .map_err(|error| docker_error(error, "import_archive"))
    }
}

#[cfg(test)]
mod tests {
    use super::{format_url_host, parse_daemon_host};

    #[test]
    fn parse_daemon_host_covers_schemes_ipv6_wildcards_and_userinfo() {
        assert_eq!(parse_daemon_host(None), "127.0.0.1");
        assert_eq!(
            parse_daemon_host(Some("unix:///var/run/docker.sock")),
            "127.0.0.1"
        );
        assert_eq!(parse_daemon_host(Some("tcp://10.0.0.5:2375")), "10.0.0.5");
        assert_eq!(
            parse_daemon_host(Some("https://docker.internal:2376/v1")),
            "docker.internal"
        );
        assert_eq!(
            parse_daemon_host(Some("http://user:pass@192.168.1.9:2375")),
            "192.168.1.9"
        );
        assert_eq!(parse_daemon_host(Some("http://[::1]:2375")), "::1");
        assert_eq!(parse_daemon_host(Some("tcp://0.0.0.0:2375")), "127.0.0.1");
        assert_eq!(parse_daemon_host(Some("tcp://[::]:2375")), "127.0.0.1");
        assert_eq!(format_url_host("::1"), "[::1]");
        assert_eq!(format_url_host("127.0.0.1"), "127.0.0.1");
    }
}
