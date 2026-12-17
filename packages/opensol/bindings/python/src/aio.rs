//! Async clients drive the native core; blocking views clone those same clients.
//!
//! Stream consumption and Python delivery are separate: one pending event remains
//! reserved until the Python coroutine resumes and acknowledges it synchronously.
//! Cancelling the bridge future therefore never discards a consumed event.
//! Terminal stream errors use the same delivery slot so cancellation cannot turn
//! an unexpected end into an apparently clean end of iteration.

use super::*;
use pyo3_async_runtimes::tokio::future_into_py;
use std::sync::atomic::{AtomicBool, Ordering};

#[pyclass(name = "AsyncByteStream", frozen)]
pub(super) struct AsyncByteStream {
    stream: Arc<tokio::sync::Mutex<Option<ByteStream>>>,
}

#[pymethods]
impl AsyncByteStream {
    fn next_chunk<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        let stream = self.stream.clone();
        future_into_py(py, async move {
            let mut guard = stream.lock().await;
            let Some(inner) = guard.as_mut() else {
                return Ok(None::<Py<PyBytes>>);
            };
            match inner.next().await {
                Some(Ok(bytes)) => Ok(Some(Python::attach(|py| PyBytes::new(py, &bytes).unbind()))),
                Some(Err(error)) => {
                    *guard = None;
                    Err(exception(error))
                }
                None => {
                    *guard = None;
                    Ok(None)
                }
            }
        })
    }

    fn aclose<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        let stream = self.stream.clone();
        future_into_py(py, async move {
            *stream.lock().await = None;
            Ok(())
        })
    }
}

struct ArchiveImportState {
    tx: Option<tokio::sync::mpsc::Sender<Result<Vec<u8>>>>,
    closed_by_caller: bool,
}

#[pyclass(name = "AsyncArchiveImporter", frozen)]
pub(super) struct AsyncArchiveImporter {
    state: Arc<tokio::sync::Mutex<ArchiveImportState>>,
    aborted: Arc<AtomicBool>,
    finalizing: Arc<AtomicBool>,
    abort_handle: Arc<Mutex<Option<tokio::task::AbortHandle>>>,
    outcome_rx: tokio::sync::watch::Receiver<Option<Result<()>>>,
}

fn aborted_import_error() -> Error {
    Error::new(
        ErrorKind::Transport,
        "python",
        "import_archive",
        "archive import aborted",
    )
}

fn closed_import_error() -> Error {
    Error::new(
        ErrorKind::InvalidArgument,
        "python",
        "import_archive",
        "archive importer is already closed",
    )
}

async fn await_import_outcome(
    outcome_rx: &mut tokio::sync::watch::Receiver<Option<Result<()>>>,
    aborted: &AtomicBool,
    abort_handle: &Mutex<Option<tokio::task::AbortHandle>>,
) -> Result<()> {
    let outcome = match outcome_rx.wait_for(|v| v.is_some()).await {
        Ok(guard) => guard.clone().unwrap_or_else(|| Err(aborted_import_error())),
        Err(_) => Err(aborted_import_error()),
    };
    *abort_handle
        .lock()
        .unwrap_or_else(std::sync::PoisonError::into_inner) = None;
    if aborted.load(Ordering::Acquire) {
        return Err(aborted_import_error());
    }
    outcome
}

impl AsyncArchiveImporter {
    fn cancel_task_sync(&self) {
        self.aborted.store(true, Ordering::Release);
        if let Some(handle) = self
            .abort_handle
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner)
            .take()
        {
            handle.abort();
        }
        if let Ok(mut guard) = self.state.try_lock() {
            guard.tx = None;
        }
    }
}

impl Drop for AsyncArchiveImporter {
    fn drop(&mut self) {
        if self.finalizing.load(Ordering::Acquire) || self.outcome_rx.borrow().is_some() {
            return;
        }
        self.cancel_task_sync();
    }
}

#[pymethods]
impl AsyncArchiveImporter {
    fn write<'py>(&self, py: Python<'py>, data: &[u8]) -> PyResult<Bound<'py, PyAny>> {
        let data = data.to_vec();
        let state = self.state.clone();
        let aborted = self.aborted.clone();
        let abort_handle = self.abort_handle.clone();
        let mut outcome_rx = self.outcome_rx.clone();
        future_into_py(py, async move {
            let (tx, closed_by_caller) = {
                let mut guard = state.lock().await;
                if aborted.load(Ordering::Acquire) {
                    return Err(exception(aborted_import_error()));
                }
                let existing_outcome = outcome_rx.borrow().clone();
                if let Some(outcome) = existing_outcome {
                    guard.tx = None;
                    return match outcome {
                        Err(error) => Err(exception(error)),
                        Ok(()) => {
                            if guard.closed_by_caller {
                                Err(exception(closed_import_error()))
                            } else {
                                Ok(())
                            }
                        }
                    };
                }
                if guard.closed_by_caller {
                    (None, true)
                } else {
                    (guard.tx.clone(), false)
                }
            };
            let Some(tx) = tx else {
                let outcome = await_import_outcome(&mut outcome_rx, &aborted, &abort_handle).await;
                return match outcome {
                    Err(error) => Err(exception(error)),
                    Ok(()) => {
                        if closed_by_caller {
                            Err(exception(closed_import_error()))
                        } else {
                            Ok(())
                        }
                    }
                };
            };
            if tx.send(Ok(data)).await.is_err() {
                let closed_by_caller = {
                    let mut guard = state.lock().await;
                    guard.tx = None;
                    guard.closed_by_caller
                };
                if aborted.load(Ordering::Acquire) {
                    return Err(exception(aborted_import_error()));
                }
                let outcome = await_import_outcome(&mut outcome_rx, &aborted, &abort_handle).await;
                return match outcome {
                    Err(error) => Err(exception(error)),
                    Ok(()) => {
                        if closed_by_caller {
                            Err(exception(closed_import_error()))
                        } else {
                            Ok(())
                        }
                    }
                };
            }
            Ok(())
        })
    }

    fn finish<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        let state = self.state.clone();
        let aborted = self.aborted.clone();
        let abort_handle = self.abort_handle.clone();
        let mut outcome_rx = self.outcome_rx.clone();
        let fut = future_into_py(py, async move {
            {
                let mut guard = state.lock().await;
                guard.closed_by_caller = true;
                guard.tx = None;
            }
            let outcome = await_import_outcome(&mut outcome_rx, &aborted, &abort_handle).await;
            outcome.map_err(exception)
        })?;
        self.finalizing.store(true, Ordering::Release);
        Ok(fut)
    }

    fn abort_sync(&self) {
        self.cancel_task_sync();
    }

    fn abort<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        self.cancel_task_sync();
        let state = self.state.clone();
        let mut outcome_rx = self.outcome_rx.clone();
        future_into_py(py, async move {
            {
                let mut guard = state.lock().await;
                guard.tx = None;
            }
            let _ = outcome_rx.wait_for(|v| v.is_some()).await;
            Ok(())
        })
    }
}

#[pyclass(name = "AsyncConnection", frozen)]
pub(super) struct AsyncConnection {
    pub(super) inner: Connection,
}

#[pymethods]
impl AsyncConnection {
    #[getter]
    fn backend(&self) -> &'static str {
        self.inner.backend()
    }

    fn capabilities<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyDict>> {
        capabilities(py, self.inner.capabilities())
    }

    fn _blocking(&self) -> PyConnection {
        PyConnection {
            inner: self.inner.clone(),
        }
    }

    #[pyo3(signature = (argv, *, cwd=None, env=None, stdin=b"".as_slice(), timeout=None, max_output_bytes=None))]
    #[allow(clippy::too_many_arguments)]
    fn exec<'py>(
        &self,
        py: Python<'py>,
        argv: Vec<String>,
        cwd: Option<String>,
        env: Option<BTreeMap<String, String>>,
        stdin: &[u8],
        timeout: Option<f64>,
        max_output_bytes: Option<&Bound<'_, PyAny>>,
    ) -> PyResult<Bound<'py, PyAny>> {
        let request = ExecRequest {
            command: command(argv, cwd, env),
            stdin: stdin.to_vec(),
            timeout: crate::timeout(timeout)?,
            max_output_bytes: crate::parse_max_output_bytes(max_output_bytes)?,
        };
        let client = self.inner.clone();
        future_into_py(py, async move {
            client
                .exec(request)
                .await
                .map(|inner| PyExecResult { inner })
                .map_err(exception)
        })
    }

    #[pyo3(signature = (script, *, cwd=None, env=None, stdin=b"".as_slice(), timeout=None, max_output_bytes=None))]
    #[allow(clippy::too_many_arguments)]
    fn shell<'py>(
        &self,
        py: Python<'py>,
        script: String,
        cwd: Option<String>,
        env: Option<BTreeMap<String, String>>,
        stdin: &[u8],
        timeout: Option<f64>,
        max_output_bytes: Option<&Bound<'_, PyAny>>,
    ) -> PyResult<Bound<'py, PyAny>> {
        self.exec(
            py,
            Command::shell(script).argv,
            cwd,
            env,
            stdin,
            timeout,
            max_output_bytes,
        )
    }

    fn download_file<'py>(&self, py: Python<'py>, path: String) -> PyResult<Bound<'py, PyAny>> {
        let client = self.inner.clone();
        future_into_py(py, async move {
            let bytes = client.download_file(&path).await.map_err(exception)?;
            Ok(Python::attach(|py| PyBytes::new(py, &bytes).unbind()))
        })
    }

    fn upload_file<'py>(
        &self,
        py: Python<'py>,
        path: String,
        data: &[u8],
    ) -> PyResult<Bound<'py, PyAny>> {
        let data = data.to_vec();
        let client = self.inner.clone();
        future_into_py(py, async move {
            client.upload_file(&path, data).await.map_err(exception)
        })
    }

    fn export_archive<'py>(&self, py: Python<'py>, path: String) -> PyResult<Bound<'py, PyAny>> {
        let client = self.inner.clone();
        future_into_py(py, async move {
            let stream = client.export_archive(&path).await.map_err(exception)?;
            Ok(AsyncByteStream {
                stream: Arc::new(tokio::sync::Mutex::new(Some(stream))),
            })
        })
    }

    fn _begin_import_archive<'py>(
        &self,
        py: Python<'py>,
        path: String,
    ) -> PyResult<Bound<'py, PyAny>> {
        if path.is_empty() || path.contains('\0') {
            return Err(exception(Error::invalid(
                self.inner.backend(),
                "import_archive",
                "path must be nonempty and contain no NUL bytes",
            )));
        }
        if !self
            .inner
            .capabilities()
            .transfer
            .is_some_and(|t| t.archive)
        {
            return Err(exception(Error::unsupported(
                self.inner.backend(),
                "import_archive",
            )));
        }
        let client = self.inner.clone();
        future_into_py(py, async move {
            let aborted = Arc::new(AtomicBool::new(false));
            let aborted_for_stream = aborted.clone();
            let (tx, mut rx) = tokio::sync::mpsc::channel::<Result<Vec<u8>>>(8);
            let stream: ByteStream = Box::pin(futures::stream::poll_fn(move |cx| {
                if aborted_for_stream.load(Ordering::Acquire) {
                    return std::task::Poll::Ready(Some(Err(aborted_import_error())));
                }
                match rx.poll_recv(cx) {
                    std::task::Poll::Ready(None) if aborted_for_stream.load(Ordering::Acquire) => {
                        std::task::Poll::Ready(Some(Err(aborted_import_error())))
                    }
                    other => other,
                }
            }));
            let worker = tokio::spawn(async move { client.import_archive(&path, stream).await });
            let abort_handle = worker.abort_handle();
            let (outcome_tx, outcome_rx) = tokio::sync::watch::channel::<Option<Result<()>>>(None);
            tokio::spawn(async move {
                let outcome = match worker.await {
                    Ok(result) => result,
                    Err(join_err) if join_err.is_cancelled() => Err(aborted_import_error()),
                    Err(_) => Err(Error::new(
                        ErrorKind::Backend,
                        "python",
                        "import_archive",
                        "archive import task panicked",
                    )),
                };
                let _ = outcome_tx.send(Some(outcome));
            });
            Ok(AsyncArchiveImporter {
                state: Arc::new(tokio::sync::Mutex::new(ArchiveImportState {
                    tx: Some(tx),
                    closed_by_caller: false,
                })),
                aborted,
                finalizing: Arc::new(AtomicBool::new(false)),
                abort_handle: Arc::new(Mutex::new(Some(abort_handle))),
                outcome_rx,
            })
        })
    }
}

#[pyclass(name = "AsyncSandboxManager", frozen)]
pub(super) struct AsyncSandboxManager {
    pub(super) inner: SandboxManager,
}

#[pymethods]
impl AsyncSandboxManager {
    fn _blocking(&self) -> PySandboxManager {
        PySandboxManager {
            inner: self.inner.clone(),
        }
    }

    #[getter]
    fn backend(&self) -> &'static str {
        self.inner.backend()
    }
    fn capabilities<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyDict>> {
        capabilities(py, self.inner.capabilities())
    }
    fn get(&self, sandbox: PyRef<'_, PySandboxRef>) -> AsyncSandbox {
        AsyncSandbox {
            inner: self.inner.get(sandbox.inner.clone()),
        }
    }
    fn list<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        let client = self.inner.clone();
        future_into_py(py, async move {
            client
                .list()
                .await
                .map(|items| {
                    items
                        .into_iter()
                        .map(|inner| PySandboxInfo { inner })
                        .collect::<Vec<_>>()
                })
                .map_err(exception)
        })
    }
    fn create<'py>(&self, py: Python<'py>, spec: &str) -> PyResult<Bound<'py, PyAny>> {
        let client = self.inner.clone();
        let spec = construction::sandbox_spec(spec)?;
        future_into_py(py, async move {
            client
                .create(spec)
                .await
                .map(|inner| AsyncSandbox { inner })
                .map_err(exception)
        })
    }
}

#[pyclass(name = "AsyncSandbox", frozen)]
pub(super) struct AsyncSandbox {
    inner: opensol_core::Sandbox,
}

#[pymethods]
impl AsyncSandbox {
    fn capabilities<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyDict>> {
        capabilities(py, self.inner.capabilities())
    }
    #[getter]
    fn r#ref(&self) -> PySandboxRef {
        PySandboxRef {
            inner: self.inner.reference().clone(),
        }
    }
    fn inspect<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        let client = self.inner.clone();
        future_into_py(py, async move {
            client
                .inspect()
                .await
                .map(|inner| PySandboxInfo { inner })
                .map_err(exception)
        })
    }
    fn start<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        let client = self.inner.clone();
        future_into_py(py, async move { client.start().await.map_err(exception) })
    }
    fn stop<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        let client = self.inner.clone();
        future_into_py(py, async move { client.stop().await.map_err(exception) })
    }
    fn delete<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        let client = self.inner.clone();
        future_into_py(py, async move { client.delete().await.map_err(exception) })
    }
    fn fork<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        let client = self.inner.clone();
        future_into_py(py, async move {
            client
                .fork()
                .await
                .map(|inner| AsyncSandbox { inner })
                .map_err(exception)
        })
    }
    fn set_timeout<'py>(
        &self,
        py: Python<'py>,
        timeout: &Bound<'_, PyAny>,
    ) -> PyResult<Bound<'py, PyAny>> {
        let duration = crate::parse_positive_timeout(timeout)?;
        let client = self.inner.clone();
        future_into_py(py, async move {
            client.set_timeout(duration).await.map_err(exception)
        })
    }
    fn expose_port<'py>(
        &self,
        py: Python<'py>,
        port: &Bound<'_, PyAny>,
    ) -> PyResult<Bound<'py, PyAny>> {
        let port = crate::parse_port(port)?;
        let client = self.inner.clone();
        future_into_py(py, async move {
            client
                .expose_port(port)
                .await
                .map(|inner| PyExposedEndpoint { inner })
                .map_err(exception)
        })
    }
}

/// The Python wrapper serializes consumers, while this lock also covers a bridge
/// future that has been cancelled but has not yet stopped on the Rust executor.
#[pyclass(name = "AsyncOutputSubscription", frozen)]
pub(super) struct AsyncOutputSubscription {
    backend: String,
    delivery: SubscriptionDelivery,
    state: Arc<tokio::sync::Mutex<SubscriptionState>>,
    pending: Arc<Mutex<Option<Result<ProcessEvent>>>>,
    abort: AbortHandle,
    closed: Arc<AtomicBool>,
}

impl From<OutputSubscription> for AsyncOutputSubscription {
    fn from(subscription: OutputSubscription) -> Self {
        let (abort, registration) = AbortHandle::new_pair();
        Self {
            backend: subscription.backend().to_owned(),
            delivery: subscription.capabilities().clone(),
            state: Arc::new(tokio::sync::Mutex::new(SubscriptionState {
                events: Some(Box::pin(Abortable::new(subscription.events, registration))),
            })),
            pending: Arc::new(Mutex::new(None)),
            abort,
            closed: Arc::new(AtomicBool::new(false)),
        }
    }
}

fn delivery_lock_error() -> PyErr {
    exception(Error::new(
        ErrorKind::Backend,
        "python",
        "output",
        "output delivery lock failed",
    ))
}

#[pymethods]
impl AsyncOutputSubscription {
    fn capabilities<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyDict>> {
        capabilities(py, &self.delivery)
    }
    #[pyo3(signature = (*, timeout=None))]
    fn _reserve<'py>(&self, py: Python<'py>, timeout: Option<f64>) -> PyResult<Bound<'py, PyAny>> {
        let timeout = crate::timeout(timeout)?;
        let state = self.state.clone();
        let pending = self.pending.clone();
        let closed = self.closed.clone();
        let backend = self.backend.clone();
        future_into_py(py, async move {
            let mut state = state.lock().await;
            if closed.load(Ordering::Acquire) {
                return Ok(None);
            }
            // Building a Python exception may acquire the GIL. Release the
            // delivery mutex first; synchronous acknowledgement holds the GIL.
            let reserved = pending.lock().map_err(|_| delivery_lock_error())?.clone();
            if let Some(event) = reserved {
                return event
                    .map(|inner| Some(PyProcessEvent { inner }))
                    .map_err(exception);
            }
            let consume = subscription_event(&mut state, &closed, &backend);
            let event = match timeout {
                Some(timeout) => tokio::time::timeout(timeout, consume)
                    .await
                    .map_err(|_| exception(subscription_timeout(&backend, "output")))?,
                None => consume.await,
            };
            // Shared consumption has already recorded completion or terminal closure.
            // No await separates that native result from reserving its Python delivery;
            // a timer expiry above leaves both the stream and pending slot untouched.
            match event {
                Ok(Some(event)) => {
                    *pending.lock().map_err(|_| delivery_lock_error())? = Some(Ok(event.clone()));
                    Ok(Some(PyProcessEvent { inner: event }))
                }
                Err(error) => {
                    *pending.lock().map_err(|_| delivery_lock_error())? = Some(Err(error.clone()));
                    Err(exception(error))
                }
                Ok(None) => Ok(None),
            }
        })
    }

    /// Called synchronously, without an intervening await, only after Python has
    /// received a reserved event. Cancellation before that point retains it.
    fn _commit(&self) -> PyResult<()> {
        self.pending
            .lock()
            .map_err(|_| delivery_lock_error())?
            .take();
        Ok(())
    }

    fn aclose<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        self.closed.store(true, Ordering::Release);
        self.abort.abort();
        let state = self.state.clone();
        let pending = self.pending.clone();
        future_into_py(py, async move {
            state.lock().await.events = None;
            pending.lock().map_err(|_| delivery_lock_error())?.take();
            Ok(())
        })
    }
}

#[pyclass(name = "AsyncProcessManager", frozen)]
pub(super) struct AsyncProcessManager {
    pub(super) inner: ProcessManager,
}

#[pymethods]
impl AsyncProcessManager {
    fn _blocking(&self) -> PyProcessManager {
        PyProcessManager {
            inner: self.inner.clone(),
        }
    }

    #[getter]
    fn backend(&self) -> &'static str {
        self.inner.backend()
    }

    fn capabilities<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyDict>> {
        capabilities(py, self.inner.capabilities())
    }

    fn get(&self, process: PyRef<'_, PyProcessRef>) -> resources::AsyncProcess {
        resources::AsyncProcess {
            inner: self.inner.get(process.inner.clone()),
        }
    }

    fn probe<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        let client = self.inner.clone();
        future_into_py(py, async move {
            client
                .probe()
                .await
                .map(|inner| resources::PyManagerInfo { inner })
                .map_err(exception)
        })
    }

    fn list<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        let client = self.inner.clone();
        future_into_py(py, async move {
            client
                .list()
                .await
                .map(|list| {
                    list.into_iter()
                        .map(|inner| PyProcessInfo { inner })
                        .collect::<Vec<_>>()
                })
                .map_err(exception)
        })
    }

    #[pyo3(signature = (argv, *, cwd=None, env=None, stdin=false, pty=None))]
    fn spawn<'py>(
        &self,
        py: Python<'py>,
        argv: Vec<String>,
        cwd: Option<String>,
        env: Option<BTreeMap<String, String>>,
        stdin: bool,
        pty: Option<(u32, u32)>,
    ) -> PyResult<Bound<'py, PyAny>> {
        let request = SpawnRequest {
            command: command(argv, cwd, env),
            stdin,
            pty: pty.map(|(cols, rows)| PtySize { cols, rows }),
        };
        let client = self.inner.clone();
        future_into_py(py, async move {
            client
                .spawn(request)
                .await
                .map(|process| resources::AsyncProcess { inner: process })
                .map_err(exception)
        })
    }
}

pub(super) fn register(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_class::<AsyncByteStream>()?;
    module.add_class::<AsyncArchiveImporter>()?;
    module.add_class::<AsyncConnection>()?;
    module.add_class::<AsyncSandboxManager>()?;
    module.add_class::<AsyncSandbox>()?;
    module.add_class::<AsyncProcessManager>()?;
    module.add_class::<AsyncOutputSubscription>()?;
    Ok(())
}
