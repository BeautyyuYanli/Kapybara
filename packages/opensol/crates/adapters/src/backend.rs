//! Unified built-in configuration and dispatch. The core does not enumerate providers.
//!
//! Binding performs no network I/O. E2B shares lazy envd clients per target, discovering
//! the endpoint on the first request; public clients retain the owning Backend.

use async_trait::async_trait;
use opensol_core::{
    Api, Backend, BackendAccess, BackendCapabilities, BackendDescriptor, Connection,
    ConnectionDependency, Error, FullCapabilities, OpenOptions, ProcessManager, Result,
    SandboxManager, SandboxRef, TargetRequirement,
};

#[derive(Clone, Debug, serde::Serialize, serde::Deserialize)]
#[serde(tag = "backend", content = "config", rename_all = "snake_case")]
pub enum BackendConfig {
    #[cfg(feature = "local")]
    Local(crate::local::LocalConfig),
    #[cfg(feature = "ssh")]
    Ssh(crate::ssh::SshConfig),
    #[cfg(feature = "docker")]
    Docker(crate::docker::DockerConfig),
    #[cfg(feature = "e2b")]
    E2b(crate::e2b::E2bConfig),
    #[cfg(feature = "envd")]
    Envd(crate::envd::EnvdConfig),
    #[cfg(feature = "agent-sandbox")]
    #[serde(rename = "agent-sandbox")]
    AgentSandbox(crate::agent_sandbox::AgentSandboxConfig),
    #[cfg(feature = "openshell")]
    #[serde(rename = "openshell")]
    OpenShell(crate::openshell::OpenShellConfig),
    #[cfg(feature = "sandboxd")]
    Sandboxd(crate::sandboxd::SandboxdConfig),
    #[cfg(feature = "pueue")]
    Pueue(crate::pueue::PueueConfig),
    #[cfg(feature = "tmux")]
    Tmux(crate::tmux::TmuxConfig),
}

#[derive(Copy, Clone)]
enum BuiltinKind {
    #[cfg(feature = "local")]
    Local,
    #[cfg(feature = "ssh")]
    Ssh,
    #[cfg(feature = "docker")]
    Docker,
    #[cfg(feature = "e2b")]
    E2b,
    #[cfg(feature = "envd")]
    Envd,
    #[cfg(feature = "agent-sandbox")]
    AgentSandbox,
    #[cfg(feature = "openshell")]
    OpenShell,
    #[cfg(feature = "sandboxd")]
    Sandboxd,
    #[cfg(feature = "pueue")]
    Pueue,
    #[cfg(feature = "tmux")]
    Tmux,
}

impl BuiltinKind {
    const ALL: &'static [Self] = &[
        #[cfg(feature = "local")]
        Self::Local,
        #[cfg(feature = "ssh")]
        Self::Ssh,
        #[cfg(feature = "docker")]
        Self::Docker,
        #[cfg(feature = "e2b")]
        Self::E2b,
        #[cfg(feature = "envd")]
        Self::Envd,
        #[cfg(feature = "agent-sandbox")]
        Self::AgentSandbox,
        #[cfg(feature = "openshell")]
        Self::OpenShell,
        #[cfg(feature = "sandboxd")]
        Self::Sandboxd,
        #[cfg(feature = "pueue")]
        Self::Pueue,
        #[cfg(feature = "tmux")]
        Self::Tmux,
    ];

    fn name(self) -> &'static str {
        match self {
            #[cfg(feature = "local")]
            Self::Local => "local",
            #[cfg(feature = "ssh")]
            Self::Ssh => "ssh",
            #[cfg(feature = "docker")]
            Self::Docker => "docker",
            #[cfg(feature = "e2b")]
            Self::E2b => "e2b",
            #[cfg(feature = "envd")]
            Self::Envd => "envd",
            #[cfg(feature = "agent-sandbox")]
            Self::AgentSandbox => "agent-sandbox",
            #[cfg(feature = "openshell")]
            Self::OpenShell => "openshell",
            #[cfg(feature = "sandboxd")]
            Self::Sandboxd => "sandboxd",
            #[cfg(feature = "pueue")]
            Self::Pueue => "pueue",
            #[cfg(feature = "tmux")]
            Self::Tmux => "tmux",
        }
    }

    fn backend_capabilities(self) -> BackendCapabilities {
        use ConnectionDependency as Dependency;
        use TargetRequirement as Target;
        let (sandboxes, connection, processes, connection_dependency) = match self {
            #[cfg(feature = "local")]
            Self::Local => (None, Some(Target::Forbidden), None, Dependency::Forbidden),
            #[cfg(feature = "ssh")]
            Self::Ssh => (None, Some(Target::Forbidden), None, Dependency::Forbidden),
            #[cfg(feature = "docker")]
            Self::Docker => (
                Some(Target::Forbidden),
                Some(Target::Required),
                None,
                Dependency::Forbidden,
            ),
            #[cfg(feature = "e2b")]
            Self::E2b => (
                Some(Target::Forbidden),
                Some(Target::Required),
                Some(Target::Required),
                Dependency::Forbidden,
            ),
            #[cfg(feature = "envd")]
            Self::Envd => (
                None,
                Some(Target::Forbidden),
                Some(Target::Forbidden),
                Dependency::Forbidden,
            ),
            #[cfg(feature = "agent-sandbox")]
            Self::AgentSandbox => (Some(Target::Forbidden), None, None, Dependency::Forbidden),
            #[cfg(feature = "openshell")]
            Self::OpenShell => (
                Some(Target::Forbidden),
                Some(Target::Required),
                None,
                Dependency::Forbidden,
            ),
            #[cfg(feature = "sandboxd")]
            Self::Sandboxd => (None, Some(Target::Forbidden), None, Dependency::Forbidden),
            #[cfg(feature = "pueue")]
            Self::Pueue => (None, None, Some(Target::Forbidden), Dependency::Required),
            #[cfg(feature = "tmux")]
            Self::Tmux => (None, None, Some(Target::Forbidden), Dependency::Required),
        };
        BackendCapabilities {
            sandboxes,
            connection,
            processes,
            connection_dependency,
        }
    }

    fn descriptor(self, pueue_has_directory: bool) -> BackendDescriptor {
        let _ = pueue_has_directory;
        let (sandbox_manager, connection, process_manager) = match self {
            #[cfg(feature = "local")]
            Self::Local => (
                None,
                Some(crate::local::local_connection_capabilities()),
                None,
            ),
            #[cfg(feature = "ssh")]
            Self::Ssh => (None, Some(crate::ssh::ssh_connection_capabilities()), None),
            #[cfg(feature = "docker")]
            Self::Docker => (
                Some(crate::docker::docker_sandbox_manager_capabilities()),
                Some(crate::docker::docker_connection_capabilities()),
                None,
            ),
            #[cfg(feature = "e2b")]
            Self::E2b => (
                Some(crate::e2b::e2b_sandbox_manager_capabilities()),
                Some(crate::envd::envd_connection_capabilities()),
                Some(crate::envd::envd_process_manager_capabilities()),
            ),
            #[cfg(feature = "envd")]
            Self::Envd => (
                None,
                Some(crate::envd::envd_connection_capabilities()),
                Some(crate::envd::envd_process_manager_capabilities()),
            ),
            #[cfg(feature = "agent-sandbox")]
            Self::AgentSandbox => (
                Some(opensol_core::SandboxManagerCapabilities::BASIC),
                None,
                None,
            ),
            #[cfg(feature = "openshell")]
            Self::OpenShell => (
                Some(crate::openshell::openshell_sandbox_manager_capabilities()),
                Some(crate::openshell::openshell_connection_capabilities()),
                None,
            ),
            #[cfg(feature = "sandboxd")]
            Self::Sandboxd => (
                None,
                Some(crate::sandboxd::sandboxd_connection_capabilities()),
                None,
            ),
            #[cfg(feature = "pueue")]
            Self::Pueue => (
                None,
                None,
                Some(crate::pueue::pueue_process_manager_capabilities(
                    pueue_has_directory,
                )),
            ),
            #[cfg(feature = "tmux")]
            Self::Tmux => (
                None,
                None,
                Some(crate::tmux::tmux_process_manager_capabilities()),
            ),
        };
        BackendDescriptor {
            backend: self.name().into(),
            capabilities: self.backend_capabilities(),
            sandbox_manager,
            connection,
            process_manager,
        }
    }
}

impl BackendConfig {
    fn kind(&self) -> BuiltinKind {
        match self {
            #[cfg(feature = "local")]
            Self::Local(_) => BuiltinKind::Local,
            #[cfg(feature = "ssh")]
            Self::Ssh(_) => BuiltinKind::Ssh,
            #[cfg(feature = "docker")]
            Self::Docker(_) => BuiltinKind::Docker,
            #[cfg(feature = "e2b")]
            Self::E2b(_) => BuiltinKind::E2b,
            #[cfg(feature = "envd")]
            Self::Envd(_) => BuiltinKind::Envd,
            #[cfg(feature = "agent-sandbox")]
            Self::AgentSandbox(_) => BuiltinKind::AgentSandbox,
            #[cfg(feature = "openshell")]
            Self::OpenShell(_) => BuiltinKind::OpenShell,
            #[cfg(feature = "sandboxd")]
            Self::Sandboxd(_) => BuiltinKind::Sandboxd,
            #[cfg(feature = "pueue")]
            Self::Pueue(_) => BuiltinKind::Pueue,
            #[cfg(feature = "tmux")]
            Self::Tmux(_) => BuiltinKind::Tmux,
        }
    }

    /// Shared route description for configuration discovery and runtime binding validation.
    pub fn capabilities(&self) -> BackendCapabilities {
        self.kind().backend_capabilities()
    }

    pub fn backend(&self) -> &'static str {
        self.kind().name()
    }

    /// Zero-I/O static capability aggregation across all three OpenSOL layers for this config.
    pub fn inspect_capabilities(&self) -> FullCapabilities {
        #[cfg(feature = "pueue")]
        let pueue_has_dir = matches!(self, Self::Pueue(config) if config.pueue_directory.is_some());
        #[cfg(not(feature = "pueue"))]
        let pueue_has_dir = false;
        let desc = self.kind().descriptor(pueue_has_dir);
        FullCapabilities {
            backend_name: desc.backend,
            backend: desc.capabilities,
            sandbox_manager: desc.sandbox_manager,
            connection: desc.connection,
            process_manager: desc.process_manager,
        }
    }
}

/// Lists all compiled-in OpenSOL backends with their static, zero-I/O capability trees.
pub fn list_backends() -> Vec<BackendDescriptor> {
    BuiltinKind::ALL
        .iter()
        .map(|kind| kind.descriptor(false))
        .collect()
}

fn binding(
    kind: &str,
    capabilities: BackendCapabilities,
    api: Api,
    target: Option<&SandboxRef>,
) -> Result<()> {
    let requirement = match api {
        Api::Sandboxes => capabilities.sandboxes,
        Api::Connection => capabilities.connection,
        Api::Processes => capabilities.processes,
    }
    .ok_or_else(|| Error::unsupported(kind, "open"))?;
    match (requirement, target) {
        (TargetRequirement::Required, Some(reference)) => reference.validate(kind, "open"),
        (TargetRequirement::Required, None) => Err(Error::invalid(
            kind,
            "open",
            "SandboxRef target is required",
        )),
        (TargetRequirement::Forbidden, Some(_)) => Err(Error::invalid(
            kind,
            "open",
            "this API does not accept a sandbox target",
        )),
        (TargetRequirement::Forbidden, None) => Ok(()),
    }
}

fn dependency(kind: &str, capabilities: BackendCapabilities, present: bool) -> Result<()> {
    if (capabilities.connection_dependency == ConnectionDependency::Required) != present {
        return Err(Error::invalid(
            kind,
            "open",
            "Pueue/Tmux require an explicit Connection; other backends do not accept one",
        ));
    }
    Ok(())
}

#[derive(Clone)]
enum Native {
    #[cfg(feature = "local")]
    Local,
    #[cfg(feature = "ssh")]
    Ssh(crate::ssh::Ssh),
    #[cfg(feature = "docker")]
    Docker(crate::docker::DockerSandboxManager),
    #[cfg(feature = "e2b")]
    E2b(crate::e2b::E2bSandboxManager),
    #[cfg(feature = "envd")]
    Envd(crate::envd::Envd),
    #[cfg(feature = "agent-sandbox")]
    AgentSandbox(crate::agent_sandbox::AgentSandboxManager),
    #[cfg(feature = "openshell")]
    OpenShell(crate::openshell::OpenShellSandboxManager),
    #[cfg(feature = "sandboxd")]
    Sandboxd(crate::sandboxd::Sandboxd),
    #[cfg(feature = "pueue")]
    Pueue(crate::pueue::Pueue),
    #[cfg(feature = "tmux")]
    Tmux(crate::tmux::Tmux),
}

struct Context {
    config: BackendConfig,
    native: Native,
    #[cfg(feature = "e2b")]
    envd: std::sync::Mutex<std::collections::HashMap<String, crate::envd::Envd>>,
}

#[async_trait]
impl opensol_core::BackendConfig for BackendConfig {
    fn capabilities(&self) -> BackendCapabilities {
        self.capabilities()
    }
    fn validate_open(&self, api: Api, options: &OpenOptions) -> Result<()> {
        binding(
            self.backend(),
            self.capabilities(),
            api,
            options.target.as_ref(),
        )?;
        dependency(
            self.backend(),
            self.capabilities(),
            options.connection.is_some(),
        )
    }

    async fn open(&self, connection: Option<Connection>) -> Result<Backend> {
        dependency(self.backend(), self.capabilities(), connection.is_some())?;
        let native = match self {
            #[cfg(feature = "local")]
            Self::Local(_) => Native::Local,
            #[cfg(feature = "ssh")]
            Self::Ssh(config) => Native::Ssh(crate::ssh::Ssh::new(config.clone())?),
            #[cfg(feature = "docker")]
            Self::Docker(config) => Native::Docker(
                crate::docker::DockerSandboxManager::connect_defaults(config.clone())?,
            ),
            #[cfg(feature = "e2b")]
            Self::E2b(config) => Native::E2b(crate::e2b::E2bSandboxManager::new(config.clone())?),
            #[cfg(feature = "envd")]
            Self::Envd(config) => Native::Envd(crate::envd::Envd::new(config.clone())?),
            #[cfg(feature = "agent-sandbox")]
            Self::AgentSandbox(config) => Native::AgentSandbox(
                crate::agent_sandbox::AgentSandboxManager::new(config.clone())?,
            ),
            #[cfg(feature = "openshell")]
            Self::OpenShell(config) => {
                Native::OpenShell(crate::openshell::OpenShellSandboxManager::new(
                    config.grpc.clone(),
                    config.workspace.clone(),
                )?)
            }
            #[cfg(feature = "sandboxd")]
            Self::Sandboxd(config) => {
                Native::Sandboxd(crate::sandboxd::Sandboxd::new(config.grpc.clone())?)
            }
            #[cfg(feature = "pueue")]
            Self::Pueue(config) => Native::Pueue(crate::pueue::Pueue::new(
                connection.expect("validated dependency"),
                config.clone(),
            )?),
            #[cfg(feature = "tmux")]
            Self::Tmux(config) => Native::Tmux(crate::tmux::Tmux::new(
                connection.expect("validated dependency"),
                config.clone(),
            )?),
        };
        Ok(Backend::new(Context {
            config: self.clone(),
            native,
            #[cfg(feature = "e2b")]
            envd: Default::default(),
        }))
    }
}

impl Context {
    #[cfg(feature = "e2b")]
    fn envd(
        &self,
        client: &crate::e2b::E2bSandboxManager,
        target: &SandboxRef,
    ) -> crate::envd::Envd {
        self.envd
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner)
            .entry(target.id.clone())
            .or_insert_with(|| crate::envd::Envd::for_sandbox(client.clone(), target.clone()))
            .clone()
    }
}

#[async_trait]
impl BackendAccess for Context {
    fn backend(&self) -> &'static str {
        self.config.backend()
    }
    fn capabilities(&self) -> BackendCapabilities {
        self.config.capabilities()
    }
    fn inspect_capabilities(&self) -> FullCapabilities {
        #[cfg_attr(not(any(feature = "tmux", feature = "pueue")), allow(unused_mut))]
        let mut caps = self.config.inspect_capabilities();
        #[cfg(feature = "tmux")]
        if let Native::Tmux(client) = &self.native {
            caps.process_manager = Some(opensol_core::raw::ProcessManagerAccess::capabilities(
                client,
            ));
        }
        #[cfg(feature = "pueue")]
        if let Native::Pueue(client) = &self.native {
            caps.process_manager = Some(opensol_core::raw::ProcessManagerAccess::capabilities(
                client,
            ));
        }
        caps
    }
    fn validate_open(&self, api: Api, target: Option<&SandboxRef>) -> Result<()> {
        binding(self.backend(), self.capabilities(), api, target)
    }
    fn sandboxes(&self) -> Result<SandboxManager> {
        match &self.native {
            #[cfg(feature = "docker")]
            Native::Docker(client) => Ok(client.sandboxes()),
            #[cfg(feature = "e2b")]
            Native::E2b(client) => Ok(client.sandboxes()),
            #[cfg(feature = "agent-sandbox")]
            Native::AgentSandbox(client) => Ok(SandboxManager::new(client.clone())),
            #[cfg(feature = "openshell")]
            Native::OpenShell(client) => Ok(client.sandboxes()),
            #[allow(unreachable_patterns)]
            _ => Err(Error::unsupported(self.backend(), "open_sandboxes")),
        }
    }
    async fn connection(&self, _target: Option<&SandboxRef>) -> Result<Connection> {
        match &self.native {
            #[cfg(feature = "local")]
            Native::Local => Ok(Connection::new(crate::local::Local)),
            #[cfg(feature = "ssh")]
            Native::Ssh(client) => Ok(Connection::new(client.clone())),
            #[cfg(feature = "docker")]
            Native::Docker(client) => client.connection(_target.expect("validated target")),
            #[cfg(feature = "e2b")]
            Native::E2b(client) => Ok(self
                .envd(client, _target.expect("validated target"))
                .connection()),
            #[cfg(feature = "envd")]
            Native::Envd(client) => Ok(client.connection()),
            #[cfg(feature = "openshell")]
            Native::OpenShell(client) => client.connection(_target.expect("validated target")),
            #[cfg(feature = "sandboxd")]
            Native::Sandboxd(client) => Ok(Connection::new(client.clone())),
            #[allow(unreachable_patterns)]
            _ => Err(Error::unsupported(self.backend(), "open_connection")),
        }
    }
    async fn processes(&self, _target: Option<&SandboxRef>) -> Result<ProcessManager> {
        match &self.native {
            #[cfg(feature = "e2b")]
            Native::E2b(client) => Ok(self
                .envd(client, _target.expect("validated target"))
                .processes()),
            #[cfg(feature = "envd")]
            Native::Envd(client) => Ok(client.processes()),
            #[cfg(feature = "pueue")]
            Native::Pueue(client) => Ok(ProcessManager::new(client.clone())),
            #[cfg(feature = "tmux")]
            Native::Tmux(client) => Ok(ProcessManager::new(client.clone())),
            #[allow(unreachable_patterns)]
            _ => Err(Error::unsupported(self.backend(), "open_processes")),
        }
    }
}

// Native configuration structs also work directly with the core open methods.
macro_rules! config_source {
    ($feature:literal, $config:path, $variant:ident) => {
        #[cfg(feature = $feature)]
        #[async_trait]
        impl opensol_core::BackendConfig for $config {
            fn capabilities(&self) -> BackendCapabilities {
                BackendConfig::$variant(self.clone()).capabilities()
            }
            fn validate_open(&self, api: Api, options: &OpenOptions) -> Result<()> {
                opensol_core::BackendConfig::validate_open(
                    &BackendConfig::$variant(self.clone()),
                    api,
                    options,
                )
            }
            async fn open(&self, connection: Option<Connection>) -> Result<Backend> {
                opensol_core::BackendConfig::open(
                    &BackendConfig::$variant(self.clone()),
                    connection,
                )
                .await
            }
        }
    };
}
config_source!("local", crate::local::LocalConfig, Local);
config_source!("ssh", crate::ssh::SshConfig, Ssh);
config_source!("docker", crate::docker::DockerConfig, Docker);
config_source!("e2b", crate::e2b::E2bConfig, E2b);
config_source!("envd", crate::envd::EnvdConfig, Envd);
config_source!(
    "agent-sandbox",
    crate::agent_sandbox::AgentSandboxConfig,
    AgentSandbox
);
config_source!("openshell", crate::openshell::OpenShellConfig, OpenShell);
config_source!("sandboxd", crate::sandboxd::SandboxdConfig, Sandboxd);
config_source!("pueue", crate::pueue::PueueConfig, Pueue);
config_source!("tmux", crate::tmux::TmuxConfig, Tmux);
