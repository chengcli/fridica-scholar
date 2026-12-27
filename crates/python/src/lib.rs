//! Native bindings for the synchronous Python API.
use pyo3::prelude::*;

#[pymodule]
mod _native {
    use fridica_scholar as scholar;
    use pyo3::exceptions::{PyRuntimeError, PyValueError};
    use pyo3::prelude::*;
    use std::future::Future;

    // Python handles JSON conversion at the boundary. Keep the interpreter
    // available to other threads throughout network calls and serialization.
    fn run<T: serde::Serialize>(
        py: Python<'_>,
        operation: impl Future<Output = anyhow::Result<T>> + Send,
    ) -> PyResult<String> {
        py.detach(move || -> anyhow::Result<String> {
            let runtime = tokio::runtime::Builder::new_current_thread()
                .enable_all()
                .build()?;
            Ok(serde_json::to_string(&runtime.block_on(operation)?)?)
        })
        .map_err(|err| PyRuntimeError::new_err(err.to_string()))
    }

    #[pyfunction]
    fn search(py: Python<'_>, query: &str, provider: &str, limit: usize) -> PyResult<String> {
        run(py, scholar::search(query, provider, limit))
    }

    #[pyfunction]
    fn resolve(py: Python<'_>, identifier: &str) -> PyResult<String> {
        run(py, scholar::resolve(identifier))
    }

    #[pyfunction]
    fn citations(py: Python<'_>, identifier: &str, limit: usize) -> PyResult<String> {
        run(py, scholar::citations(identifier, limit))
    }

    #[pyfunction]
    fn references(py: Python<'_>, identifier: &str, limit: usize) -> PyResult<String> {
        run(py, scholar::references(identifier, limit))
    }

    #[pyfunction]
    fn export(py: Python<'_>, bibcodes: Vec<String>, format: &str) -> PyResult<String> {
        run(py, scholar::export(&bibcodes, format))
    }

    #[pyfunction]
    fn call(py: Python<'_>, provider: &str, name: &str, arguments: &str) -> PyResult<String> {
        let args = serde_json::from_str(arguments)
            .map_err(|err| PyValueError::new_err(err.to_string()))?;
        run(py, scholar::call(provider, name, args))
    }

    #[pyfunction]
    fn publication_doi(value: &str) -> Option<String> {
        scholar::knowledge::publication_doi(value)
    }

    #[pyfunction]
    fn validate_attributes(py: Python<'_>, manifest: &[u8]) -> PyResult<bool> {
        py.detach(|| {
            serde_json::from_slice(manifest)
                .map(|doc| scholar::knowledge::validate_attributes(&doc))
        })
        .map_err(|err| PyValueError::new_err(err.to_string()))
    }

    #[pyfunction]
    fn paragraph_context(py: Python<'_>, manifest: &str) -> PyResult<String> {
        py.detach(|| {
            let doc = serde_json::from_str(manifest)?;
            serde_json::to_string(&scholar::knowledge::paragraphs::paragraph_context(&doc))
        })
        .map_err(|err| PyValueError::new_err(err.to_string()))
    }

    #[pyfunction]
    fn main(py: Python<'_>, args: Vec<String>) -> i32 {
        py.detach(move || scholar::cli::run(args))
    }
}
