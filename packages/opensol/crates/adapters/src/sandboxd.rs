//! agent-sandbox sandboxd's native synchronous Execute gRPC, independent of Kubernetes lifecycle.
//!
//! Execute has no stdin field. Persistent Start is deliberately not exposed as a managed process:
//! upstream cancellation kills its process group and there is no reconnect/history API.

use async_trait::async_trait;
use opensol_core::{
    ConnectionCapabilities, ExecRequest, ExecResult, ExitStatus, Result, raw::ConnectionAccess,
};
use tonic::transport::Channel;

use crate::{
    grpc::{self, GrpcConfig},
    util::deadline,
};

/// Generated from the pinned sandboxd process.v1 schema.
pub mod protocol {
    tonic::include_proto!("process.v1");
}

/// Caller-supplied execution endpoint, never inferred from a Kubernetes identity.
#[derive(Clone, Debug, serde::Serialize, serde::Deserialize)]
pub struct SandboxdConfig {
    pub grpc: GrpcConfig,
}

impl SandboxdConfig {
    pub fn new(endpoint: impl Into<String>) -> Self {
        Self {
            grpc: GrpcConfig::new(endpoint),
        }
    }
}

#[derive(Clone)]
pub struct Sandboxd {
    client: protocol::process_service_client::ProcessServiceClient<Channel>,
    config: GrpcConfig,
}

impl Sandboxd {
    /// Bind within a Tokio runtime without network I/O; Execute performs the handshake.
    pub fn new(config: GrpcConfig) -> Result<Self> {
        Ok(Self {
            client: protocol::process_service_client::ProcessServiceClient::new(
                config.bind("sandboxd")?,
            ),
            config,
        })
    }

    pub async fn connect(config: GrpcConfig) -> Result<Self> {
        Ok(Self {
            client: protocol::process_service_client::ProcessServiceClient::new(
                config.connect("sandboxd").await?,
            ),
            config,
        })
    }
}

pub(crate) fn sandboxd_connection_capabilities() -> ConnectionCapabilities {
    ConnectionCapabilities {
        stdin: None,
        timeout: true,
        separate_stderr: true,
        cancellation: opensol_core::ExecCancellation::NoTargetTerminationGuarantee,
        transfer: None,
    }
}

#[async_trait]
impl ConnectionAccess for Sandboxd {
    fn backend(&self) -> &'static str {
        "sandboxd"
    }
    fn capabilities(&self) -> ConnectionCapabilities {
        sandboxd_connection_capabilities()
    }

    async fn exec(&self, request: ExecRequest) -> Result<ExecResult> {
        deadline(request.timeout, "sandboxd", "exec", async {
            let mut message = self.config.request(
                protocol::ExecuteRequest {
                    config: Some(protocol::ProcessConfig {
                        command: request.command.argv,
                        env_vars: request.command.env.into_iter().collect(),
                        cwd: request.command.cwd,
                    }),
                },
                "sandboxd",
            )?;
            message.metadata_mut().remove("grpc-timeout");
            if let Some(timeout) = request.timeout {
                message.set_timeout(timeout);
            }
            let response = self
                .client
                .clone()
                .execute(message)
                .await
                .map_err(|error| grpc::status(error, "sandboxd", "exec"))?
                .into_inner();
            let mut capture = opensol_core::BoundedOutput::new(request.max_output_bytes);
            capture.push_stdout(&response.stdout);
            capture.push_stderr(&response.stderr);
            Ok(capture.into_result(ExitStatus::code(response.exit_code)))
        })
        .await
    }
}
