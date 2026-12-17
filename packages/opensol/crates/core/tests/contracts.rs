//! Portable behavior and redaction, without native providers.

use std::collections::BTreeMap;

use futures::{executor::block_on, stream};
use opensol_core::{
    BoundedOutput, Command, Connection, ConnectionCapabilities, Error, ErrorKind, ExecRequest,
    ExecResult, ExitStatus, OutputChannel, ProcessEvent, ProcessOutcome, TransferCapabilities,
    raw::ConnectionAccess, wait_events,
};

#[test]
fn command_validation_rejects_invalid_argv_and_environment() {
    let invalid = [
        Command {
            argv: vec![],
            cwd: None,
            env: BTreeMap::new(),
        },
        Command::new("", ["arg"]),
        Command::new("printf", ["a\0b"]),
        Command {
            argv: vec!["env".into()],
            cwd: Some(String::new()),
            env: BTreeMap::new(),
        },
        Command {
            argv: vec!["env".into()],
            cwd: None,
            env: BTreeMap::from([("BAD=KEY".into(), "value".into())]),
        },
    ];
    for command in invalid {
        assert_eq!(
            command.validate("test", "exec").unwrap_err().kind,
            ErrorKind::InvalidArgument
        );
    }
    Command::new("printf", ["", "quotes' $()\n", "你好"])
        .validate("test", "exec")
        .unwrap();
}

#[test]
fn command_debug_never_prints_arguments_or_environment_values() {
    let mut command = Command::shell("secret-command-content");
    command
        .env
        .insert("TOKEN".into(), "secret-environment-value".into());
    let debug = format!("{command:?}");
    assert!(!debug.contains("secret-command-content"));
    assert!(!debug.contains("secret-environment-value"));
}

#[test]
fn wait_requires_native_completion_and_preserves_nonzero_exit() {
    let events = stream::iter(vec![
        Ok(ProcessEvent::Output {
            channel: OutputChannel::Stdout,
            data: vec![0xff],
        }),
        Ok(ProcessEvent::Completed(ProcessOutcome {
            exit: Some(ExitStatus::code(7)),
            native_result: None,
        })),
    ]);
    assert_eq!(
        block_on(wait_events(Box::pin(events), "test"))
            .unwrap()
            .exit
            .unwrap()
            .code,
        Some(7)
    );
    assert_eq!(
        block_on(wait_events(Box::pin(stream::empty()), "test"))
            .unwrap_err()
            .kind,
        ErrorKind::Transport
    );
}

#[test]
fn wait_preserves_native_completion_without_exit_and_does_not_hide_stream_errors() {
    let outcome = ProcessOutcome {
        exit: None,
        native_result: Some("Killed".into()),
    };
    assert_eq!(
        block_on(wait_events(
            Box::pin(stream::iter([Ok(ProcessEvent::Completed(outcome.clone()))])),
            "test"
        ))
        .unwrap(),
        outcome
    );
    let error = Error::new(
        ErrorKind::Permission,
        "test",
        "output",
        "native output unavailable",
    );
    assert_eq!(
        block_on(wait_events(
            Box::pin(stream::iter([Err(error.clone())])),
            "test"
        ))
        .unwrap_err(),
        error
    );
    let output_only = stream::iter([Ok(ProcessEvent::Output {
        channel: OutputChannel::Stdout,
        data: b"partial".to_vec(),
    })]);
    assert_eq!(
        block_on(wait_events(Box::pin(output_only), "test"))
            .unwrap_err()
            .kind,
        ErrorKind::Transport
    );
}

#[test]
fn bounded_output_and_transfer_path_boundaries() {
    let mut exact = BoundedOutput::new(Some(5));
    exact.push_stdout(b"abc");
    exact.push_stderr(b"de");
    let res_exact = exact.into_result(ExitStatus::code(0));
    assert!(!res_exact.truncated);
    assert_eq!(res_exact.stdout, b"abc");
    assert_eq!(res_exact.stderr, b"de");

    let mut over = BoundedOutput::new(Some(5));
    over.push_stdout(b"abcd");
    over.push_stderr(b"efg");
    over.push_stdout(b"z");
    let res_over = over.into_result(ExitStatus::code(0));
    assert!(res_over.truncated);
    assert_eq!(res_over.stdout, b"abcd");
    assert_eq!(res_over.stderr, b"e");

    let mut unbounded = BoundedOutput::new(None);
    unbounded.push_stdout(b"hello world");
    let res_unb = unbounded.into_result(ExitStatus::code(0));
    assert!(!res_unb.truncated);
    assert_eq!(res_unb.stdout, b"hello world");

    struct DummyTransfer;

    #[async_trait::async_trait]
    impl ConnectionAccess for DummyTransfer {
        fn backend(&self) -> &'static str {
            "test"
        }
        fn capabilities(&self) -> ConnectionCapabilities {
            ConnectionCapabilities {
                stdin: None,
                timeout: true,
                separate_stderr: true,
                cancellation: opensol_core::ExecCancellation::NoTargetTerminationGuarantee,
                transfer: Some(TransferCapabilities {
                    file: true,
                    archive: true,
                }),
            }
        }
        async fn exec(&self, _request: ExecRequest) -> opensol_core::Result<ExecResult> {
            Ok(ExecResult {
                exit: ExitStatus::code(0),
                stdout: Vec::new(),
                stderr: Vec::new(),
                truncated: false,
            })
        }
        async fn download_file(&self, _path: &str) -> opensol_core::Result<Vec<u8>> {
            Ok(b"ok".to_vec())
        }
        async fn upload_file(&self, _path: &str, _data: Vec<u8>) -> opensol_core::Result<()> {
            Ok(())
        }
    }

    let conn = Connection::new(DummyTransfer);
    for bad in ["", "a\0b"] {
        assert_eq!(
            block_on(conn.download_file(bad)).unwrap_err().kind,
            ErrorKind::InvalidArgument
        );
        assert_eq!(
            block_on(conn.upload_file(bad, b"x".to_vec()))
                .unwrap_err()
                .kind,
            ErrorKind::InvalidArgument
        );
    }
    assert_eq!(
        block_on(conn.download_file("/workspace/file.txt")).unwrap(),
        b"ok"
    );
}
