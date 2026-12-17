//! In-process protocol and contract tests for OpenSOL upstream capabilities O1-O6.

#![cfg(all(
    feature = "local",
    feature = "ssh",
    feature = "docker",
    feature = "e2b",
    feature = "envd",
    feature = "openshell",
    feature = "agent-sandbox",
    feature = "sandboxd",
    feature = "pueue",
    feature = "tmux"
))]

use std::{
    collections::BTreeMap,
    sync::{Arc, Mutex},
    time::Duration,
};

use axum::{
    Json, Router,
    extract::{Path as AxumPath, Query, State},
    http::{HeaderMap, StatusCode},
    routing::{get, post},
};
use futures::StreamExt;
use opensol_adapters::{
    BackendConfig,
    agent_sandbox::AgentSandboxConfig,
    docker::DockerConfig,
    e2b::{E2bConfig, E2bSandboxManager},
    envd::{Envd, EnvdConfig},
    local::{Local, LocalConfig},
    pueue::PueueConfig,
    sandboxd::SandboxdConfig,
    secret::Secret,
};
use opensol_core::{
    Backend, Command, Connection, ErrorKind, ExecRequest, ForkCapabilities, ProcessManager,
    SandboxManager, SandboxRef, TransferCapabilities,
};
use serde_json::{Value, json};
use tempfile::TempDir;
use tokio::net::TcpListener;

#[derive(Default)]
struct E2bFixtureState {
    timeout_calls: Vec<(String, Value)>,
    uploaded_files: BTreeMap<String, Vec<u8>>,
}

#[tokio::test]
async fn o1_o2_o5_o6_e2b_timeout_expose_port_metadata_and_structured_fork() {
    let state = Arc::new(Mutex::new(E2bFixtureState::default()));
    let app = Router::new()
        .route(
            "/sandboxes/{id}",
            get(|AxumPath(id): AxumPath<String>| async move {
                let domain = if id == "sbx_bad_domain" {
                    Some("evil.example@attacker.invalid?x=1")
                } else if id == "sbx_no_domain" {
                    None
                } else if id == "sbx_empty_domain" {
                    Some("")
                } else {
                    Some("sandbox.example.test")
                };
                Json(json!({
                    "sandboxID": id,
                    "state": "running",
                    "domain": domain,
                    "endAt": "2026-12-17T16:30:00Z",
                    "timeout": 600,
                    "trafficAccessToken": "traffic-tok-123",
                    "envdAccessToken": "envd-tok-456",
                    "metadata": { "name": "demo" }
                }))
            }),
        )
        .route(
            "/sandboxes/{id}/timeout",
            post(
                |AxumPath(id): AxumPath<String>,
                 State(state): State<Arc<Mutex<E2bFixtureState>>>,
                 Json(body): Json<Value>| async move {
                    state.lock().unwrap().timeout_calls.push((id, body));
                    StatusCode::NO_CONTENT
                },
            ),
        )
        .route(
            "/files",
            get(
                |Query(params): Query<BTreeMap<String, String>>,
                 State(state): State<Arc<Mutex<E2bFixtureState>>>| async move {
                    let path = params.get("path").cloned().unwrap_or_default();
                    match state.lock().unwrap().uploaded_files.get(&path).cloned() {
                        Some(data) => (StatusCode::OK, data),
                        None => (StatusCode::NOT_FOUND, Vec::new()),
                    }
                },
            )
            .post(
                |Query(params): Query<BTreeMap<String, String>>,
                 headers: HeaderMap,
                 State(state): State<Arc<Mutex<E2bFixtureState>>>,
                 body: axum::body::Bytes| async move {
                    let content_type = headers
                        .get("content-type")
                        .and_then(|v| v.to_str().ok())
                        .unwrap_or("");
                    assert!(content_type.starts_with("multipart/form-data; boundary="));
                    let boundary = content_type.split("boundary=").nth(1).unwrap().to_string();
                    let delim = format!("--{boundary}");
                    let raw = body.as_ref();
                    let header_end = raw.windows(4).position(|w| w == b"\r\n\r\n").unwrap() + 4;
                    let tail_marker = format!("\r\n{delim}--");
                    let tail_pos = raw[header_end..]
                        .windows(tail_marker.len())
                        .position(|w| w == tail_marker.as_bytes())
                        .unwrap();
                    let file_bytes = raw[header_end..header_end + tail_pos].to_vec();
                    let path = params.get("path").cloned().unwrap_or_default();
                    state
                        .lock()
                        .unwrap()
                        .uploaded_files
                        .insert(path, file_bytes);
                    StatusCode::OK
                },
            ),
        )
        .with_state(state.clone());

    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    let server = tokio::spawn(async move {
        axum::serve(listener, app).await.unwrap();
    });

    let mut cfg = E2bConfig::new(Secret::new("e2b-secret"));
    cfg.api_endpoint = format!("http://{addr}");
    cfg.envd_endpoint = Some(format!("http://{addr}"));
    let mgr = E2bSandboxManager::new(cfg.clone()).unwrap().sandboxes();

    // O6: structured ForkCapabilities
    let caps = mgr.capabilities();
    assert_eq!(
        caps.sandbox.fork,
        Some(ForkCapabilities {
            preserves_memory: true,
            supports_immutable_point: false,
        })
    );
    assert!(caps.sandbox.set_timeout);
    assert!(caps.sandbox.port_exposure);

    let sbx = mgr.get(SandboxRef::new("e2b", "sbx_123"));

    // O5: SandboxInfo timeout metadata
    let info = sbx.inspect().await.unwrap();
    assert_eq!(info.expires_at.as_deref(), Some("2026-12-17T16:30:00Z"));
    assert_eq!(info.idle_timeout_seconds, Some(600));

    // O1: set_timeout
    sbx.set_timeout(Duration::from_secs(900)).await.unwrap();
    {
        let calls = &state.lock().unwrap().timeout_calls;
        assert_eq!(calls.len(), 1);
        assert_eq!(calls[0].0, "sbx_123");
        assert_eq!(calls[0].1, json!({ "timeout": 900 }));
    }
    assert_eq!(
        sbx.set_timeout(Duration::ZERO).await.unwrap_err().kind,
        ErrorKind::InvalidArgument
    );

    // O2: expose_port & sandbox_domain injection validation
    let endpoint = sbx.expose_port(8780).await.unwrap();
    assert_eq!(endpoint.url, "https://8780-sbx_123.sandbox.example.test");
    assert_eq!(
        endpoint
            .headers
            .get("e2b-traffic-access-token")
            .map(String::as_str),
        Some("traffic-tok-123")
    );
    for bad_domain in [
        "foo@bar.test",
        "bar.test?q=1",
        "bar.test#frag",
        "bar.test\\x",
        "bar.test\n",
        " bar.test",
        "e2b.app:8443",
        ".e2b.app",
        "e2b.app.",
        "e2b..app",
        ".",
        "-bad.app",
    ] {
        let mut bad_cfg = cfg.clone();
        bad_cfg.sandbox_domain = bad_domain.into();
        assert_eq!(
            E2bSandboxManager::new(bad_cfg).err().unwrap().kind,
            ErrorKind::InvalidArgument
        );
    }
    assert_eq!(
        mgr.get(SandboxRef::new("e2b", "sbx_bad_domain"))
            .expose_port(8780)
            .await
            .unwrap_err()
            .kind,
        ErrorKind::Backend
    );
    // sandbox_id authority injection (dots / slashes / colons) MUST be rejected by expose_port() & envd()!
    let mut no_override_cfg = cfg.clone();
    no_override_cfg.envd_endpoint = None;
    let raw_mgr = E2bSandboxManager::new(no_override_cfg).unwrap();
    assert_eq!(
        raw_mgr
            .envd(&SandboxRef::new("e2b", "sbx_bad_domain"))
            .await
            .err()
            .unwrap()
            .kind,
        ErrorKind::Backend
    );
    for bad_id in ["evil.com/injected", "evil.com", "bad:8443"] {
        assert_eq!(
            raw_mgr
                .sandboxes()
                .get(SandboxRef::new("e2b", bad_id))
                .expose_port(8780)
                .await
                .unwrap_err()
                .kind,
            ErrorKind::Backend
        );
        assert_eq!(
            raw_mgr
                .envd(&SandboxRef::new("e2b", bad_id))
                .await
                .err()
                .unwrap()
                .kind,
            ErrorKind::Backend
        );
    }
    // Positive E2bSandboxManager::envd() with envd_endpoint=None succeeds, including
    // "domain": null and "domain": "" falling back to config.sandbox_domain!
    assert!(
        raw_mgr
            .envd(&SandboxRef::new("e2b", "sbx_123"))
            .await
            .is_ok()
    );
    let mut fallback_cfg = cfg.clone();
    fallback_cfg.envd_endpoint = None;
    fallback_cfg.sandbox_domain = "fallback.e2b.test".into();
    let fallback_mgr = E2bSandboxManager::new(fallback_cfg).unwrap();
    for fallback_id in ["sbx_no_domain", "sbx_empty_domain"] {
        let ep_fb = fallback_mgr
            .sandboxes()
            .get(SandboxRef::new("e2b", fallback_id))
            .expose_port(8780)
            .await
            .unwrap();
        assert_eq!(
            ep_fb.url,
            format!("https://8780-{fallback_id}.fallback.e2b.test")
        );
        assert!(
            fallback_mgr
                .envd(&SandboxRef::new("e2b", fallback_id))
                .await
                .is_ok()
        );
    }
    // P2-7: Split RFC 1035 domain validation into separate >63 label and >253 FQDN checks!
    let overlong_label_domain = format!("{}.com", "a".repeat(64));
    assert!(overlong_label_domain.len() <= 253);
    let mut overlong_label_cfg = cfg.clone();
    overlong_label_cfg.sandbox_domain = overlong_label_domain;
    assert_eq!(
        E2bSandboxManager::new(overlong_label_cfg)
            .err()
            .unwrap()
            .kind,
        ErrorKind::InvalidArgument
    );
    let overlong_fqdn_domain = format!(
        "{}.{}.{}.{}.{}.com",
        "a".repeat(60),
        "b".repeat(60),
        "c".repeat(60),
        "d".repeat(60),
        "e".repeat(10)
    );
    assert!(overlong_fqdn_domain.len() > 253);
    assert!(overlong_fqdn_domain.split('.').all(|l| l.len() <= 63));
    let mut overlong_fqdn_cfg = cfg.clone();
    overlong_fqdn_cfg.sandbox_domain = overlong_fqdn_domain;
    assert_eq!(
        E2bSandboxManager::new(overlong_fqdn_cfg)
            .err()
            .unwrap()
            .kind,
        ErrorKind::InvalidArgument
    );
    // 60-char sandbox_id is individually <= 63, but "8780-" + 60 = 65 > 63 -> rejected!
    let long_id_60 = "a".repeat(60);
    assert_eq!(
        raw_mgr
            .sandboxes()
            .get(SandboxRef::new("e2b", long_id_60.as_str()))
            .expose_port(8780)
            .await
            .unwrap_err()
            .kind,
        ErrorKind::Backend
    );
    // Valid 248-byte domain passes config, but "8780-sbx_123." + 248 = 261 > 253 -> rejected!
    let border_domain = format!(
        "{}.{}.{}.{}.com",
        "a".repeat(60),
        "b".repeat(60),
        "c".repeat(60),
        "d".repeat(61)
    );
    assert_eq!(border_domain.len(), 248);
    let mut border_cfg = cfg.clone();
    border_cfg.sandbox_domain = border_domain;
    border_cfg.envd_endpoint = None;
    let border_mgr = E2bSandboxManager::new(border_cfg).unwrap();
    assert_eq!(
        border_mgr
            .sandboxes()
            .get(SandboxRef::new("e2b", "sbx_no_domain"))
            .expose_port(8780)
            .await
            .unwrap_err()
            .kind,
        ErrorKind::Backend
    );
    assert!(!format!("{endpoint:?}").contains("traffic-tok-123"));
    assert_eq!(
        sbx.expose_port(0).await.unwrap_err().kind,
        ErrorKind::InvalidArgument
    );

    // O4: Envd file transfer (file=true, archive=false)
    let envd = Envd::new(EnvdConfig::new(format!("http://{addr}"))).unwrap();
    let conn = envd.connection();
    assert_eq!(
        conn.capabilities().transfer,
        Some(TransferCapabilities {
            file: true,
            archive: false,
        })
    );
    conn.upload_file("/workspace/hello.bin", vec![0, 1, 2, 255])
        .await
        .unwrap();
    let downloaded = conn.download_file("/workspace/hello.bin").await.unwrap();
    assert_eq!(downloaded, vec![0, 1, 2, 255]);
    assert_eq!(
        conn.export_archive("/workspace").await.err().unwrap().kind,
        ErrorKind::Unsupported
    );

    server.abort();
}

#[tokio::test]
async fn o3_list_backends_and_zero_io_inspect_capabilities() {
    let descriptors = opensol_adapters::list_backends();
    let names: Vec<&str> = descriptors.iter().map(|d| d.backend.as_str()).collect();
    assert_eq!(
        names,
        vec![
            "local",
            "ssh",
            "docker",
            "e2b",
            "envd",
            "agent-sandbox",
            "openshell",
            "sandboxd",
            "pueue",
            "tmux"
        ]
    );

    let e2b_full = BackendConfig::E2b(E2bConfig::new(Secret::new("k"))).inspect_capabilities();
    assert_eq!(e2b_full.backend_name, "e2b");
    assert_eq!(
        e2b_full.sandbox_manager.unwrap().sandbox.fork,
        Some(ForkCapabilities {
            preserves_memory: true,
            supports_immutable_point: false,
        })
    );
    assert!(e2b_full.connection.unwrap().transfer.unwrap().file);
    assert!(!e2b_full.connection.unwrap().transfer.unwrap().archive);

    let pueue_no_dir = BackendConfig::Pueue(PueueConfig::default()).inspect_capabilities();
    assert!(!pueue_no_dir.process_manager.unwrap().output.read);
    let pueue_with_dir = BackendConfig::Pueue(PueueConfig {
        pueue_directory: Some("/var/lib/pueue".into()),
        ..PueueConfig::default()
    })
    .inspect_capabilities();
    assert!(pueue_with_dir.process_manager.unwrap().output.read);

    let docker_full = BackendConfig::Docker(DockerConfig::default()).inspect_capabilities();
    assert!(docker_full.sandbox_manager.unwrap().sandbox.port_exposure);
    assert_eq!(
        docker_full.connection.unwrap().transfer,
        Some(TransferCapabilities {
            file: true,
            archive: true,
        })
    );

    let sandboxd_full = BackendConfig::Sandboxd(SandboxdConfig::new("http://127.0.0.1:9999"))
        .inspect_capabilities();
    assert_eq!(sandboxd_full.connection.unwrap().transfer, None);

    let agent_sandbox_full =
        BackendConfig::AgentSandbox(AgentSandboxConfig::new("default")).inspect_capabilities();
    assert!(
        !agent_sandbox_full
            .sandbox_manager
            .unwrap()
            .sandbox
            .port_exposure
    );
}

#[tokio::test]
async fn o4_local_max_output_bytes_and_file_archive_transfer() {
    let conn = Connection::new(Local);
    assert_eq!(
        conn.capabilities().transfer,
        Some(TransferCapabilities {
            file: true,
            archive: true,
        })
    );

    // max_output_bytes rejects 0
    let mut bad = ExecRequest::new(Command::shell("echo hi"));
    bad.max_output_bytes = Some(0);
    assert_eq!(
        conn.exec(bad).await.unwrap_err().kind,
        ErrorKind::InvalidArgument
    );

    // max_output_bytes bounds capture and marks truncated=true
    let mut bounded = ExecRequest::new(Command::shell(
        "printf '0123456789abcdef'; printf 'XYZ' >&2",
    ));
    bounded.max_output_bytes = Some(10);
    let res = conn.exec(bounded).await.unwrap();
    assert!(res.truncated);
    assert_eq!(res.stdout.len() + res.stderr.len(), 10);
    assert!(res.exit.success());

    // Unbounded does not mark truncated
    let ok = conn
        .exec(ExecRequest::new(Command::shell("printf 'short'")))
        .await
        .unwrap();
    assert!(!ok.truncated);
    assert_eq!(ok.stdout, b"short");

    // Local file and archive transfer round-trip
    let src = TempDir::new().unwrap();
    let dst = TempDir::new().unwrap();
    let file_path = src.path().join("nested/hello.txt");
    conn.upload_file(file_path.to_str().unwrap(), b"hello opensol".to_vec())
        .await
        .unwrap();
    let got = conn
        .download_file(file_path.to_str().unwrap())
        .await
        .unwrap();
    assert_eq!(got, b"hello opensol");

    // Local export_archive succeeds for a regular file without trailing '/' and round-trips cleanly!
    let mut single_exported = conn
        .export_archive(file_path.to_str().unwrap())
        .await
        .unwrap();
    let mut single_tar = Vec::new();
    while let Some(chunk) = single_exported.next().await {
        single_tar.extend_from_slice(&chunk.unwrap());
    }
    let single_dst = TempDir::new().unwrap();
    conn.import_archive(
        single_dst.path().to_str().unwrap(),
        Box::pin(futures::stream::iter([Ok(single_tar.clone())])),
    )
    .await
    .unwrap();
    assert_eq!(
        std::fs::read(single_dst.path().join("hello.txt")).unwrap(),
        b"hello opensol"
    );

    // Local import_archive into an existing regular file path maps AlreadyExists -> Conflict!
    assert_eq!(
        conn.import_archive(
            file_path.to_str().unwrap(),
            Box::pin(futures::stream::iter([Ok(single_tar)])),
        )
        .await
        .unwrap_err()
        .kind,
        ErrorKind::Conflict
    );

    // Local export_archive rejects regular files with trailing '/' (Not a directory).
    assert_eq!(
        conn.export_archive(&format!("{}/", file_path.display()))
            .await
            .err()
            .expect("trailing slash on regular file fails")
            .kind,
        ErrorKind::InvalidArgument
    );

    // Local upload_file / import_archive map IoErrorKind::AlreadyExists to ErrorKind::Conflict
    // (parent component is an existing regular file).
    assert_eq!(
        conn.upload_file(
            file_path.join("under_file.txt").to_str().unwrap(),
            b"nope".to_vec()
        )
        .await
        .unwrap_err()
        .kind,
        ErrorKind::Conflict
    );

    // Local export_archive rejects direct symlinks (including symlink-to-directory with trailing '/')
    // and skips in-tree symlinks cleanly when exporting a directory!
    #[cfg(unix)]
    {
        let target_dir = TempDir::new().unwrap();
        let sym_dir = src.path().join("symdir");
        std::os::unix::fs::symlink(target_dir.path(), &sym_dir).unwrap();
        assert_eq!(
            conn.export_archive(sym_dir.to_str().unwrap())
                .await
                .err()
                .expect("symlink dir export fails")
                .kind,
            ErrorKind::InvalidArgument
        );
        assert_eq!(
            conn.export_archive(&format!("{}/", sym_dir.display()))
                .await
                .err()
                .expect("symlink dir trailing slash export fails")
                .kind,
            ErrorKind::InvalidArgument
        );
        // Leave an in-tree symlink present during directory export to verify it is skipped!
        let in_tree_link = src.path().join("nested/in_tree_link");
        std::os::unix::fs::symlink(&file_path, &in_tree_link).unwrap();
    }

    let mut exported = conn
        .export_archive(src.path().to_str().unwrap())
        .await
        .unwrap();
    let mut chunks = Vec::new();
    while let Some(chunk) = exported.next().await {
        chunks.push(chunk.unwrap());
    }
    let replay: opensol_core::ByteStream =
        Box::pin(futures::stream::iter(chunks.into_iter().map(Ok)));
    conn.import_archive(dst.path().to_str().unwrap(), replay)
        .await
        .unwrap();
    assert_eq!(
        std::fs::read(dst.path().join("nested/hello.txt")).unwrap(),
        b"hello opensol"
    );
    #[cfg(unix)]
    {
        assert!(!dst.path().join("symdir").exists());
        assert!(!dst.path().join("nested/in_tree_link").exists());
    }

    // LocalConfig via Backend also exposes inspect_capabilities
    let backend = Backend::open(LocalConfig::default(), None).await.unwrap();
    assert_eq!(backend.inspect_capabilities().backend_name, "local");
}

fn build_test_tar(entries: &[(&str, u32, u8, &[u8])]) -> Vec<u8> {
    let mut out = Vec::new();
    for &(name, mode, typeflag, data) in entries {
        let mut hdr = [0u8; 512];
        let nb = name.as_bytes();
        hdr[..nb.len()].copy_from_slice(nb);
        let write_oct = |dst: &mut [u8], val: u64| {
            let w = dst.len() - 1;
            let s = format!("{val:0w$o}");
            dst[..w].copy_from_slice(s.as_bytes());
            dst[w] = 0;
        };
        write_oct(&mut hdr[100..108], u64::from(mode));
        write_oct(&mut hdr[108..116], 0);
        write_oct(&mut hdr[116..124], 0);
        write_oct(&mut hdr[124..136], data.len() as u64);
        write_oct(&mut hdr[136..148], 0);
        hdr[148..156].fill(b' ');
        hdr[156] = typeflag;
        hdr[257..263].copy_from_slice(b"ustar\0");
        hdr[263..265].copy_from_slice(b"00");
        let sum: u64 = hdr.iter().map(|&b| u64::from(b)).sum();
        write_oct(&mut hdr[148..155], sum);
        hdr[155] = b' ';
        out.extend_from_slice(&hdr);
        out.extend_from_slice(data);
        let rem = out.len() % 512;
        if rem != 0 {
            out.resize(out.len() + (512 - rem), 0);
        }
    }
    out.resize(out.len() + 1024, 0);
    out
}

#[tokio::test]
async fn docker_o2_expose_port_and_o4_archive_normalization() {
    type UploadedArchives = Arc<Mutex<Vec<(String, Option<String>, Vec<u8>)>>>;
    let uploaded: UploadedArchives = Arc::new(Mutex::new(Vec::new()));
    let uploaded_put = uploaded.clone();
    let inspect_json = |id: String| async move {
        let body = match id.as_str() {
            "c-hostnet" => json!({
                "Id": id,
                "State": { "Running": true, "Status": "running" },
                "HostConfig": { "NetworkMode": "host" },
                "NetworkSettings": { "Ports": {}, "Networks": {} }
            }),
            "c-stopped" => json!({
                "Id": id,
                "State": { "Running": false, "Status": "exited" },
                "HostConfig": { "NetworkMode": "host" },
                "NetworkSettings": { "Ports": {}, "Networks": {} }
            }),
            "c-paused" => json!({
                "Id": id,
                "State": { "Running": true, "Paused": true, "Status": "paused" },
                "HostConfig": { "NetworkMode": "host" },
                "NetworkSettings": { "Ports": {}, "Networks": {} }
            }),
            "c-restarting" => json!({
                "Id": id,
                "State": { "Running": true, "Restarting": true, "Status": "restarting" },
                "HostConfig": { "NetworkMode": "host" },
                "NetworkSettings": { "Ports": {}, "Networks": {} }
            }),
            "c-created" => json!({
                "Id": id,
                "State": { "Running": true, "Status": "created" },
                "HostConfig": { "NetworkMode": "host" },
                "NetworkSettings": { "Ports": {}, "Networks": {} }
            }),
            "c-dead" => json!({
                "Id": id,
                "State": { "Running": true, "Dead": true, "Status": "running" },
                "HostConfig": { "NetworkMode": "host" },
                "NetworkSettings": { "Ports": {}, "Networks": {} }
            }),
            "c-no-status" => json!({
                "Id": id,
                "State": { "Running": true },
                "HostConfig": { "NetworkMode": "host" },
                "NetworkSettings": { "Ports": {}, "Networks": {} }
            }),
            "c-bound" => json!({
                "Id": id,
                "State": { "Running": true, "Status": "running" },
                "HostConfig": { "NetworkMode": "bridge" },
                "NetworkSettings": {
                    "Ports": {
                        "8780/tcp": [{ "HostIp": "0.0.0.0", "HostPort": "48780" }]
                    },
                    "Networks": {}
                }
            }),
            _ => json!({
                "Id": id,
                "State": { "Running": true, "Status": "running" },
                "HostConfig": { "NetworkMode": "bridge" },
                "NetworkSettings": {
                    "Ports": {},
                    "Networks": {
                        "zeta": { "IPAddress": "10.0.0.9" },
                        "alpha": { "IPAddress": "", "GlobalIPv6Address": "fd00::42" }
                    }
                }
            }),
        };
        Json(body)
    };
    let archive_get = |Query(params): Query<BTreeMap<String, String>>| async move {
        let path = params.get("path").cloned().unwrap_or_default();
        let tar = if path == "/workspace" {
            build_test_tar(&[
                ("workspace/", 0o755, b'5', b""),
                ("workspace/hello.txt", 0o644, b'0', b"docker-hello"),
                ("workspace/tunnels/", 0o700, b'5', b""),
                ("workspace/tunnels/tok", 0o600, b'0', b"secret"),
            ])
        } else if path == "/workspace/link" {
            build_test_tar(&[("link", 0o777, b'2', b"")])
        } else {
            build_test_tar(&[("single.txt", 0o644, b'0', b"solo-bytes")])
        };
        (StatusCode::OK, tar)
    };
    let put_attempts = Arc::new(std::sync::atomic::AtomicUsize::new(0));
    let handle_archive_put =
        |uploaded_put: UploadedArchives, put_attempts: Arc<std::sync::atomic::AtomicUsize>| {
            move |id: String, params: BTreeMap<String, String>, body: axum::body::Bytes| {
                let uploaded_put = uploaded_put.clone();
                let put_attempts = put_attempts.clone();
                async move {
                    put_attempts.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
                    if id == "c-missing" {
                        return (
                            StatusCode::NOT_FOUND,
                            Json(json!({ "message": format!("No such container: {id}") })),
                        );
                    }
                    let path = params.get("path").cloned().unwrap_or_default();
                    let no_overwrite = params.get("noOverwriteDirNonDir").cloned();
                    // Emulate a --read-only rootfs container with writable /workspace mount:
                    if path == "/" {
                        return (
                            StatusCode::FORBIDDEN,
                            Json(json!({ "message": "container root filesystem is read-only" })),
                        );
                    }
                    if path.starts_with("/workspace/missing")
                        || path.starts_with("/workspace/no such container")
                    {
                        return (
                            StatusCode::NOT_FOUND,
                            Json(
                                json!({ "message": format!("Could not find the file {path} in container") }),
                            ),
                        );
                    }
                    if path == "/workspace"
                        && no_overwrite.as_deref() == Some("true")
                        && body.starts_with(b"existing_dir\0")
                    {
                        return (
                            StatusCode::BAD_REQUEST,
                            Json(
                                json!({ "message": "cannot overwrite directory with non-directory" }),
                            ),
                        );
                    }
                    uploaded_put
                        .lock()
                        .unwrap()
                        .push((path, no_overwrite, body.to_vec()));
                    (StatusCode::OK, Json(json!({})))
                }
            }
        };
    let put_unver = handle_archive_put(uploaded_put.clone(), put_attempts.clone());
    let put_ver = handle_archive_put(uploaded_put, put_attempts.clone());
    let app = Router::new()
        .route(
            "/containers/{id}/json",
            get(move |AxumPath(id): AxumPath<String>| inspect_json(id)),
        )
        .route(
            "/{ver}/containers/{id}/json",
            get(move |AxumPath((_ver, id)): AxumPath<(String, String)>| inspect_json(id)),
        )
        .route(
            "/containers/{id}/archive",
            get(archive_get).put(
                move |AxumPath(id): AxumPath<String>,
                      Query(params): Query<BTreeMap<String, String>>,
                      body: axum::body::Bytes| { put_unver(id, params, body) },
            ),
        )
        .route(
            "/{ver}/containers/{id}/archive",
            get(archive_get).put(
                move |AxumPath((_ver, id)): AxumPath<(String, String)>,
                      Query(params): Query<BTreeMap<String, String>>,
                      body: axum::body::Bytes| { put_ver(id, params, body) },
            ),
        );

    // Bind on 127.0.0.2 (non-default loopback) so parse_daemon_host is discriminatively verified.
    let listener = TcpListener::bind("127.0.0.2:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    let server = tokio::spawn(async move {
        axum::serve(listener, app).await.unwrap();
    });

    let cfg = DockerConfig {
        endpoint: Some(format!("http://{addr}")),
    };
    let backend = Backend::open(cfg, None).await.unwrap();
    let mgr = SandboxManager::open(&backend).await.unwrap();

    // host network mode resolves to parsed daemon host (127.0.0.2, NOT default 127.0.0.1) + target port
    let ep_host = mgr
        .get(SandboxRef::new("docker", "c-hostnet"))
        .expose_port(8780)
        .await
        .unwrap();
    assert_eq!(ep_host.url, "http://127.0.0.2:8780");

    // stopped, paused, restarting, created, dead, & missing-status containers MUST fail expose_port
    for cid in [
        "c-stopped",
        "c-paused",
        "c-restarting",
        "c-created",
        "c-dead",
        "c-no-status",
    ] {
        let err = mgr
            .get(SandboxRef::new("docker", cid))
            .expose_port(8780)
            .await
            .unwrap_err();
        assert_eq!(err.kind, ErrorKind::Conflict);
    }

    // wildcard host port mapping resolves to parsed daemon host + mapped host port
    let ep_bound = mgr
        .get(SandboxRef::new("docker", "c-bound"))
        .expose_port(8780)
        .await
        .unwrap();
    assert_eq!(ep_bound.url, "http://127.0.0.2:48780");

    // multi-network fallback sorts deterministically by network name and wraps IPv6
    let ep_net = mgr
        .get(SandboxRef::new("docker", "c-net"))
        .expose_port(8780)
        .await
        .unwrap();
    assert_eq!(ep_net.url, "http://[fd00::42]:8780");

    // O4 Docker exec max_output_bytes truncation on a mocked HTTP 101 hijacked multiplexed stream
    let exec_listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let exec_addr = exec_listener.local_addr().unwrap();
    let exec_server = tokio::spawn(async move {
        use tokio::io::{AsyncReadExt, AsyncWriteExt};
        loop {
            let Ok((mut sock, _)) = exec_listener.accept().await else {
                break;
            };
            tokio::spawn(async move {
                loop {
                    let mut buf = Vec::new();
                    let mut tmp = [0u8; 4096];
                    let header_end = loop {
                        let Ok(n) = sock.read(&mut tmp).await else {
                            return;
                        };
                        if n == 0 {
                            return;
                        }
                        buf.extend_from_slice(&tmp[..n]);
                        if let Some(pos) = buf.windows(4).position(|w| w == b"\r\n\r\n") {
                            break pos + 4;
                        }
                    };
                    let head = String::from_utf8_lossy(&buf[..header_end]).to_string();
                    let content_len: usize = head
                        .lines()
                        .find_map(|l| {
                            let (k, v) = l.split_once(':')?;
                            k.eq_ignore_ascii_case("content-length")
                                .then(|| v.trim().parse().ok())
                                .flatten()
                        })
                        .unwrap_or(0);
                    while buf.len() < header_end + content_len {
                        let Ok(n) = sock.read(&mut tmp).await else {
                            return;
                        };
                        if n == 0 {
                            return;
                        }
                        buf.extend_from_slice(&tmp[..n]);
                    }
                    let req_line = head.lines().next().unwrap_or("");
                    if req_line.contains("/exec ") && req_line.starts_with("POST ") {
                        let body = r#"{"Id":"exec-1"}"#;
                        let resp = format!(
                            "HTTP/1.1 201 Created\r\nContent-Type: application/json\r\nContent-Length: {}\r\n\r\n{}",
                            body.len(),
                            body
                        );
                        let _ = sock.write_all(resp.as_bytes()).await;
                    } else if req_line.contains("/exec/exec-1/start") {
                        // Emit 4 bytes of stderr BEFORE 12 bytes of stdout to discriminate
                        // streaming adapter BoundedOutput from core's stdout-first post-hoc limit!
                        let mut resp = b"HTTP/1.1 101 UPGRADED\r\nContent-Type: application/vnd.docker.multiplexed-stream\r\nConnection: Upgrade\r\nUpgrade: tcp\r\n\r\n".to_vec();
                        resp.extend_from_slice(&[2, 0, 0, 0, 0, 0, 0, 4]);
                        resp.extend_from_slice(b"ERR!");
                        resp.extend_from_slice(&[1, 0, 0, 0, 0, 0, 0, 12]);
                        resp.extend_from_slice(b"0123456789ab");
                        let _ = sock.write_all(&resp).await;
                        let _ = sock.shutdown().await;
                        return;
                    } else if req_line.contains("/exec/exec-1/json") {
                        let body = r#"{"ID":"exec-1","Running":false,"ExitCode":0}"#;
                        let resp = format!(
                            "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\n\r\n{}",
                            body.len(),
                            body
                        );
                        let _ = sock.write_all(resp.as_bytes()).await;
                    } else {
                        let _ = sock
                            .write_all(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n")
                            .await;
                    }
                }
            });
        }
    });
    let exec_backend = Backend::open(
        DockerConfig {
            endpoint: Some(format!("http://{exec_addr}")),
        },
        None,
    )
    .await
    .unwrap();
    let exec_conn = Connection::open(&exec_backend, Some(SandboxRef::new("docker", "c-bound")))
        .await
        .unwrap();
    let mut trunc_exec = ExecRequest::new(Command::shell("echo many"));
    trunc_exec.max_output_bytes = Some(6);
    let exec_res = exec_conn.exec(trunc_exec).await.unwrap();
    assert!(exec_res.truncated);
    assert_eq!(exec_res.stderr, b"ERR!");
    assert_eq!(exec_res.stdout, b"01");
    assert_eq!(exec_res.stdout.len() + exec_res.stderr.len(), 6);
    assert!(exec_res.exit.success());
    exec_server.abort();

    let conn = Connection::open(&backend, Some(SandboxRef::new("docker", "c-bound")))
        .await
        .unwrap();

    // O4 Docker archive export normalizes directory prefix (no workspace/ doubling)
    let mut exported = conn.export_archive("/workspace").await.unwrap();
    let mut raw_tar = Vec::new();
    while let Some(chunk) = exported.next().await {
        raw_tar.extend_from_slice(&chunk.unwrap());
    }
    // Verify via real Local import_archive into a temp dir that paths are unprefixed!
    let dst = TempDir::new().unwrap();
    let local_conn = Connection::new(Local);
    local_conn
        .import_archive(
            dst.path().to_str().unwrap(),
            Box::pin(futures::stream::iter([Ok(raw_tar.clone())])),
        )
        .await
        .unwrap();
    assert_eq!(
        std::fs::read(dst.path().join("hello.txt")).unwrap(),
        b"docker-hello"
    );
    assert!(dst.path().join("tunnels/tok").exists());
    assert!(!dst.path().join("workspace").exists());

    // Regular file download & symlink rejection
    assert_eq!(
        conn.download_file("/workspace/single.txt").await.unwrap(),
        b"solo-bytes"
    );
    assert_eq!(
        conn.download_file("/workspace/link")
            .await
            .unwrap_err()
            .kind,
        ErrorKind::InvalidArgument
    );

    // Upload rejects trailing slash and . / ..
    for bad_path in ["/workspace/", "/workspace/.", "/workspace/.."] {
        assert_eq!(
            conn.upload_file(bad_path, b"x".to_vec())
                .await
                .unwrap_err()
                .kind,
            ErrorKind::InvalidArgument
        );
    }
    // Direct upload into writable /workspace mount on --read-only rootfs targets "/workspace"
    // with noOverwriteDirNonDir=true (never touches read-only "/").
    conn.upload_file("/workspace/direct.txt", b"direct".to_vec())
        .await
        .unwrap();
    // Nested missing parent auto-creation walks up to deepest existing writable mount "/workspace"
    // rather than "/" (so --read-only rootfs containers succeed!).
    conn.upload_file("/workspace/missing/sub/ok.txt", b"payload".to_vec())
        .await
        .unwrap();
    // Missing parent whose path literally contains "no such container" still walks up to /workspace!
    conn.upload_file("/workspace/no such container/ok.txt", b"ok".to_vec())
        .await
        .unwrap();
    // P2-7: Real missing-container 404 ("No such container: <id>") on nested upload short-circuits
    // in exactly 1 PUT request instead of walking up parent directories!
    let missing_conn = Connection::open(&backend, Some(SandboxRef::new("docker", "c-missing")))
        .await
        .unwrap();
    put_attempts.store(0, std::sync::atomic::Ordering::SeqCst);
    assert_eq!(
        missing_conn
            .upload_file("/workspace/a/b/c.txt", b"x".to_vec())
            .await
            .unwrap_err()
            .kind,
        ErrorKind::NotFound
    );
    assert_eq!(put_attempts.load(std::sync::atomic::Ordering::SeqCst), 1);
    // Overwriting an existing directory fails closed because noOverwriteDirNonDir="true" is sent!
    assert_eq!(
        conn.upload_file("/workspace/existing_dir", b"nope".to_vec())
            .await
            .unwrap_err()
            .kind,
        ErrorKind::InvalidArgument
    );
    // Also exercise DockerConnection::import_archive directly.
    conn.import_archive(
        "/workspace",
        Box::pin(futures::stream::iter([Ok(raw_tar.clone())])),
    )
    .await
    .unwrap();
    let uploads = uploaded.lock().unwrap().clone();
    assert_eq!(uploads.len(), 4);
    assert_eq!(uploads[0].0, "/workspace");
    assert_eq!(uploads[0].1.as_deref(), Some("true"));
    assert_eq!(uploads[1].0, "/workspace");
    assert_eq!(uploads[1].1.as_deref(), Some("true"));
    assert_eq!(uploads[2].0, "/workspace");
    assert_eq!(uploads[2].1.as_deref(), Some("true"));
    let check_dir = TempDir::new().unwrap();
    local_conn
        .import_archive(
            check_dir.path().to_str().unwrap(),
            Box::pin(futures::stream::iter([Ok(uploads[1].2.clone())])),
        )
        .await
        .unwrap();
    assert_eq!(
        std::fs::read(check_dir.path().join("missing/sub/ok.txt")).unwrap(),
        b"payload"
    );
    assert_eq!(uploads[3].0, "/workspace");
    assert_eq!(uploads[3].2, raw_tar);

    server.abort();
}

#[cfg(unix)]
#[tokio::test]
async fn ssh_o4_transfer_stderr_drain_broken_pipe_and_quoting() {
    use std::os::unix::fs::PermissionsExt;

    let tmp = TempDir::new().unwrap();
    let fake_ssh = tmp.path().join("fake-ssh.sh");
    // Fake ssh executable: extracts the final remote script argument and runs it with /bin/sh -c,
    // supporting special destination triggers for >128KiB stderr, exit 255, and early exit.
    let script = r#"#!/bin/sh
dest=""
cmd=""
prev=""
for arg in "$@"; do
  if [ "$prev" = "--" ]; then
    dest="$arg"
    prev="done"
  elif [ "$prev" = "done" ]; then
    cmd="$arg"
  elif [ "$arg" = "--" ]; then
    prev="--"
  fi
done
case "$dest" in
  exit255)
    exit 255
    ;;
  noisy-stderr)
    # Emit >128 KiB to stderr before executing the remote command to prove concurrent draining.
    awk 'BEGIN { for (i=0; i<3000; i++) print "01234567890123456789012345678901234567890123456789" }' >&2
    exec /bin/sh -c "$cmd"
    ;;
  early-deny)
    printf '%s\n' 'mkdir: Permission denied' >&2
    exit 1
    ;;
  file-exists)
    printf '%s\n' 'mkdir: File exists' >&2
    exit 1
    ;;
  dir-nonexistent)
    printf '%s\n' 'cat: Directory nonexistent' >&2
    exit 1
    ;;
  early-ok)
    # Emulates GNU tar stopping after EOF blocks and exiting 0 while trailing zero padding remains.
    head -c 512 >/dev/null
    exit 0
    ;;
  cwd:*)
    target_dir="${dest#cwd:}"
    cd "$target_dir" || exit 1
    exec /bin/sh -c "$cmd"
    ;;
  *)
    exec /bin/sh -c "$cmd"
    ;;
esac
"#;
    std::fs::write(&fake_ssh, script).unwrap();
    std::fs::set_permissions(&fake_ssh, std::fs::Permissions::from_mode(0o755)).unwrap();

    let make_ssh = |dest: &str| {
        let mut cfg = opensol_adapters::ssh::SshConfig::new(dest);
        cfg.program = fake_ssh.clone();
        Connection::new(opensol_adapters::ssh::Ssh::new(cfg).unwrap())
    };

    // 1. Bare literal "-" filename (cd'd into work so arg is literally "-") & nested parent creation
    let work = tmp.path().join("work");
    std::fs::create_dir_all(&work).unwrap();
    let cwd_conn = make_ssh(&format!("cwd:{}", work.display()));
    cwd_conn
        .upload_file("-", b"dash-bytes".to_vec())
        .await
        .unwrap();
    assert_eq!(cwd_conn.download_file("-").await.unwrap(), b"dash-bytes");
    assert_eq!(std::fs::read(work.join("-")).unwrap(), b"dash-bytes");

    let conn = make_ssh("normal");
    let nested_path = work.join("auto_parent/sub/file.txt");
    conn.upload_file(nested_path.to_str().unwrap(), b"nested-ok".to_vec())
        .await
        .unwrap();
    assert_eq!(
        conn.download_file(nested_path.to_str().unwrap())
            .await
            .unwrap(),
        b"nested-ok"
    );

    let quoted_path = work.join("hello 'world' $1.txt");
    conn.upload_file(quoted_path.to_str().unwrap(), b"quoted-data".to_vec())
        .await
        .unwrap();
    assert_eq!(
        conn.download_file(quoted_path.to_str().unwrap())
            .await
            .unwrap(),
        b"quoted-data"
    );

    // 1b. SSH exec respects max_output_bytes truncation
    let mut trunc_req = ExecRequest::new(Command::shell("printf '0123456789abcdef'"));
    trunc_req.max_output_bytes = Some(6);
    let trunc_res = conn.exec(trunc_req).await.unwrap();
    assert!(trunc_res.truncated);
    assert_eq!(trunc_res.stdout, b"012345");

    // 1c. SSH export_archive rejects symlinks (including trailing '/' on symlink-to-dir)
    //     and rejects trailing '/' on regular files (Not a directory)!
    let sym_path = tmp.path().join("link-to-file");
    std::os::unix::fs::symlink(&quoted_path, &sym_path).unwrap();
    let sym_dir_path = tmp.path().join("link-to-dir");
    std::os::unix::fs::symlink(&work, &sym_dir_path).unwrap();
    for bad_export in [
        sym_path.to_str().unwrap().to_string(),
        format!("{}/", sym_dir_path.display()),
        format!("{}/", quoted_path.display()),
    ] {
        let mut sym_stream = conn.export_archive(&bad_export).await.unwrap();
        let mut sym_err = None;
        while let Some(item) = sym_stream.next().await {
            if let Err(err) = item {
                sym_err = Some(err);
                break;
            }
        }
        assert_eq!(
            sym_err.expect("invalid export fails").kind,
            ErrorKind::InvalidArgument
        );
    }

    // 1c2. SSH upload_file & export_archive preserve trailing newline in directory name!
    let nl_file = work.join("nl_dir\n/item.txt");
    conn.upload_file(nl_file.to_str().unwrap(), b"nl-ok".to_vec())
        .await
        .unwrap();
    assert_eq!(
        conn.download_file(nl_file.to_str().unwrap()).await.unwrap(),
        b"nl-ok"
    );
    let mut nl_stream = conn
        .export_archive(nl_file.to_str().unwrap())
        .await
        .unwrap();
    let mut nl_tar = Vec::new();
    while let Some(item) = nl_stream.next().await {
        nl_tar.extend_from_slice(&item.unwrap());
    }
    let nl_dst = tmp.path().join("nl_out");
    Connection::new(Local)
        .import_archive(
            nl_dst.to_str().unwrap(),
            Box::pin(futures::stream::iter([Ok(nl_tar)])),
        )
        .await
        .unwrap();
    assert_eq!(std::fs::read(nl_dst.join("item.txt")).unwrap(), b"nl-ok");

    // 1d. SSH download_file / export_archive error classification: [ -d ], No such file, Directory nonexistent, File exists
    assert_eq!(
        conn.download_file(work.to_str().unwrap())
            .await
            .unwrap_err()
            .kind,
        ErrorKind::InvalidArgument
    );
    assert_eq!(
        conn.download_file(work.join("definitely-missing.txt").to_str().unwrap())
            .await
            .unwrap_err()
            .kind,
        ErrorKind::NotFound
    );
    assert_eq!(
        make_ssh("dir-nonexistent")
            .download_file("/x")
            .await
            .unwrap_err()
            .kind,
        ErrorKind::NotFound
    );
    assert_eq!(
        make_ssh("file-exists")
            .upload_file("/x", b"hi".to_vec())
            .await
            .unwrap_err()
            .kind,
        ErrorKind::Conflict
    );

    // 2. Noisy >128KiB stderr during export_archive & import_archive never deadlocks
    let noisy = make_ssh("noisy-stderr");
    let mut exported = tokio::time::timeout(
        Duration::from_secs(10),
        noisy.export_archive(work.to_str().unwrap()),
    )
    .await
    .unwrap()
    .unwrap();
    let mut tar_bytes = Vec::new();
    while let Some(chunk) = tokio::time::timeout(Duration::from_secs(10), exported.next())
        .await
        .unwrap()
    {
        tar_bytes.extend_from_slice(&chunk.unwrap());
    }
    let dst = tmp.path().join("imported");
    tokio::time::timeout(
        Duration::from_secs(10),
        noisy.import_archive(
            dst.to_str().unwrap(),
            Box::pin(futures::stream::iter([Ok(tar_bytes.clone())])),
        ),
    )
    .await
    .unwrap()
    .unwrap();
    assert_eq!(std::fs::read(dst.join("-")).unwrap(), b"dash-bytes");
    assert_eq!(
        std::fs::read(dst.join("hello 'world' $1.txt")).unwrap(),
        b"quoted-data"
    );

    // 3. Regular file export_archive works via SSH too
    let mut file_exp = conn
        .export_archive(quoted_path.to_str().unwrap())
        .await
        .unwrap();
    let mut file_tar = Vec::new();
    while let Some(chunk) = file_exp.next().await {
        file_tar.extend_from_slice(&chunk.unwrap());
    }
    let file_dst = tmp.path().join("file-imported");
    Connection::new(Local)
        .import_archive(
            file_dst.to_str().unwrap(),
            Box::pin(futures::stream::iter([Ok(file_tar)])),
        )
        .await
        .unwrap();
    assert_eq!(
        std::fs::read(file_dst.join("hello 'world' $1.txt")).unwrap(),
        b"quoted-data"
    );

    // 4. Early remote exit during large import_archive (BrokenPipe):
    //    - non-zero exit classifies Permission, not Transport
    //    - exit 0 (GNU tar padded trailing zero blocks) succeeds cleanly!
    let deny = make_ssh("early-deny");
    let big_chunks: Vec<opensol_core::Result<Vec<u8>>> =
        (0..32).map(|_| Ok(vec![0u8; 32 * 1024])).collect();
    let err = deny
        .import_archive(
            dst.to_str().unwrap(),
            Box::pin(futures::stream::iter(big_chunks)),
        )
        .await
        .unwrap_err();
    assert_eq!(err.kind, ErrorKind::Permission);

    let early_ok = make_ssh("early-ok");
    let padded_chunks: Vec<opensol_core::Result<Vec<u8>>> =
        (0..32).map(|_| Ok(vec![0u8; 32 * 1024])).collect();
    early_ok
        .import_archive(
            dst.to_str().unwrap(),
            Box::pin(futures::stream::iter(padded_chunks)),
        )
        .await
        .expect("BrokenPipe + exit 0 succeeds cleanly");

    // Also verify real GNU tar padded archive (EOF + 512KiB trailing zero padding) via normal SSH.
    let mut padded_tar = tar_bytes.clone();
    padded_tar.resize(padded_tar.len() + 512 * 1024, 0);
    let padded_dst = tmp.path().join("padded-imported");
    let padded_stream: Vec<opensol_core::Result<Vec<u8>>> = padded_tar
        .chunks(16 * 1024)
        .map(|c| Ok(c.to_vec()))
        .collect();
    conn.import_archive(
        padded_dst.to_str().unwrap(),
        Box::pin(futures::stream::iter(padded_stream)),
    )
    .await
    .expect("padded GNU tar imports cleanly via SSH");
    assert_eq!(std::fs::read(padded_dst.join("-")).unwrap(), b"dash-bytes");

    // 5. Exit 255 maps to Transport on download_file, export_archive, and import_archive
    let ssh_err = make_ssh("exit255")
        .download_file(work.join("-").to_str().unwrap())
        .await
        .unwrap_err();
    assert_eq!(ssh_err.kind, ErrorKind::Transport);

    assert_eq!(
        make_ssh("exit255")
            .import_archive(
                dst.to_str().unwrap(),
                Box::pin(futures::stream::iter([Ok(tar_bytes)])),
            )
            .await
            .unwrap_err()
            .kind,
        ErrorKind::Transport
    );

    let mut exp255 = make_ssh("exit255")
        .export_archive(work.to_str().unwrap())
        .await
        .unwrap();
    let mut exp255_err = None;
    while let Some(item) = exp255.next().await {
        if let Err(err) = item {
            exp255_err = Some(err);
            break;
        }
    }
    assert_eq!(
        exp255_err.expect("exit 255 stream error").kind,
        ErrorKind::Transport
    );
}

#[tokio::test]
async fn opened_tmux_over_stdinless_sandboxd_reports_live_capabilities() {
    let sandboxd = Backend::open(SandboxdConfig::new("http://127.0.0.1:9999"), None)
        .await
        .unwrap();
    let conn = Connection::open(&sandboxd, None).await.unwrap();
    let tmux_backend = Backend::open(
        opensol_adapters::tmux::TmuxConfig::new("/tmp/opensol-test-tmux.sock"),
        Some(conn),
    )
    .await
    .unwrap();
    let pm = ProcessManager::open(&tmux_backend, None, None)
        .await
        .unwrap();
    assert_eq!(
        tmux_backend.inspect_capabilities().process_manager,
        Some(pm.capabilities())
    );
}
