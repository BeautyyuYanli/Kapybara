//! E2B control-plane HTTP lifecycle and explicit composition with the native envd client.
//!
//! Stop takes a full-memory pause, start uses v2 connect/resume, and fork uses the native fork API.
//! Inspect and envd connection discovery do not resume paused sandboxes. No side effect is retried.

use std::{
    collections::{BTreeMap, HashSet},
    time::Duration,
};

use async_trait::async_trait;
use opensol_core::{
    CreateOptions, Error, ErrorKind, ExposedEndpoint, ForkCapabilities, Result, SandboxInfo,
    SandboxManager, SandboxManagerCapabilities, SandboxRef, SandboxSpec, SandboxState,
    raw::SandboxManagerAccess,
};
use reqwest::{Client, Method, Url, header::HeaderValue};
use serde::Deserialize;
use serde_json::{Value, json};

use crate::{
    envd::{Envd, EnvdConfig},
    http,
    secret::Secret,
};

/// Default lifetime for each create, resume and fork operation, independently of HTTP deadlines.
pub const DEFAULT_SANDBOX_TIMEOUT: u32 = 300;

/// Control plane access and envd routing, without a cached creation request.
#[derive(Clone, serde::Serialize, serde::Deserialize)]
pub struct E2bConfig {
    pub api_endpoint: String,
    pub api_key: Secret,
    pub request_timeout: Duration,
    pub sandbox_domain: String,
    pub envd_endpoint: Option<String>,
}

impl E2bConfig {
    pub fn new(api_key: Secret) -> Self {
        Self {
            api_endpoint: "https://api.e2b.app".into(),
            api_key,
            request_timeout: Duration::from_secs(30),
            sandbox_domain: "e2b.app".into(),
            envd_endpoint: None,
        }
    }
}

impl std::fmt::Debug for E2bConfig {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        formatter
            .debug_struct("E2bConfig")
            .field("api_key", &self.api_key)
            .field("endpoints", &"[configured]")
            .finish()
    }
}

/// Per-create native options. Timeout is sandbox lifetime, not an HTTP request deadline.
#[derive(Clone, serde::Serialize, serde::Deserialize)]
pub struct E2bSandboxSpec {
    #[serde(flatten)]
    pub options: CreateOptions,
    pub template: String,
    pub sandbox_timeout: u32,
    pub auto_pause: bool,
    pub metadata: BTreeMap<String, String>,
    pub env: BTreeMap<String, String>,
}

impl Default for E2bSandboxSpec {
    fn default() -> Self {
        Self {
            options: CreateOptions::default(),
            template: "base".into(),
            sandbox_timeout: DEFAULT_SANDBOX_TIMEOUT,
            auto_pause: false,
            metadata: BTreeMap::new(),
            env: BTreeMap::new(),
        }
    }
}

impl From<E2bSandboxSpec> for SandboxSpec {
    fn from(spec: E2bSandboxSpec) -> Self {
        Self::new("e2b", spec.options.clone(), spec)
    }
}

/// A provider client, separate from the envd connection/process-manager object for a sandbox.
#[derive(Clone)]
pub struct E2bSandboxManager {
    client: Client,
    endpoint: Url,
    key: HeaderValue,
    config: E2bConfig,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
struct Sandbox {
    #[serde(rename = "sandboxID")]
    sandbox_id: String,
    #[serde(default)]
    state: Option<String>,
    #[serde(default)]
    domain: Option<String>,
    #[serde(default)]
    envd_access_token: Option<String>,
    #[serde(default)]
    traffic_access_token: Option<String>,
    #[serde(default)]
    end_at: Option<String>,
    #[serde(default)]
    timeout: Option<u64>,
    #[serde(default)]
    metadata: BTreeMap<String, String>,
}

fn is_valid_dns_label(label: &str) -> bool {
    !label.is_empty()
        && label.len() <= 63
        && !label.starts_with('-')
        && !label.ends_with('-')
        && label
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b == b'-')
}

fn validate_sandbox_domain<'a>(domain: &'a str, operation: &str) -> Result<&'a str> {
    if domain.is_empty()
        || domain.len() > 253
        || domain != domain.trim()
        || domain.starts_with('.')
        || domain.ends_with('.')
        || domain.chars().any(|c| {
            c.is_control()
                || c.is_whitespace()
                || matches!(c, ':' | '@' | '?' | '#' | '\\' | '/' | '\0')
        })
        || !domain.split('.').all(is_valid_dns_label)
    {
        return Err(Error::invalid(
            "e2b",
            operation,
            "sandbox_domain must be a valid hostname",
        ));
    }
    let expected_host = domain.to_ascii_lowercase();
    let probe = format!("https://{expected_host}");
    let parsed = http::endpoint(&probe, "e2b")
        .map_err(|_| Error::invalid("e2b", operation, "sandbox_domain must be a valid hostname"))?;
    if parsed.scheme() != "https"
        || parsed.port().is_some()
        || !parsed.username().is_empty()
        || parsed.password().is_some()
        || parsed.query().is_some()
        || parsed.fragment().is_some()
        || parsed.path() != "/"
        || parsed.host_str() != Some(expected_host.as_str())
    {
        return Err(Error::invalid(
            "e2b",
            operation,
            "sandbox_domain must be a valid hostname",
        ));
    }
    Ok(domain)
}

fn validate_sandbox_id_label<'a>(sandbox_id: &'a str, operation: &str) -> Result<&'a str> {
    if sandbox_id.is_empty()
        || sandbox_id.len() > 63
        || sandbox_id.starts_with('-')
        || sandbox_id.ends_with('-')
        || !sandbox_id
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b == b'-' || b == b'_')
    {
        return Err(Error::invalid(
            "e2b",
            operation,
            "sandbox_id must be a single valid hostname label",
        ));
    }
    Ok(sandbox_id)
}

fn build_sandbox_service_url(
    port: u16,
    sandbox_id: &str,
    raw_domain: &str,
    operation: &str,
) -> Result<String> {
    let id = validate_sandbox_id_label(sandbox_id, operation)?;
    let domain = validate_sandbox_domain(raw_domain, operation)?;
    let first_label = format!("{port}-{id}");
    if first_label.len() > 63 {
        return Err(Error::invalid(
            "e2b",
            operation,
            "sandbox service hostname label exceeds 63 bytes",
        ));
    }
    let expected_host = format!("{first_label}.{domain}").to_ascii_lowercase();
    if expected_host.len() > 253 {
        return Err(Error::invalid(
            "e2b",
            operation,
            "sandbox service hostname exceeds 253 bytes",
        ));
    }
    let url = format!("https://{first_label}.{domain}");
    let parsed = http::endpoint(&url, "e2b")?;
    if parsed.scheme() != "https"
        || parsed.port().is_some()
        || !parsed.username().is_empty()
        || parsed.password().is_some()
        || parsed.query().is_some()
        || parsed.fragment().is_some()
        || parsed.path() != "/"
        || parsed.host_str() != Some(expected_host.as_str())
    {
        return Err(response_error(operation));
    }
    Ok(url)
}

impl E2bSandboxManager {
    pub fn sandboxes(&self) -> SandboxManager {
        SandboxManager::new(self.clone())
    }

    pub fn new(config: E2bConfig) -> Result<Self> {
        if config.request_timeout.is_zero() {
            return Err(Error::invalid(
                "e2b",
                "configure",
                "positive request timeout is required",
            ));
        }
        validate_sandbox_domain(&config.sandbox_domain, "configure")?;
        if let Some(endpoint) = &config.envd_endpoint {
            http::endpoint(endpoint, "e2b")?;
        }
        Ok(Self {
            client: http::client("e2b")?,
            endpoint: http::endpoint(&config.api_endpoint, "e2b")?,
            key: http::secret_header(config.api_key.expose(), "e2b")?,
            config,
        })
    }

    async fn request(
        &self,
        method: Method,
        path: &[&str],
        body: Option<Value>,
        operation: &str,
    ) -> Result<Option<Value>> {
        let mut request = self
            .client
            .request(method, http::url(&self.endpoint, path))
            .header("x-api-key", self.key.clone())
            .timeout(self.config.request_timeout);
        if let Some(body) = body {
            request = request.json(&body);
        }
        let response = http::check(
            request
                .send()
                .await
                .map_err(|error| http::transport(error, "e2b", operation))?,
            "e2b",
            operation,
        )?;
        if response.status() == reqwest::StatusCode::NO_CONTENT {
            return Ok(None);
        }
        let body = response
            .bytes()
            .await
            .map_err(|error| http::transport(error, "e2b", operation))?;
        let value = serde_json::from_slice(&body).map_err(|_| {
            Error::new(
                ErrorKind::Backend,
                "e2b",
                operation,
                "invalid E2B JSON response",
            )
        })?;
        Ok(Some(value))
    }

    fn sandbox(&self, value: Option<Value>, operation: &str) -> Result<Sandbox> {
        let sandbox: Sandbox =
            serde_json::from_value(value.ok_or_else(|| response_error(operation))?)
                .map_err(|_| response_error(operation))?;
        if sandbox.sandbox_id.is_empty() {
            return Err(response_error(operation));
        }
        Ok(sandbox)
    }

    pub(crate) fn request_timeout(&self) -> Duration {
        self.config.request_timeout
    }

    /// Discovers credentials using read-only inspect, then binds both layer 2 and layer 3 to envd.
    pub async fn envd(&self, resource: &SandboxRef) -> Result<Envd> {
        resource.validate("e2b", "envd")?;
        let sandbox = self.sandbox(
            self.request(Method::GET, &["sandboxes", &resource.id], None, "envd")
                .await?,
            "envd",
        )?;
        if sandbox.sandbox_id != resource.id {
            return Err(response_error("envd"));
        }
        let endpoint = match &self.config.envd_endpoint {
            Some(configured) => configured.clone(),
            None => {
                let raw_domain = sandbox
                    .domain
                    .as_deref()
                    .filter(|value| !value.is_empty())
                    .unwrap_or(&self.config.sandbox_domain);
                build_sandbox_service_url(49983, &sandbox.sandbox_id, raw_domain, "envd")
                    .map_err(|_| response_error("envd"))?
            }
        };
        let mut config = EnvdConfig::new(endpoint);
        config.sandbox_id = Some(sandbox.sandbox_id);
        config.access_token = sandbox
            .envd_access_token
            .filter(|value| !value.is_empty())
            .map(Secret::new);
        config.request_timeout = self.config.request_timeout;
        Envd::with_client(config, self.client.clone())
    }
}

fn response_error(operation: &str) -> Error {
    Error::new(
        ErrorKind::Backend,
        "e2b",
        operation,
        "unexpected E2B response",
    )
}

fn sandbox_info(sandbox: Sandbox) -> SandboxInfo {
    let native_state = sandbox.state.unwrap_or_else(|| "unknown".into());
    let state = match native_state.as_str() {
        "running" => SandboxState::Running,
        "paused" => SandboxState::Stopped,
        _ => SandboxState::Unknown,
    };
    SandboxInfo {
        sandbox: SandboxRef::new("e2b", sandbox.sandbox_id),
        name: sandbox.metadata.get("name").cloned(),
        labels: sandbox.metadata,
        state,
        native_state,
        expires_at: sandbox.end_at.filter(|value| !value.is_empty()),
        idle_timeout_seconds: sandbox.timeout,
    }
}

pub(crate) fn e2b_sandbox_manager_capabilities() -> SandboxManagerCapabilities {
    SandboxManagerCapabilities {
        sandbox: opensol_core::SandboxCapabilities {
            fork: Some(ForkCapabilities {
                preserves_memory: true,
                supports_immutable_point: false,
            }),
            stop: Some(opensol_core::StopCapabilities {
                preserves_memory: true,
            }),
            set_timeout: true,
            port_exposure: true,
            ..SandboxManagerCapabilities::BASIC.sandbox
        },
        ..SandboxManagerCapabilities::BASIC
    }
}

#[async_trait]
impl SandboxManagerAccess for E2bSandboxManager {
    fn backend(&self) -> &'static str {
        "e2b"
    }
    fn capabilities(&self) -> SandboxManagerCapabilities {
        e2b_sandbox_manager_capabilities()
    }

    async fn list(&self) -> Result<Vec<SandboxInfo>> {
        let mut sandboxes = Vec::new();
        let mut next_token = None;
        let mut tokens = HashSet::new();
        loop {
            let mut request = self
                .client
                .get(http::url(&self.endpoint, &["v2", "sandboxes"]))
                .header("x-api-key", self.key.clone())
                .timeout(self.config.request_timeout)
                .query(&[("state", "running,paused"), ("limit", "100")]);
            if let Some(token) = &next_token {
                request = request.query(&[("nextToken", token)]);
            }
            let response = http::check(
                request
                    .send()
                    .await
                    .map_err(|error| http::transport(error, "e2b", "list"))?,
                "e2b",
                "list",
            )?;
            next_token = response
                .headers()
                .get("x-next-token")
                .map(|token| {
                    token
                        .to_str()
                        .map(str::to_owned)
                        .map_err(|_| response_error("list"))
                })
                .transpose()?
                .filter(|token| !token.is_empty());
            let bytes = response
                .bytes()
                .await
                .map_err(|error| http::transport(error, "e2b", "list"))?;
            let page: Vec<Sandbox> =
                serde_json::from_slice(&bytes).map_err(|_| response_error("list"))?;
            for sandbox in page {
                if sandbox.sandbox_id.is_empty() {
                    return Err(response_error("list"));
                }
                sandboxes.push(sandbox_info(sandbox));
            }
            let Some(token) = &next_token else {
                break;
            };
            if !tokens.insert(token.clone()) {
                return Err(response_error("list"));
            }
        }
        Ok(sandboxes)
    }

    async fn create(&self, spec: SandboxSpec) -> Result<SandboxRef> {
        let config = spec.payload::<E2bSandboxSpec>("e2b")?;
        if config.template.is_empty()
            || config.template.contains('\0')
            || config.sandbox_timeout == 0
            || config.sandbox_timeout > i32::MAX as u32
        {
            return Err(Error::invalid(
                "e2b",
                "create",
                "template and a positive native timeout are required",
            ));
        }
        opensol_core::Command {
            argv: vec!["env".into()],
            cwd: None,
            env: config.env.clone(),
        }
        .validate("e2b", "create")?;
        let mut metadata = config.metadata.clone();
        metadata.extend(spec.options.labels.clone());
        if let Some(name) = &spec.options.name {
            metadata.insert("name".into(), name.clone());
        }
        let body = json!({ "templateID": config.template, "timeout": config.sandbox_timeout,
            "autoPause": config.auto_pause, "autoPauseMemory": true, "metadata": metadata, "envVars": config.env });
        let sandbox = self.sandbox(
            self.request(Method::POST, &["v2", "sandboxes"], Some(body), "create")
                .await?,
            "create",
        )?;
        Ok(SandboxRef::new("e2b", sandbox.sandbox_id))
    }

    async fn inspect(&self, resource: &SandboxRef) -> Result<SandboxInfo> {
        let sandbox = self.sandbox(
            self.request(Method::GET, &["sandboxes", &resource.id], None, "inspect")
                .await?,
            "inspect",
        )?;
        if sandbox.sandbox_id != resource.id {
            return Err(response_error("inspect"));
        }
        Ok(sandbox_info(sandbox))
    }

    async fn start(&self, resource: &SandboxRef) -> Result<()> {
        self.sandbox(
            self.request(
                Method::POST,
                &["v2", "sandboxes", &resource.id, "connect"],
                Some(json!({ "timeout": DEFAULT_SANDBOX_TIMEOUT, "memory": true })),
                "start",
            )
            .await?,
            "start",
        )?;
        Ok(())
    }

    async fn stop(&self, resource: &SandboxRef) -> Result<()> {
        self.request(
            Method::POST,
            &["sandboxes", &resource.id, "pause"],
            Some(json!({ "memory": true })),
            "stop",
        )
        .await?;
        Ok(())
    }

    async fn delete(&self, resource: &SandboxRef) -> Result<()> {
        self.request(Method::DELETE, &["sandboxes", &resource.id], None, "delete")
            .await?;
        Ok(())
    }

    async fn fork(&self, resource: &SandboxRef) -> Result<SandboxRef> {
        let value = self
            .request(
                Method::POST,
                &["sandboxes", &resource.id, "fork"],
                Some(json!({ "count": 1, "timeout": DEFAULT_SANDBOX_TIMEOUT })),
                "fork",
            )
            .await?
            .ok_or_else(|| response_error("fork"))?;
        let results = value
            .as_array()
            .filter(|items| items.len() == 1)
            .ok_or_else(|| response_error("fork"))?;
        let result = &results[0];
        if result.get("error").is_some_and(|error| !error.is_null()) {
            return Err(Error::new(
                ErrorKind::Backend,
                "e2b",
                "fork",
                "E2B reported a per-fork failure (HTTP success does not imply fork success)",
            ));
        }
        let sandbox = self.sandbox(result.get("sandbox").cloned(), "fork")?;
        Ok(SandboxRef::new("e2b", sandbox.sandbox_id))
    }

    async fn set_timeout(&self, resource: &SandboxRef, timeout: Duration) -> Result<()> {
        let secs = timeout
            .as_secs()
            .saturating_add(u64::from(timeout.subsec_nanos() > 0));
        if secs == 0 || secs > i32::MAX as u64 {
            return Err(Error::invalid(
                "e2b",
                "set_timeout",
                "timeout seconds must be positive and fit in 32-bit integer",
            ));
        }
        self.request(
            Method::POST,
            &["sandboxes", &resource.id, "timeout"],
            Some(json!({ "timeout": secs as u32 })),
            "set_timeout",
        )
        .await?;
        Ok(())
    }

    async fn expose_port(&self, resource: &SandboxRef, port: u16) -> Result<ExposedEndpoint> {
        let sandbox = self.sandbox(
            self.request(
                Method::GET,
                &["sandboxes", &resource.id],
                None,
                "expose_port",
            )
            .await?,
            "expose_port",
        )?;
        if sandbox.sandbox_id != resource.id {
            return Err(response_error("expose_port"));
        }
        let raw_domain = sandbox
            .domain
            .as_deref()
            .filter(|value| !value.is_empty())
            .unwrap_or(&self.config.sandbox_domain);
        let url = build_sandbox_service_url(port, &sandbox.sandbox_id, raw_domain, "expose_port")
            .map_err(|_| response_error("expose_port"))?;
        let mut headers = BTreeMap::new();
        if let Some(token) = sandbox
            .traffic_access_token
            .filter(|value| !value.is_empty())
        {
            headers.insert("e2b-traffic-access-token".into(), token);
        }
        Ok(ExposedEndpoint {
            url,
            headers,
            tls_ca: None,
        })
    }
}
