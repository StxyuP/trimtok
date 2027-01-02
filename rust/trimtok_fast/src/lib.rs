//! pyo3 adapter for `trimtok_core`: the only crate that sees Python objects.
//!
//! Each `#[pyfunction]` below keeps its Python-visible name, argument names,
//! defaults and return type, decodes Python strings once at the boundary
//! (`py_lines`, `wtf8_lossy_1to1`) and delegates the logic to `trimtok_core`.

use pyo3::prelude::*;
use std::cell::RefCell;
use trimtok_core::{
    fault_batch_lines, fault_line, fault_sig_batch_lines, group_search_hits_impl, is_exempt_str,
    looks_search_shaped_str, looks_secret_str, normalize_batch_lines, prune_js_lines,
    prune_python_lines, prune_test_runner_str, template_scan_batch2_lines,
    unwrap_numbered_lines_impl, TtError, FOLD_SECTION_HEAD_KEEP, FOLD_SECTION_MIN_LINES,
    FOLD_SECTION_TAIL_KEEP,
};

/// The one place a core error becomes a Python exception.
fn tt_err_to_pyerr(e: TtError) -> PyErr {
    match e {
        TtError::Deadline => pyo3::exceptions::PyTimeoutError::new_err("Trimtok deadline exceeded"),
        TtError::BadInput(m) => pyo3::exceptions::PyValueError::new_err(m),
        TtError::Io(e) => pyo3::exceptions::PyOSError::new_err(e.to_string()),
    }
}

/// Deadline closure for the core hooks: calls `deadline.check()` and maps the
/// Python TimeoutError to `TtError::Deadline`, keeping the original exception
/// in `stash` so the adapter can re-raise it unchanged.
fn deadline_closure<'a>(
    deadline: Option<&'a Bound<'_, PyAny>>,
    stash: &'a RefCell<Option<PyErr>>,
) -> impl Fn() -> Result<(), TtError> + 'a {
    move || {
        if let Some(dl) = deadline {
            if let Err(e) = dl.call_method0("check") {
                *stash.borrow_mut() = Some(e);
                return Err(TtError::Deadline);
            }
        }
        Ok(())
    }
}

/// Re-raise the stashed Python exception for `Deadline`, else map the core error.
fn deadline_err(stash: &RefCell<Option<PyErr>>) -> PyErr {
    stash
        .borrow_mut()
        .take()
        .unwrap_or_else(|| tt_err_to_pyerr(TtError::Deadline))
}

fn py_lines(lines: &Bound<'_, PyAny>) -> PyResult<Vec<String>> {
    let mut out = Vec::with_capacity(lines.len().unwrap_or(0));
    for item in lines.try_iter()? {
        let item = item?;
        let s = item
            .cast::<pyo3::types::PyString>()
            .map_err(|_| pyo3::exceptions::PyTypeError::new_err("expected str"))?;
        out.push(match s.to_str() {
            Ok(v) => v.to_owned(),
            Err(_) => wtf8_lossy_1to1(s, '?'),
        });
    }
    Ok(out)
}

/// Batch verdicts for a whole payload (t13). One FFI crossing.
#[pyfunction]
fn fault_batch(lines: &Bound<'_, PyAny>) -> PyResult<Vec<bool>> {
    let lines = py_lines(lines)?;
    Ok(fault_batch_lines(&lines))
}

/// Port of signals.is_fault_line (Phase 2b): single-line fault verdict.
#[pyfunction]
#[pyo3(signature = (text))]
fn is_fault_line(text: &Bound<'_, pyo3::types::PyString>) -> bool {
    match text.to_str() {
        Ok(s) => !s.is_empty() && fault_line(s),
        Err(_) => {
            let owned = wtf8_lossy_1to1(text, '\u{FFFD}');
            !owned.is_empty() && fault_line(&owned)
        }
    }
}

/// Faithful port of signals.is_exempt: TRIMTOK_KEEP prefix OR exempt regex.
#[pyfunction]
fn is_exempt(text: &Bound<'_, pyo3::types::PyString>) -> bool {
    match text.to_str() {
        Ok(line) => is_exempt_str(line),
        Err(_) => is_exempt_str(&wtf8_lossy_1to1(text, '?')),
    }
}

/// Combined batch: one FFI crossing per payload computing exempt flags,
/// value-line flags, and slot-substituted text for template keys.
/// Two-input: exempt/value verdicts on the raw lines, slot substitution on the
/// normalized lines, because callers check the value pattern on the original
/// line but build template keys from the normalized one. Contract:
/// raw_lines.len() == norm_lines.len() (enforced by zipping).
#[pyfunction]
fn template_scan_batch2(
    raw_lines: &Bound<'_, PyAny>,
    norm_lines: &Bound<'_, PyAny>,
) -> PyResult<(Vec<bool>, Vec<bool>, Vec<String>)> {
    let raw_lines = py_lines(raw_lines)?;
    let norm_lines = py_lines(norm_lines)?;
    Ok(template_scan_batch2_lines(&raw_lines, &norm_lines))
}

/// Port of core._normalize_line for a whole payload (t12). One FFI crossing.
#[pyfunction]
fn normalize_batch(lines: &Bound<'_, PyAny>) -> PyResult<Vec<String>> {
    let lines = py_lines(lines)?;
    Ok(normalize_batch_lines(&lines))
}

/// Port of core._fault_sig for a whole payload (t12). One FFI crossing.
#[pyfunction]
fn fault_sig_batch(lines: &Bound<'_, PyAny>) -> PyResult<Vec<String>> {
    let lines = py_lines(lines)?;
    Ok(fault_sig_batch_lines(&lines))
}

/// Port of `pruners.listing.group_directory_siblings` (Phase 1a).
///
/// A directory holding at least `threshold` entries collapses into a single
/// `dir (N files modified) [tt:grouped]` line at its first entry; every other
/// line passes through unchanged. Returns the input unchanged when no
/// directory reaches the threshold.
#[pyfunction]
#[pyo3(signature = (lines, threshold=5))]
fn group_directory_siblings(lines: Vec<String>, threshold: i64) -> Vec<String> {
    trimtok_core::group_directory_siblings(lines, threshold)
}

/// Port of `pruners.diff.prune_unified_diff` (Phase 1b).
///
/// The Python original wraps everything in `try/except Exception: return text`,
/// so this port stays panic-free instead of catching: every slice below is
/// guarded by the same inequalities the Python code relies on.
#[pyfunction]
#[pyo3(signature = (text, budget=200))]
fn prune_unified_diff(text: String, budget: i64) -> String {
    trimtok_core::prune_unified_diff(text, budget)
}

/// Port of `pruners.traceback.prune_python_traceback` (Phase 1d).
///
/// Python wraps nothing in try/except here, so this port is a straight
/// transliteration; every index is guarded by the same bounds the Python loop
/// conditions imply, so it cannot panic on user data.
#[pyfunction]
#[pyo3(signature = (lines))]
fn prune_python_traceback(lines: Vec<String>) -> Vec<String> {
    prune_python_lines(&lines)
}

/// Port of `pruners.traceback.prune_js_traceback` (Phase 1d).
#[pyfunction]
#[pyo3(signature = (lines))]
fn prune_js_traceback(lines: Vec<String>) -> Vec<String> {
    prune_js_lines(&lines)
}

/// Port of `pruners.traceback.prune_traceback` (Phase 1d).
///
/// The Python original swallows every exception and returns `text`; this port
/// has no fallible step (no `unwrap`/`expect` on user data, no unchecked
/// indexing) and reproduces the same early returns instead.
#[pyfunction]
#[pyo3(signature = (text))]
fn prune_traceback(text: String) -> String {
    trimtok_core::prune_traceback(text)
}

/// Port of `pruners.fold.fold_sections` (Phase 1f).
///
/// The Python original wraps everything in `try/except Exception: return None`,
/// so this port is panic-free instead of catching: every slice is guarded by
/// the same inequalities the Python code relies on, and the head/tail ranges
/// use saturating arithmetic so an absurd `head_keep`/`tail_keep` cannot
/// overflow.
#[pyfunction]
#[pyo3(signature = (text, *, head_keep = FOLD_SECTION_HEAD_KEEP, tail_keep = FOLD_SECTION_TAIL_KEEP, min_lines = FOLD_SECTION_MIN_LINES))]
fn fold_sections(
    text: String,
    head_keep: i64,
    tail_keep: i64,
    min_lines: i64,
) -> Option<(Vec<String>, i64, i64)> {
    trimtok_core::fold_sections(text, head_keep, tail_keep, min_lines)
}

/// Port of `pruners.fold.fold_text_structure` (Phase 1f).
///
/// The Python original wraps everything in `try/except Exception: return text, 0`
/// so this port is panic-free instead of catching: `use_p` is only true when
/// both prefix/line-number lists are exactly `total` long, so every index below
/// is in range by construction.
#[pyfunction]
#[pyo3(signature = (text, r#ref = String::new(), *, line_prefixes = None, line_nos = None, allow_read_file_hint = true))]
fn fold_text_structure(
    text: String,
    r#ref: String,
    line_prefixes: Option<Vec<String>>,
    line_nos: Option<Vec<i64>>,
    allow_read_file_hint: bool,
) -> (String, i64) {
    trimtok_core::fold_text_structure(text, r#ref, line_prefixes, line_nos, allow_read_file_hint)
}

/// Port of `pruners.test_runner.prune_test_runner` (Phase 1c).
///
/// The Python original wraps everything in `try/except Exception: return text, 0`,
/// so this port stays panic-free instead of catching: every slice is taken
/// through `str::get`, and a payload that cannot be decoded as UTF-8 (lone
/// surrogates) is handed straight back, matching the source function's
/// fail-open return behavior for payloads that cannot cross the UTF-8 boundary.
#[pyfunction]
#[pyo3(signature = (text))]
fn prune_test_runner(
    text: &Bound<'_, pyo3::types::PyString>,
) -> PyResult<(Py<pyo3::types::PyString>, usize)> {
    let py = text.py();
    let src = match text.to_str() {
        Ok(s) => s,
        Err(_) => return Ok((text.clone().unbind(), 0)),
    };
    match prune_test_runner_str(src) {
        Some((res, pass_count)) => Ok((pyo3::types::PyString::new(py, &res).unbind(), pass_count)),
        None => Ok((text.clone().unbind(), 0)),
    }
}

/// Port of `pruners.search.looks_search_shaped` (Phase 1e).
#[pyfunction]
#[pyo3(signature = (text))]
fn looks_search_shaped(text: &Bound<'_, pyo3::types::PyString>) -> bool {
    match text.to_str() {
        Ok(s) => looks_search_shaped_str(s),
        // Lone surrogates cannot cross into Rust; Python's `except: return False`.
        Err(_) => false,
    }
}

/// Port of `pruners.search.group_search_hits` (Phase 1e).
#[pyfunction]
#[pyo3(signature = (text, owner = None, deadline = None))]
fn group_search_hits(
    py: Python<'_>,
    text: &Bound<'_, pyo3::types::PyString>,
    owner: Option<String>,
    deadline: Option<&Bound<'_, pyo3::types::PyAny>>,
) -> PyResult<(Py<pyo3::types::PyString>, i64)> {
    let src = match text.to_str() {
        Ok(s) => s,
        Err(_) => return Ok((text.clone().unbind(), 0)),
    };
    let stash: RefCell<Option<PyErr>> = RefCell::new(None);
    let check = deadline_closure(deadline, &stash);
    let dl: Option<&dyn Fn() -> Result<(), TtError>> = if deadline.is_some() {
        Some(&check)
    } else {
        None
    };
    match group_search_hits_impl(src, owner.as_deref(), dl) {
        Ok(Some((new_text, saved))) => {
            Ok((pyo3::types::PyString::new(py, &new_text).unbind(), saved))
        }
        Ok(None) => Ok((text.clone().unbind(), 0)),
        // Fail-open once, at the adapter: a deadline hit ships the text as is
        // (the Python body wraps this call in `except Exception: return text, 0`).
        Err(TtError::Deadline) => Ok((text.clone().unbind(), 0)),
        Err(other) => Err(tt_err_to_pyerr(other)),
    }
}

/// WTF-8 (`encode("utf-8", "surrogatepass")`) decoded 1:1: each unpaired
/// surrogate becomes one `repl` char, so code-point indices and `\w`/`\s`
/// classes stay identical to CPython. PyO3's `to_string_lossy` cannot be used
/// here: it turns one surrogate into three U+FFFD, which shifts every index.
/// `repl` is U+FFFD where CPython keeps the raw code point, and `?` where the
/// Python side called `encode("utf-8", "replace")`.
fn wtf8_lossy_1to1(text: &Bound<'_, pyo3::types::PyString>, repl: char) -> String {
    let Ok(enc) = text.call_method1("encode", ("utf-8", "surrogatepass")) else {
        return String::new();
    };
    let Ok(b) = enc.extract::<Vec<u8>>() else {
        return String::new();
    };
    let mut out = String::with_capacity(b.len());
    let mut i = 0usize;
    while i < b.len() {
        if b[i] == 0xED
            && i + 2 < b.len()
            && (0xA0..=0xBF).contains(&b[i + 1])
            && (0x80..=0xBF).contains(&b[i + 2])
        {
            out.push(repl);
            i += 3;
            continue;
        }
        match std::str::from_utf8(&b[i..]) {
            Ok(rest) => {
                out.push_str(rest);
                break;
            }
            Err(e) => {
                let valid = e.valid_up_to();
                if valid > 0 {
                    out.push_str(std::str::from_utf8(&b[i..i + valid]).expect("validated"));
                    i += valid;
                } else {
                    out.push(repl);
                    i += 1;
                }
            }
        }
    }
    out
}

/// Port of `policy.looks_secret` (Phase 2): matching shape name or "".
#[pyfunction]
#[pyo3(signature = (text, head_chars = 4096))]
fn looks_secret(text: &Bound<'_, pyo3::types::PyString>, head_chars: usize) -> String {
    match text.to_str() {
        Ok(s) => looks_secret_str(s, head_chars),
        Err(_) => looks_secret_str(&wtf8_lossy_1to1(text, '\u{FFFD}'), head_chars),
    }
}

/// Port of `dedup_file_lane._unwrap_numbered_lines` (Phase 2d).
#[pyfunction]
fn unwrap_numbered_lines(
    text: &Bound<'_, pyo3::types::PyString>,
) -> (
    String,
    Option<Vec<String>>,
    Option<Vec<String>>,
    Vec<String>,
    Vec<String>,
) {
    match text.to_str() {
        Ok(s) => unwrap_numbered_lines_impl(s),
        Err(_) => unwrap_numbered_lines_impl(&wtf8_lossy_1to1(text, '?')),
    }
}

// ---------------------------------------------------------------------------
// Phase 2c boundary: core._fold_templates / core._fold_repeats
// ---------------------------------------------------------------------------

/// Extract a Python list of (str, bool) pairs; lone surrogates decode to `?`.
fn py_flagged(flagged: &Bound<'_, PyAny>) -> PyResult<Vec<(String, bool)>> {
    let mut out = Vec::new();
    for item in flagged.try_iter()? {
        let item = item?;
        let tup = item
            .cast::<pyo3::types::PyTuple>()
            .map_err(|_| pyo3::exceptions::PyTypeError::new_err("expected (str, bool)"))?;
        let s_obj = tup
            .get_item(0)?
            .cast::<pyo3::types::PyString>()
            .map_err(|_| pyo3::exceptions::PyTypeError::new_err("expected str"))?
            .clone();
        let important: bool = tup.get_item(1)?.extract()?;
        let s = match s_obj.to_str() {
            Ok(v) => v.to_owned(),
            Err(_) => wtf8_lossy_1to1(&s_obj, '?'),
        };
        out.push((s, important));
    }
    Ok(out)
}

/// Port of core._fold_templates (Phase 2c).
#[pyfunction]
#[pyo3(signature = (flagged, deadline = None))]
fn fold_templates(
    flagged: &Bound<'_, PyAny>,
    deadline: Option<&Bound<'_, PyAny>>,
) -> PyResult<(Vec<(String, bool)>, i64, i64)> {
    let flagged = py_flagged(flagged)?;
    let stash: RefCell<Option<PyErr>> = RefCell::new(None);
    let check = deadline_closure(deadline, &stash);
    let dl: Option<&dyn Fn() -> Result<(), TtError>> = if deadline.is_some() {
        Some(&check)
    } else {
        None
    };
    trimtok_core::fold_templates_impl(&flagged, dl).map_err(|e| match e {
        TtError::Deadline => deadline_err(&stash),
        other => tt_err_to_pyerr(other),
    })
}

/// Port of core._fold_repeats (Phase 2c).
#[pyfunction]
#[pyo3(signature = (flagged, deadline = None))]
fn fold_repeats(
    flagged: &Bound<'_, PyAny>,
    deadline: Option<&Bound<'_, PyAny>>,
) -> PyResult<(Vec<(String, bool)>, i64)> {
    let flagged = py_flagged(flagged)?;
    let stash: RefCell<Option<PyErr>> = RefCell::new(None);
    let check = deadline_closure(deadline, &stash);
    let dl: Option<&dyn Fn() -> Result<(), TtError>> = if deadline.is_some() {
        Some(&check)
    } else {
        None
    };
    trimtok_core::fold_repeats_impl(&flagged, dl).map_err(|e| match e {
        TtError::Deadline => deadline_err(&stash),
        other => tt_err_to_pyerr(other),
    })
}

/// Port of prerewrite.rewrite_argv.
#[pyfunction]
#[pyo3(signature = (argv))]
fn rewrite_argv(argv: Vec<String>) -> Vec<String> {
    trimtok_core::rewrite_argv_impl(&argv)
}

/// Port of filters.try_command_filter.
#[pyfunction]
#[pyo3(signature = (command, output))]
fn try_command_filter(command: &str, output: &Bound<'_, PyAny>) -> Option<String> {
    let s = output.cast::<pyo3::types::PyString>().ok()?;
    let owned = match s.to_str() {
        Ok(v) => v.to_owned(),
        Err(_) => wtf8_lossy_1to1(s, '?'),
    };
    trimtok_core::try_command_filter_impl(command, &owned)
}

/// Port of guard.find_stub_markers.
#[pyfunction]
#[pyo3(signature = (text))]
fn find_stub_markers(text: &Bound<'_, pyo3::types::PyString>) -> Vec<(usize, String, String)> {
    let owned = match text.to_str() {
        Ok(v) => v.to_owned(),
        Err(_) => wtf8_lossy_1to1(text, '?'),
    };
    trimtok_core::find_stub_markers_impl(&owned)
        .into_iter()
        .map(|h| (h.line, h.kind.to_string(), h.marker))
        .collect()
}

/// Port of kv_lock.extract_dynamic.
#[pyfunction]
#[pyo3(signature = (content))]
fn extract_dynamic(content: &Bound<'_, pyo3::types::PyString>) -> Vec<(String, String, String)> {
    let owned = match content.to_str() {
        Ok(v) => v.to_owned(),
        Err(_) => wtf8_lossy_1to1(content, '?'),
    };
    trimtok_core::extract_dynamic_impl(&owned)
        .into_iter()
        .map(|f| (f.name, f.original, f.placeholder))
        .collect()
}

/// Port of kv_lock.stabilize_prompt.
#[pyfunction]
#[pyo3(signature = (content))]
fn stabilize_prompt(content: &Bound<'_, pyo3::types::PyString>) -> String {
    let owned = match content.to_str() {
        Ok(v) => v.to_owned(),
        Err(_) => wtf8_lossy_1to1(content, '?'),
    };
    trimtok_core::stabilize_prompt_impl(&owned)
}

/// Port of policy.classify returning `(verbatim, reason, level, toon_ok)`.
#[pyfunction]
#[pyo3(signature = (text, tool = "", path = "", pressure = 0.0, toon_ok = true, allow_secret_scan = true))]
fn classify_policy(
    text: &Bound<'_, pyo3::types::PyString>,
    tool: &str,
    path: &str,
    pressure: f64,
    toon_ok: bool,
    allow_secret_scan: bool,
) -> (bool, String, String, bool) {
    let owned = match text.to_str() {
        Ok(v) => v.to_owned(),
        Err(_) => wtf8_lossy_1to1(text, '?'),
    };
    let d = trimtok_core::classify_impl(&owned, tool, path, pressure, toon_ok, allow_secret_scan);
    (d.verbatim, d.reason.to_string(), d.level.to_string(), d.toon_ok)
}

/// Port of policy.model_family_of.
#[pyfunction]
#[pyo3(signature = (model_name))]
fn model_family_of(model_name: &str) -> String {
    trimtok_core::model_family_of_impl(model_name).to_string()
}

/// Port of policy.toon_allowed_for.
#[pyfunction]
#[pyo3(signature = (family, mode = "auto"))]
fn toon_allowed_for(family: &str, mode: &str) -> bool {
    trimtok_core::toon_allowed_for_impl(family, mode)
}

/// Port of policy.level_for_pressure.
#[pyfunction]
#[pyo3(signature = (pressure))]
fn level_for_pressure(pressure: f64) -> String {
    trimtok_core::level_for_pressure_impl(pressure).to_string()
}

/// Port of policy.budget_for.
#[pyfunction]
#[pyo3(signature = (level, default))]
fn budget_for(level: &str, default: i64) -> i64 {
    trimtok_core::budget_for_impl(level, default)
}

/// Port of policy.fold_min_lines.
#[pyfunction]
#[pyo3(signature = (level))]
fn fold_min_lines(level: &str) -> i64 {
    trimtok_core::fold_min_lines_impl(level)
}

/// Port of toon_codec._split_cells.
#[pyfunction]
#[pyo3(signature = (line))]
fn split_toon_cells(line: &str) -> PyResult<Vec<String>> {
    trimtok_core::split_cells_impl(line).map_err(tt_err_to_pyerr)
}

/// Batch port of toon_codec._split_cells.
#[pyfunction]
#[pyo3(signature = (lines))]
fn split_toon_cells_batch(lines: &Bound<'_, PyAny>) -> PyResult<Vec<Vec<String>>> {
    let lines = py_lines(lines)?;
    trimtok_core::split_cells_batch_impl(&lines).map_err(tt_err_to_pyerr)
}

/// Port of toon_codec._encode_cell for string values.
#[pyfunction]
#[pyo3(signature = (value, prefix = ""))]
fn encode_toon_str_cell(value: &str, prefix: &str) -> String {
    trimtok_core::encode_str_cell_impl(value, prefix)
}

/// Port of toon_codec `_NAME_RE.match`.
#[pyfunction]
#[pyo3(signature = (name))]
fn is_toon_name(name: &str) -> bool {
    trimtok_core::is_toon_name_impl(name)
}

/// Port of toon_codec `_NUM_RE.match` (ASCII-only).
#[pyfunction]
#[pyo3(signature = (token))]
fn is_toon_num(token: &str) -> bool {
    trimtok_core::is_toon_num_impl(token)
}

/// Port of toon_codec `_HDR_RE.match`.
#[pyfunction]
#[pyo3(signature = (line))]
fn parse_toon_header(line: &str) -> Option<(String, usize, String)> {
    trimtok_core::parse_toon_header_impl(line)
}

/// Port of toon_codec `_PREFIX_RE.match` returning the prefix value.
#[pyfunction]
#[pyo3(signature = (line))]
fn parse_toon_prefix(line: &str) -> Option<String> {
    trimtok_core::parse_toon_prefix_impl(line)
}

/// Port of handoff.redact_secrets.
#[pyfunction]
#[pyo3(signature = (text))]
fn redact_secrets(text: &str) -> (String, usize) {
    trimtok_core::redact_secrets_impl(text)
}

/// Port of handoff._one_line with word and Thai combining-mark-safe truncation.
#[pyfunction]
#[pyo3(signature = (text, limit = 160))]
fn handoff_one_line(text: &str, limit: usize) -> String {
    trimtok_core::handoff_one_line_impl(text, limit)
}

/// Port of handoff._strip_unbalanced_md.
#[pyfunction]
#[pyo3(signature = (line))]
fn strip_unbalanced_md(line: &str) -> String {
    trimtok_core::strip_unbalanced_md_impl(line)
}

/// Port of handoff user-request body extractor.
#[pyfunction]
#[pyo3(signature = (content))]
fn extract_user_req(content: &str) -> String {
    trimtok_core::extract_user_req_impl(content)
}

/// Port of handoff AGY exit-code extractor.
#[pyfunction]
#[pyo3(signature = (content))]
fn extract_exit_code(content: &str) -> Option<i32> {
    trimtok_core::extract_exit_code_impl(content)
}

/// Port of handoff AGY background task-id extractor.
#[pyfunction]
#[pyo3(signature = (content))]
fn extract_task_id(content: &str) -> Option<String> {
    trimtok_core::extract_task_id_impl(content)
}

/// Port of handoff path extractor with lookbehind guard rewrite.
#[pyfunction]
#[pyo3(signature = (text))]
fn extract_handoff_paths(text: &str) -> Vec<String> {
    trimtok_core::extract_handoff_paths_impl(text)
}

/// Port of handoff CCR `#c...` ref extractor.
#[pyfunction]
#[pyo3(signature = (text))]
fn extract_handoff_refs(text: &str) -> Vec<String> {
    trimtok_core::extract_handoff_refs_impl(text)
}

/// Port of handoff._extract_constraints.
#[pyfunction]
#[pyo3(signature = (text))]
fn extract_constraints(text: &str) -> Vec<String> {
    trimtok_core::extract_constraints_impl(text)
}

/// Port of handoff pass-line filter for verified exit-0 checks.
#[pyfunction]
#[pyo3(signature = (line))]
fn is_handoff_pass_line(line: &str) -> bool {
    trimtok_core::is_handoff_pass_line_impl(line)
}

/// Port of handoff._pick_error_line.
#[pyfunction]
#[pyo3(signature = (content))]
fn pick_handoff_error_line(content: &str) -> String {
    trimtok_core::pick_handoff_error_line_impl(content)
}

/// Port of handoff._extract_decisions.
#[pyfunction]
#[pyo3(signature = (assistant_texts))]
fn extract_decisions(assistant_texts: Vec<String>) -> Vec<String> {
    trimtok_core::extract_decisions_impl(&assistant_texts)
}

/// Port of handoff._extract_edit_anchors.
#[pyfunction]
#[pyo3(signature = (chunks, start_line = None, end_line = None))]
fn extract_edit_anchors(
    chunks: Vec<String>,
    start_line: Option<i64>,
    end_line: Option<i64>,
) -> Vec<String> {
    trimtok_core::extract_edit_anchors_impl(&chunks, start_line, end_line)
}

/// Port of handoff._extract_carried_anchor.
#[pyfunction]
#[pyo3(signature = (first_user_text))]
fn extract_carried_anchor(first_user_text: &str) -> String {
    trimtok_core::extract_carried_anchor_impl(first_user_text)
}

/// Port of handoff path-separator collapser.
#[pyfunction]
#[pyo3(signature = (path, sep))]
fn collapse_path_seps(path: &str, sep: &str) -> String {
    trimtok_core::collapse_path_seps_impl(path, sep)
}

/// Port of handoff._cmd_signature.
#[pyfunction]
#[pyo3(signature = (cmd))]
fn cmd_signature(cmd: &str) -> String {
    trimtok_core::cmd_signature_impl(cmd)
}

/// Port of signals.has_marker_head (Slice A3).
#[pyfunction]
#[pyo3(signature = (text))]
fn has_marker_head(text: &Bound<'_, pyo3::types::PyString>) -> bool {
    let owned = match text.to_str() {
        Ok(v) => v.to_owned(),
        Err(_) => wtf8_lossy_1to1(text, '?'),
    };
    trimtok_core::has_marker_head_impl(&owned)
}

/// Port of signals.strip_ansi (Slice A3).
#[pyfunction]
#[pyo3(signature = (text))]
fn strip_ansi(py: Python<'_>, text: &Bound<'_, pyo3::types::PyString>) -> Py<pyo3::types::PyString> {
    let Ok(s) = text.to_str() else {
        let cleaned = wtf8_lossy_1to1(text, '\u{FFFD}');
        return match trimtok_core::strip_ansi_impl(&cleaned) {
            std::borrow::Cow::Borrowed(_) => text.clone().unbind(),
            std::borrow::Cow::Owned(res) => pyo3::types::PyString::new(py, &res).unbind(),
        };
    };
    match trimtok_core::strip_ansi_impl(s) {
        std::borrow::Cow::Borrowed(_) => text.clone().unbind(),
        std::borrow::Cow::Owned(res) => pyo3::types::PyString::new(py, &res).unbind(),
    }
}

/// Port of signals.score_anchor_preservation (Slice A3).
#[pyfunction]
#[pyo3(signature = (original, candidate))]
fn score_anchor_preservation(
    original: &Bound<'_, pyo3::types::PyString>,
    candidate: &Bound<'_, pyo3::types::PyString>,
) -> f64 {
    let o = match original.to_str() {
        Ok(v) => v.to_owned(),
        Err(_) => wtf8_lossy_1to1(original, '?'),
    };
    let c = match candidate.to_str() {
        Ok(v) => v.to_owned(),
        Err(_) => wtf8_lossy_1to1(candidate, '?'),
    };
    trimtok_core::score_anchor_preservation_impl(&o, &c)
}

/// Port of signals.extract_traceback_hotspots raw scanner (Slice A3).
#[pyfunction]
#[pyo3(signature = (text))]
fn extract_traceback_hotspot_hits(text: &Bound<'_, pyo3::types::PyString>) -> Vec<(String, i64)> {
    let owned = match text.to_str() {
        Ok(v) => v.to_owned(),
        Err(_) => wtf8_lossy_1to1(text, '?'),
    };
    trimtok_core::extract_traceback_hotspot_hits_impl(&owned)
}

/// Port of core._is_progress_or_noise (Slice A3).
#[pyfunction]
#[pyo3(signature = (line))]
fn is_progress_or_noise(line: &Bound<'_, pyo3::types::PyString>) -> bool {
    let owned = match line.to_str() {
        Ok(v) => v.to_owned(),
        Err(_) => wtf8_lossy_1to1(line, '?'),
    };
    trimtok_core::is_progress_or_noise_impl(&owned)
}

/// Port of core.detect_kind text stage (Slice A3).
#[pyfunction]
#[pyo3(signature = (text))]
fn detect_kind_text(text: &Bound<'_, pyo3::types::PyString>) -> &'static str {
    let owned = match text.to_str() {
        Ok(v) => v.to_owned(),
        Err(_) => wtf8_lossy_1to1(text, '?'),
    };
    trimtok_core::detect_kind_text_impl(&owned)
}

/// Port of core._budget_for (Slice A3).
#[pyfunction]
#[pyo3(signature = (command, kind, default))]
fn core_budget_for(command: &str, kind: &str, default: i64) -> i64 {
    trimtok_core::core_budget_for_impl(command, kind, default)
}

/// Port of core._fold_fault_sigs (Slice A3).
#[pyfunction]
#[pyo3(signature = (flagged, deadline = None, min_group = 3))]
fn fold_fault_sigs(
    flagged: &Bound<'_, PyAny>,
    deadline: Option<&Bound<'_, PyAny>>,
    min_group: usize,
) -> PyResult<(Vec<(String, bool)>, i64)> {
    let flagged = py_flagged(flagged)?;
    let stash: RefCell<Option<PyErr>> = RefCell::new(None);
    let check = deadline_closure(deadline, &stash);
    let dl: Option<&dyn Fn() -> Result<(), TtError>> = if deadline.is_some() {
        Some(&check)
    } else {
        None
    };
    trimtok_core::fold_fault_sigs_impl(&flagged, dl, min_group).map_err(|e| match e {
        TtError::Deadline => deadline_err(&stash),
        other => tt_err_to_pyerr(other),
    })
}

/// Port of core._fold_wide_lines (Slice A3).
#[pyfunction]
#[pyo3(signature = (text, kind, digest, deadline = None))]
fn fold_wide_lines(
    py: Python<'_>,
    text: &Bound<'_, pyo3::types::PyString>,
    kind: &str,
    digest: &str,
    deadline: Option<&Bound<'_, PyAny>>,
) -> PyResult<(Py<pyo3::types::PyString>, i64)> {
    let owned = match text.to_str() {
        Ok(v) => v.to_owned(),
        Err(_) => wtf8_lossy_1to1(text, '?'),
    };
    let stash: RefCell<Option<PyErr>> = RefCell::new(None);
    let check = deadline_closure(deadline, &stash);
    let dl: Option<&dyn Fn() -> Result<(), TtError>> = if deadline.is_some() {
        Some(&check)
    } else {
        None
    };
    trimtok_core::fold_wide_lines_impl(&owned, kind, digest, dl)
        .map(|(s, saved)| (pyo3::types::PyString::new(py, &s).unbind(), saved))
        .map_err(|e| match e {
            TtError::Deadline => deadline_err(&stash),
            other => tt_err_to_pyerr(other),
        })
}

/// Port of core._window (Slice A3).
#[pyfunction]
#[pyo3(signature = (flagged, budget))]
fn window_lines(flagged: &Bound<'_, PyAny>, budget: usize) -> PyResult<(Vec<String>, i64)> {
    let flagged = py_flagged(flagged)?;
    Ok(trimtok_core::window_lines_impl(&flagged, budget))
}

/// Port of dedup.hygiene (Slice A3).
#[pyfunction]
#[pyo3(signature = (text))]
fn hygiene(py: Python<'_>, text: &Bound<'_, pyo3::types::PyString>) -> (Py<pyo3::types::PyString>, usize) {
    let Ok(s) = text.to_str() else {
        let cleaned = wtf8_lossy_1to1(text, '?');
        let (out, saved) = trimtok_core::hygiene_impl(&cleaned);
        return (pyo3::types::PyString::new(py, &out).unbind(), saved);
    };
    let (out, saved) = trimtok_core::hygiene_impl(s);
    if saved == 0 {
        (text.clone().unbind(), 0)
    } else {
        (pyo3::types::PyString::new(py, &out).unbind(), saved)
    }
}

/// Port of dedup._fold_intra_repeats (Slice A3).
#[pyfunction]
#[pyo3(signature = (text, deadline = None))]
fn fold_intra_repeats(
    py: Python<'_>,
    text: &Bound<'_, pyo3::types::PyString>,
    deadline: Option<&Bound<'_, PyAny>>,
) -> PyResult<(Py<pyo3::types::PyString>, usize)> {
    let owned = match text.to_str() {
        Ok(v) => v.to_owned(),
        Err(_) => wtf8_lossy_1to1(text, '?'),
    };
    let stash: RefCell<Option<PyErr>> = RefCell::new(None);
    let check = deadline_closure(deadline, &stash);
    let dl: Option<&dyn Fn() -> Result<(), TtError>> = if deadline.is_some() {
        Some(&check)
    } else {
        None
    };
    trimtok_core::fold_intra_repeats_impl(&owned, dl)
        .map(|(s, saved)| (pyo3::types::PyString::new(py, &s).unbind(), saved))
        .map_err(|e| match e {
            TtError::Deadline => deadline_err(&stash),
            other => tt_err_to_pyerr(other),
        })
}

/// Port of dedup._fold_intra_templates (Slice A3).
#[pyfunction]
#[pyo3(signature = (text, owner = None, deadline = None))]
fn fold_intra_templates(
    py: Python<'_>,
    text: &Bound<'_, pyo3::types::PyString>,
    owner: Option<String>,
    deadline: Option<&Bound<'_, PyAny>>,
) -> PyResult<(Py<pyo3::types::PyString>, i64)> {
    let owned = match text.to_str() {
        Ok(v) => v.to_owned(),
        Err(_) => wtf8_lossy_1to1(text, '?'),
    };
    let stash: RefCell<Option<PyErr>> = RefCell::new(None);
    let check = deadline_closure(deadline, &stash);
    let dl: Option<&dyn Fn() -> Result<(), TtError>> = if deadline.is_some() {
        Some(&check)
    } else {
        None
    };
    trimtok_core::fold_intra_templates_impl(&owned, owner.as_deref(), dl)
        .map(|(s, saved)| (pyo3::types::PyString::new(py, &s).unbind(), saved))
        .map_err(|e| match e {
            TtError::Deadline => deadline_err(&stash),
            other => tt_err_to_pyerr(other),
        })
}

/// Port of dedup._fold_headtail (Slice A3).
#[pyfunction]
#[pyo3(signature = (text, limit))]
fn fold_headtail(
    py: Python<'_>,
    text: &Bound<'_, pyo3::types::PyString>,
    limit: usize,
) -> (Py<pyo3::types::PyString>, usize) {
    let owned = match text.to_str() {
        Ok(v) => v.to_owned(),
        Err(_) => wtf8_lossy_1to1(text, '?'),
    };
    let (out, saved) = trimtok_core::fold_headtail_impl(&owned, limit);
    if saved == 0 {
        (text.clone().unbind(), 0)
    } else {
        (pyo3::types::PyString::new(py, &out).unbind(), saved)
    }
}

/// Port of dedup._fold_shingles (Slice A3).
#[pyfunction]
#[pyo3(signature = (lines, corpus_lines, owner = None, deadline = None))]
fn fold_shingles(
    lines: &Bound<'_, PyAny>,
    corpus_lines: &Bound<'_, PyAny>,
    owner: Option<String>,
    deadline: Option<&Bound<'_, PyAny>>,
) -> PyResult<(Vec<String>, usize)> {
    let lines = py_lines(lines)?;
    let corpus_lines = py_lines(corpus_lines)?;
    let stash: RefCell<Option<PyErr>> = RefCell::new(None);
    let check = deadline_closure(deadline, &stash);
    let dl: Option<&dyn Fn() -> Result<(), TtError>> = if deadline.is_some() {
        Some(&check)
    } else {
        None
    };
    trimtok_core::fold_shingles_impl(&lines, &corpus_lines, owner.as_deref(), dl).map_err(
        |e| match e {
            TtError::Deadline => deadline_err(&stash),
            other => tt_err_to_pyerr(other),
        },
    )
}

#[pymodule]
fn trimtok_fast(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(is_exempt, m)?)?;
    m.add_function(wrap_pyfunction!(group_directory_siblings, m)?)?;
    m.add_function(wrap_pyfunction!(prune_unified_diff, m)?)?;
    m.add_function(wrap_pyfunction!(template_scan_batch2, m)?)?;
    m.add_function(wrap_pyfunction!(normalize_batch, m)?)?;
    m.add_function(wrap_pyfunction!(fault_sig_batch, m)?)?;
    m.add_function(wrap_pyfunction!(fault_batch, m)?)?;
    m.add_function(wrap_pyfunction!(is_fault_line, m)?)?;
    m.add_function(wrap_pyfunction!(prune_python_traceback, m)?)?;
    m.add_function(wrap_pyfunction!(prune_js_traceback, m)?)?;
    m.add_function(wrap_pyfunction!(prune_traceback, m)?)?;
    m.add_function(wrap_pyfunction!(fold_sections, m)?)?;
    m.add_function(wrap_pyfunction!(fold_text_structure, m)?)?;
    m.add_function(wrap_pyfunction!(prune_test_runner, m)?)?;
    m.add_function(wrap_pyfunction!(looks_search_shaped, m)?)?;
    m.add_function(wrap_pyfunction!(group_search_hits, m)?)?;
    m.add_function(wrap_pyfunction!(looks_secret, m)?)?;
    m.add_function(wrap_pyfunction!(unwrap_numbered_lines, m)?)?;
    m.add_function(wrap_pyfunction!(fold_templates, m)?)?;
    m.add_function(wrap_pyfunction!(fold_repeats, m)?)?;
    m.add_function(wrap_pyfunction!(rewrite_argv, m)?)?;
    m.add_function(wrap_pyfunction!(try_command_filter, m)?)?;
    m.add_function(wrap_pyfunction!(find_stub_markers, m)?)?;
    m.add_function(wrap_pyfunction!(extract_dynamic, m)?)?;
    m.add_function(wrap_pyfunction!(stabilize_prompt, m)?)?;
    m.add_function(wrap_pyfunction!(classify_policy, m)?)?;
    m.add_function(wrap_pyfunction!(model_family_of, m)?)?;
    m.add_function(wrap_pyfunction!(toon_allowed_for, m)?)?;
    m.add_function(wrap_pyfunction!(level_for_pressure, m)?)?;
    m.add_function(wrap_pyfunction!(budget_for, m)?)?;
    m.add_function(wrap_pyfunction!(fold_min_lines, m)?)?;
    m.add_function(wrap_pyfunction!(split_toon_cells, m)?)?;
    m.add_function(wrap_pyfunction!(split_toon_cells_batch, m)?)?;
    m.add_function(wrap_pyfunction!(encode_toon_str_cell, m)?)?;
    m.add_function(wrap_pyfunction!(is_toon_name, m)?)?;
    m.add_function(wrap_pyfunction!(is_toon_num, m)?)?;
    m.add_function(wrap_pyfunction!(parse_toon_header, m)?)?;
    m.add_function(wrap_pyfunction!(parse_toon_prefix, m)?)?;
    m.add_function(wrap_pyfunction!(redact_secrets, m)?)?;
    m.add_function(wrap_pyfunction!(handoff_one_line, m)?)?;
    m.add_function(wrap_pyfunction!(strip_unbalanced_md, m)?)?;
    m.add_function(wrap_pyfunction!(extract_user_req, m)?)?;
    m.add_function(wrap_pyfunction!(extract_exit_code, m)?)?;
    m.add_function(wrap_pyfunction!(extract_task_id, m)?)?;
    m.add_function(wrap_pyfunction!(extract_handoff_paths, m)?)?;
    m.add_function(wrap_pyfunction!(extract_handoff_refs, m)?)?;
    m.add_function(wrap_pyfunction!(extract_constraints, m)?)?;
    m.add_function(wrap_pyfunction!(is_handoff_pass_line, m)?)?;
    m.add_function(wrap_pyfunction!(pick_handoff_error_line, m)?)?;
    m.add_function(wrap_pyfunction!(extract_decisions, m)?)?;
    m.add_function(wrap_pyfunction!(extract_edit_anchors, m)?)?;
    m.add_function(wrap_pyfunction!(extract_carried_anchor, m)?)?;
    m.add_function(wrap_pyfunction!(collapse_path_seps, m)?)?;
    m.add_function(wrap_pyfunction!(cmd_signature, m)?)?;
    m.add_function(wrap_pyfunction!(has_marker_head, m)?)?;
    m.add_function(wrap_pyfunction!(strip_ansi, m)?)?;
    m.add_function(wrap_pyfunction!(score_anchor_preservation, m)?)?;
    m.add_function(wrap_pyfunction!(extract_traceback_hotspot_hits, m)?)?;
    m.add_function(wrap_pyfunction!(is_progress_or_noise, m)?)?;
    m.add_function(wrap_pyfunction!(detect_kind_text, m)?)?;
    m.add_function(wrap_pyfunction!(core_budget_for, m)?)?;
    m.add_function(wrap_pyfunction!(fold_fault_sigs, m)?)?;
    m.add_function(wrap_pyfunction!(fold_wide_lines, m)?)?;
    m.add_function(wrap_pyfunction!(window_lines, m)?)?;
    m.add_function(wrap_pyfunction!(hygiene, m)?)?;
    m.add_function(wrap_pyfunction!(fold_intra_repeats, m)?)?;
    m.add_function(wrap_pyfunction!(fold_intra_templates, m)?)?;
    m.add_function(wrap_pyfunction!(fold_headtail, m)?)?;
    m.add_function(wrap_pyfunction!(fold_shingles, m)?)?;
    Ok(())
}
