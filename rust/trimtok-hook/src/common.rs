//! Shared primitives for `trimtok-hook`: the Rust counterpart of
//! `agy-plugin/scripts/agy_common.py` (env parsing, state dir resolution,
//! per-conversation state, advisory file lock, transcript tail scan, telemetry).
//!
//! Parity rules: every helper below mirrors the Python helper of the same name,
//! including its quirks, because `rust/hook-parity/check.py` diffs this binary
//! against the Python scripts. Deliberate differences are marked `PARITY:`.

use serde_json::{json, Map, Value};
use std::fs::{self, File, OpenOptions};
use std::io::Write;
use std::path::{Path, PathBuf};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

pub const SURFACE_DIRS: [&str; 4] = [
    "antigravity",
    "antigravity-cli",
    "antigravity-ide",
    "antigravity-acp",
];

pub const INITIAL_TAIL_BYTES: u64 = 262_144;
pub const MAX_TAIL_BYTES: u64 = 2_097_152;
pub const MAX_CONV_FILES: usize = 200;
pub const PRUNE_KEEP_CONVS: usize = 100;
#[allow(dead_code)] // mirrored from agy_common for completeness
pub const MAX_TRACKED_READS: usize = 80;
pub const MAX_TRACKED_SEARCHES: usize = 30;

// ---------------------------------------------------------------------------
// Python string / value semantics
// ---------------------------------------------------------------------------

/// Whitespace as Python's `str.strip()` sees it: Unicode White_Space plus the
/// four ASCII separators U+001C..U+001F.
pub fn is_py_space(c: char) -> bool {
    c.is_whitespace() || matches!(c, '\u{1c}' | '\u{1d}' | '\u{1e}' | '\u{1f}')
}

pub fn py_strip(s: &str) -> String {
    s.trim_matches(is_py_space).to_string()
}

/// Python truthiness of a decoded JSON value (`bool(v)`).
pub fn py_truthy(v: &Value) -> bool {
    match v {
        Value::Null => false,
        Value::Bool(b) => *b,
        Value::Number(n) => n.as_f64().map(|f| f != 0.0).unwrap_or(true),
        Value::String(s) => !s.is_empty(),
        Value::Array(a) => !a.is_empty(),
        Value::Object(o) => !o.is_empty(),
    }
}

/// Python `int(text)` for base-10 strings: optional sign, digits, single
/// underscores between digits. `None` where Python raises ValueError.
pub fn py_int_str(text: &str) -> Option<i64> {
    let t = py_strip(text);
    if t.is_empty() {
        return None;
    }
    let bytes = t.as_bytes();
    let mut i = 0usize;
    let mut neg = false;
    if bytes[0] == b'+' || bytes[0] == b'-' {
        neg = bytes[0] == b'-';
        i = 1;
    }
    let mut digits = String::new();
    let mut prev_underscore = false;
    while i < bytes.len() {
        let b = bytes[i];
        if b.is_ascii_digit() {
            digits.push(b as char);
            prev_underscore = false;
        } else if b == b'_' {
            // Python only allows a single underscore between two digits.
            if digits.is_empty()
                || prev_underscore
                || i + 1 >= bytes.len()
                || !bytes[i + 1].is_ascii_digit()
            {
                return None;
            }
            prev_underscore = true;
        } else {
            return None;
        }
        i += 1;
    }
    if digits.is_empty() {
        return None;
    }
    let mag: i128 = digits.parse::<i128>().ok()?;
    let signed = if neg { -mag } else { mag };
    i64::try_from(signed).ok()
}

/// Python `int(v or 0)` over a JSON value.
/// PARITY: Python raises on dict/list/garbage strings (the hook then fails
/// open); here those become 0 so a corrupt state file degrades instead of
/// silencing the hook. Only reachable with a hand-edited state file.
pub fn py_int_value(v: Option<&Value>) -> i64 {
    let Some(v) = v else { return 0 };
    match v {
        Value::Null => 0,
        Value::Bool(b) => {
            if *b {
                1
            } else {
                0
            }
        }
        Value::Number(n) => {
            if let Some(i) = n.as_i64() {
                i
            } else if let Some(u) = n.as_u64() {
                u as i64
            } else {
                n.as_f64().map(|f| f.trunc() as i64).unwrap_or(0)
            }
        }
        Value::String(s) => py_int_str(s).unwrap_or(0),
        _ => 0,
    }
}

/// Python `str(v or "")` for a JSON value. Scalars are exact; containers use
/// their JSON text (Python would use `repr`), which only matters for malformed
/// payloads.
pub fn py_str_or_empty(v: Option<&Value>) -> String {
    let Some(v) = v else { return String::new() };
    if !py_truthy(v) {
        return String::new();
    }
    match v {
        Value::String(s) => s.clone(),
        Value::Bool(_) => "True".to_string(),
        Value::Number(n) => n.to_string(),
        other => other.to_string(),
    }
}

/// `str(payload.get(key) or "").strip()`.
pub fn payload_str(payload: &Map<String, Value>, key: &str) -> String {
    py_strip(&py_str_or_empty(payload.get(key)))
}

/// First truthy string-ish value among `keys`, stripped (`str(a or b or ...)`).
pub fn first_truthy_strip(payload: &Map<String, Value>, keys: &[&str]) -> String {
    for k in keys {
        if let Some(v) = payload.get(*k) {
            if py_truthy(v) {
                return py_strip(&py_str_or_empty(Some(v)));
            }
        }
    }
    String::new()
}

/// `text.splitlines()` for str: splits on \n, \r\n, \r, \v, \f, U+001C..U+001E,
/// U+0085, U+2028, U+2029 (Rust's `lines()` only knows \n and \r\n).
pub fn py_splitlines(text: &str) -> Vec<String> {
    let mut out: Vec<String> = Vec::new();
    let mut cur = String::new();
    let mut chars = text.chars().peekable();
    while let Some(c) = chars.next() {
        match c {
            '\r' => {
                if chars.peek() == Some(&'\n') {
                    chars.next();
                }
                out.push(std::mem::take(&mut cur));
            }
            '\n' | '\u{0b}' | '\u{0c}' | '\u{1c}' | '\u{1d}' | '\u{1e}' | '\u{85}' | '\u{2028}'
            | '\u{2029}' => {
                out.push(std::mem::take(&mut cur));
            }
            _ => cur.push(c),
        }
    }
    if !cur.is_empty() {
        out.push(cur);
    }
    out
}

/// Python `len(str)` = number of code points.
pub fn char_len(s: &str) -> usize {
    s.chars().count()
}

// ---------------------------------------------------------------------------
// Environment
// ---------------------------------------------------------------------------

pub fn env_raw(name: &str) -> Option<String> {
    std::env::var(name).ok()
}

pub fn env_bool(name: &str, default: bool) -> bool {
    let Some(raw) = env_raw(name) else {
        return default;
    };
    let low = py_strip(&raw).to_lowercase();
    match low.as_str() {
        "1" | "true" | "yes" | "on" => true,
        "0" | "false" | "no" | "off" => false,
        _ => default,
    }
}

pub fn env_int(name: &str, default: i64, min_val: i64) -> i64 {
    let Some(raw) = env_raw(name) else {
        return default;
    };
    let t = py_strip(&raw);
    if t.is_empty() {
        return default;
    }
    match py_int_str(&t) {
        Some(v) => v.max(min_val),
        None => default,
    }
}

/// Global kill switch `TRIMTOK_AGY_DISABLE` plus an optional per-feature switch.
pub fn is_disabled(feature_env: Option<&str>) -> bool {
    if env_bool("TRIMTOK_AGY_DISABLE", false) {
        return true;
    }
    if let Some(feature) = feature_env {
        if !env_bool(feature, true) {
            return true;
        }
    }
    false
}

// ---------------------------------------------------------------------------
// Paths (ntpath / posixpath parity for the subset the hooks touch)
// ---------------------------------------------------------------------------

pub fn home_dir() -> PathBuf {
    #[cfg(windows)]
    {
        if let Some(p) = env_raw("USERPROFILE") {
            if !p.is_empty() {
                return PathBuf::from(p);
            }
        }
        if let (Some(d), Some(p)) = (env_raw("HOMEDRIVE"), env_raw("HOMEPATH")) {
            if !d.is_empty() && !p.is_empty() {
                return PathBuf::from(format!("{}{}", d, p));
            }
        }
        if let Some(p) = env_raw("HOME") {
            if !p.is_empty() {
                return PathBuf::from(p);
            }
        }
        PathBuf::from("C:\\")
    }
    #[cfg(not(windows))]
    {
        if let Some(p) = env_raw("HOME") {
            if !p.is_empty() {
                return PathBuf::from(p);
            }
        }
        PathBuf::from("/")
    }
}

/// `os.path.expanduser` for the leading `~` / `~/` / `~\` forms.
pub fn expanduser(path: &Path) -> PathBuf {
    let s = path.to_string_lossy();
    if s == "~" {
        return home_dir();
    }
    if let Some(rest) = s.strip_prefix("~/").or_else(|| s.strip_prefix("~\\")) {
        return home_dir().join(rest);
    }
    path.to_path_buf()
}

/// `os.path.join(a, b)` for the two-argument calls in the hooks.
pub fn py_join(a: &str, b: &str) -> String {
    if b.starts_with('/') || is_abs_path(b) {
        return b.to_string();
    }
    if a.is_empty() {
        return b.to_string();
    }
    #[cfg(windows)]
    {
        if a.ends_with('\\') || a.ends_with('/') {
            format!("{}{}", a, b)
        } else {
            format!("{}\\{}", a, b)
        }
    }
    #[cfg(not(windows))]
    {
        if a.ends_with('/') {
            format!("{}{}", a, b)
        } else {
            format!("{}/{}", a, b)
        }
    }
}

/// `os.path.dirname` (ntpath semantics on Windows).
pub fn py_dirname(path: &str) -> String {
    #[cfg(windows)]
    let seps: &[char] = &['\\', '/'];
    #[cfg(not(windows))]
    let seps: &[char] = &['/'];
    // Python strips trailing separators, cuts at the last separator, and keeps
    // a bare root ("/", "C:\") intact while dropping the separator elsewhere.
    let trimmed = path.trim_end_matches(|c| seps.contains(&c));
    let Some(idx) = trimmed.rfind(|c| seps.contains(&c)) else {
        return String::new();
    };
    let head = &trimmed[..=idx];
    let bare_root = head.chars().all(|c| seps.contains(&c))
        || (head.len() == 3
            && head.as_bytes()[1] == b':'
            && seps.contains(&head.chars().nth(2).unwrap()));
    if bare_root {
        head.to_string()
    } else {
        head.trim_end_matches(|c| seps.contains(&c)).to_string()
    }
}

/// `os.path.basename` (ntpath: both separators count, no trailing strip).
pub fn py_basename(path: &str) -> String {
    #[cfg(windows)]
    let seps: &[char] = &['\\', '/'];
    #[cfg(not(windows))]
    let seps: &[char] = &['/'];
    match path.rfind(|c| seps.contains(&c)) {
        Some(idx) => path[idx + 1..].to_string(),
        None => path.to_string(),
    }
}

#[cfg(windows)]
pub fn is_abs_path(path: &str) -> bool {
    // Python 3.13+ ntpath.isabs: UNC ("\\server\share") or drive + root
    // ("C:\" / "C:/"). A bare leading separator is NOT absolute.
    let b = path.as_bytes();
    if b.len() >= 2 && ((b[0] == b'\\' && b[1] == b'\\') || (b[0] == b'/' && b[1] == b'/')) {
        return true;
    }
    b.len() >= 3 && b[0].is_ascii_alphabetic() && b[1] == b':' && (b[2] == b'\\' || b[2] == b'/')
}

#[cfg(not(windows))]
pub fn is_abs_path(path: &str) -> bool {
    path.starts_with('/')
}

#[cfg(windows)]
fn normpath_win(path: &str) -> String {
    let p = path.replace('/', "\\");
    let bytes = p.as_bytes();
    // Root: UNC, drive-absolute, drive-relative, bare separator, or nothing.
    let (root, rest): (String, &str) = if let Some(body) = p.strip_prefix("\\\\") {
        let mut it = body.splitn(3, '\\');
        let server = it.next().unwrap_or("");
        let share = it.next().unwrap_or("");
        let rest = it.next().unwrap_or("");
        let root = if share.is_empty() {
            format!("\\\\{}", server)
        } else {
            format!("\\\\{}\\{}", server, share)
        };
        (root, rest)
    } else if bytes.len() >= 3
        && bytes[0].is_ascii_alphabetic()
        && bytes[1] == b':'
        && bytes[2] == b'\\'
    {
        (format!("{}:\\", &p[..1]), &p[3..])
    } else if bytes.len() >= 2 && bytes[0].is_ascii_alphabetic() && bytes[1] == b':' {
        (p[..2].to_string(), &p[2..])
    } else if p.starts_with('\\') {
        ("\\".to_string(), &p[1..])
    } else {
        (String::new(), p.as_str())
    };
    let has_root = !root.is_empty() && root != "C:" && !(root.len() == 2 && root.ends_with(':'));
    let mut stack: Vec<&str> = Vec::new();
    for part in rest.split('\\') {
        match part {
            "" | "." => continue,
            ".." => {
                if let Some(last) = stack.last() {
                    if *last != ".." {
                        stack.pop();
                        continue;
                    }
                }
                if !has_root {
                    stack.push("..");
                }
            }
            other => stack.push(other),
        }
    }
    let joined = stack.join("\\");
    let mut out = String::new();
    out.push_str(&root);
    if !joined.is_empty() {
        if root.ends_with('\\') || root.is_empty() || (root.len() == 2 && root.ends_with(':')) {
            out.push_str(&joined);
        } else {
            out.push('\\');
            out.push_str(&joined);
        }
    }
    if out.is_empty() {
        return ".".to_string();
    }
    out
}

/// `os.path.abspath` (Windows ntpath rules, Python 3.13+).
#[cfg(windows)]
pub fn py_abspath(path: &str) -> String {
    if is_abs_path(path) {
        return normpath_win(path);
    }
    let cwd = std::env::current_dir()
        .map(|d| d.to_string_lossy().into_owned())
        .unwrap_or_default();
    let p = path.replace('/', "\\");
    let b = p.as_bytes();
    if p.starts_with('\\') {
        // Root-relative on the current drive ("\x" -> "C:\x").
        let drive = if cwd.len() >= 2 && cwd.as_bytes()[1] == b':' {
            &cwd[..2]
        } else {
            ""
        };
        return normpath_win(&format!("{}{}", drive, p));
    }
    if b.len() >= 2 && b[0].is_ascii_alphabetic() && b[1] == b':' {
        let same_drive = !cwd.is_empty() && cwd.as_bytes()[0].eq_ignore_ascii_case(&b[0]);
        if !same_drive {
            return normpath_win(&p);
        }
        let tail = &p[2..];
        let tail = tail.trim_start_matches('\\');
        return normpath_win(&format!("{}\\{}", cwd, tail));
    }
    normpath_win(&format!("{}\\{}", cwd, p))
}

#[cfg(not(windows))]
pub fn py_abspath(path: &str) -> String {
    if path.starts_with('/') {
        return normpath_unix(path);
    }
    let cwd = std::env::current_dir()
        .map(|d| d.to_string_lossy().into_owned())
        .unwrap_or_default();
    normpath_unix(&format!("{}/{}", cwd, path))
}

#[cfg(not(windows))]
fn normpath_unix(path: &str) -> String {
    let mut stack: Vec<&str> = Vec::new();
    for part in path.split('/') {
        match part {
            "" | "." => continue,
            ".." => {
                if let Some(last) = stack.last() {
                    if *last != ".." {
                        stack.pop();
                        continue;
                    }
                }
                stack.push("..");
            }
            other => stack.push(other),
        }
    }
    if path.starts_with('/') {
        format!("/{}", stack.join("/"))
    } else if stack.is_empty() {
        ".".to_string()
    } else {
        stack.join("/")
    }
}

/// `os.path.normcase` (Windows: `/` -> `\` and lowercase).
pub fn normcase(path: &str) -> String {
    #[cfg(windows)]
    {
        path.replace('/', "\\").to_lowercase()
    }
    #[cfg(not(windows))]
    {
        path.to_string()
    }
}

/// `os.path.normcase(os.path.abspath(path))`.
pub fn normcase_abspath(path: &str) -> String {
    normcase(&py_abspath(path))
}

/// String form of a Path as Python's `str(WindowsPath)` prints it: backslashes
/// on Windows (Python normalises `/` to `\`), unchanged elsewhere.
pub fn path_str(path: &Path) -> String {
    let s = path.to_string_lossy().into_owned();
    #[cfg(windows)]
    {
        s.replace('/', "\\")
    }
    #[cfg(not(windows))]
    {
        s
    }
}

/// `tempfile.gettempdir()`: first usable of TMPDIR, TEMP, TMP, then the
/// platform default.
pub fn temp_dir() -> PathBuf {
    for name in ["TMPDIR", "TEMP", "TMP"] {
        if let Some(v) = env_raw(name) {
            if !v.is_empty() {
                let p = PathBuf::from(&v);
                if p.is_dir() {
                    return p;
                }
            }
        }
    }
    #[cfg(windows)]
    {
        for cand in ["C:\\TEMP", "C:\\TMP", "\\"] {
            let p = PathBuf::from(cand);
            if p.is_dir() {
                return p;
            }
        }
        PathBuf::from("C:\\Windows\\Temp")
    }
    #[cfg(not(windows))]
    {
        for cand in ["/tmp", "/var/tmp", "/usr/tmp"] {
            let p = PathBuf::from(cand);
            if p.is_dir() {
                return p;
            }
        }
        PathBuf::from("/tmp")
    }
}

pub fn gemini_root() -> PathBuf {
    let override_ = env_raw("TRIMTOK_GEMINI_ROOT")
        .filter(|s| !s.is_empty())
        .or_else(|| env_raw("GEMINI_HOME").filter(|s| !s.is_empty()));
    if let Some(o) = override_ {
        let t = py_strip(&o);
        if !t.is_empty() {
            return expanduser(Path::new(&t));
        }
    }
    home_dir().join(".gemini")
}

pub fn is_writable_dir(path: &Path) -> bool {
    if fs::create_dir_all(path).is_err() {
        return false;
    }
    let probe = path.join(format!(".tt_probe_{}", std::process::id()));
    let ok = fs::write(&probe, b"").is_ok();
    let _ = fs::remove_file(&probe);
    ok
}

/// Trimtok's one data directory: `~/.trimtok` (created on demand).
pub fn resolve_ccr_dir() -> PathBuf {
    let target = home_dir().join(".trimtok");
    let _ = is_writable_dir(&target);
    target
}

/// Writable directory for per-conversation AGY guard state.
/// Order: TRIMTOK_AGY_STATE_DIR -> PLUGIN_DATA/trimtok-agy-state ->
/// ~/.trimtok/agy_state -> <tempdir>/trimtok-agy-state.
pub fn state_cache_dir() -> PathBuf {
    if let Some(o) = env_raw("TRIMTOK_AGY_STATE_DIR") {
        let t = py_strip(&o);
        if !t.is_empty() {
            let d = expanduser(Path::new(&t));
            if is_writable_dir(&d) {
                return d;
            }
        }
    }
    if let Some(b) = env_raw("PLUGIN_DATA") {
        let t = py_strip(&b);
        if !t.is_empty() {
            let d = Path::new(&t).join("trimtok-agy-state");
            if is_writable_dir(&d) {
                return d;
            }
        }
    }
    let d = resolve_ccr_dir().join("agy_state");
    if is_writable_dir(&d) {
        return d;
    }
    let fb = temp_dir().join("trimtok-agy-state");
    let _ = is_writable_dir(&fb);
    fb
}

// ---------------------------------------------------------------------------
// SHA-256 (std-only; conv_state_path hashes the conversation id)
// ---------------------------------------------------------------------------

const K256: [u32; 64] = [
    0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
    0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
    0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
    0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
    0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
    0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
    0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
    0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
];

pub fn sha256_hex(data: &[u8]) -> String {
    let mut h: [u32; 8] = [
        0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c, 0x1f83d9ab,
        0x5be0cd19,
    ];
    let mut msg = data.to_vec();
    let bit_len = (data.len() as u64).wrapping_mul(8);
    msg.push(0x80);
    while msg.len() % 64 != 56 {
        msg.push(0);
    }
    msg.extend_from_slice(&bit_len.to_be_bytes());
    for chunk in msg.chunks(64) {
        let mut w = [0u32; 64];
        for (i, word) in chunk.chunks(4).enumerate() {
            w[i] = u32::from_be_bytes([word[0], word[1], word[2], word[3]]);
        }
        for i in 16..64 {
            let s0 = w[i - 15].rotate_right(7) ^ w[i - 15].rotate_right(18) ^ (w[i - 15] >> 3);
            let s1 = w[i - 2].rotate_right(17) ^ w[i - 2].rotate_right(19) ^ (w[i - 2] >> 10);
            w[i] = w[i - 16]
                .wrapping_add(s0)
                .wrapping_add(w[i - 7])
                .wrapping_add(s1);
        }
        let (mut a, mut b, mut c, mut d, mut e, mut f, mut g, mut hh) =
            (h[0], h[1], h[2], h[3], h[4], h[5], h[6], h[7]);
        for i in 0..64 {
            let s1 = e.rotate_right(6) ^ e.rotate_right(11) ^ e.rotate_right(25);
            let ch = (e & f) ^ ((!e) & g);
            let t1 = hh
                .wrapping_add(s1)
                .wrapping_add(ch)
                .wrapping_add(K256[i])
                .wrapping_add(w[i]);
            let s0 = a.rotate_right(2) ^ a.rotate_right(13) ^ a.rotate_right(22);
            let maj = (a & b) ^ (a & c) ^ (b & c);
            let t2 = s0.wrapping_add(maj);
            hh = g;
            g = f;
            f = e;
            e = d.wrapping_add(t1);
            d = c;
            c = b;
            b = a;
            a = t1.wrapping_add(t2);
        }
        h[0] = h[0].wrapping_add(a);
        h[1] = h[1].wrapping_add(b);
        h[2] = h[2].wrapping_add(c);
        h[3] = h[3].wrapping_add(d);
        h[4] = h[4].wrapping_add(e);
        h[5] = h[5].wrapping_add(f);
        h[6] = h[6].wrapping_add(g);
        h[7] = h[7].wrapping_add(hh);
    }
    let mut out = String::with_capacity(64);
    for word in h {
        out.push_str(&format!("{:08x}", word));
    }
    out
}

// ---------------------------------------------------------------------------
// Output, version, telemetry
// ---------------------------------------------------------------------------

/// One JSON line + "\n" on stdout, flushed (`emit_json`).
pub fn emit_json(payload: &Value) {
    let line = serde_json::to_string(payload).unwrap_or_else(|_| "{}".to_string());
    let mut out = std::io::stdout().lock();
    let _ = out.write_all(line.as_bytes());
    let _ = out.write_all(b"\n");
    let _ = out.flush();
}

/// `<plugin>/plugin.json` version, "0.0.0" on any failure. The binary lives at
/// `agy-plugin/bin/trimtok-hook(.exe)`, so the plugin dir is the exe's parent's
/// parent — the same directory `agy_common.plugin_version` reads via
/// `Path(__file__).resolve().parents[1]`.
pub fn plugin_version() -> String {
    let Ok(exe) = std::env::current_exe() else {
        return "0.0.0".to_string();
    };
    let Some(plugin_dir) = exe.parent().and_then(|p| p.parent()) else {
        return "0.0.0".to_string();
    };
    let Ok(text) = fs::read_to_string(plugin_dir.join("plugin.json")) else {
        return "0.0.0".to_string();
    };
    let Ok(meta) = serde_json::from_str::<Value>(&text) else {
        return "0.0.0".to_string();
    };
    match meta.get("version") {
        Some(v) if py_truthy(v) => py_str_or_empty(Some(v)),
        _ => "0.0.0".to_string(),
    }
}

pub struct AgyEvent<'a> {
    pub hook: &'a str,
    pub cmd: &'a str,
    pub gate: &'a str,
    pub before: i64,
    pub after: i64,
    pub ms: f64,
    pub kind: Option<&'a str>,
    pub shape: &'a str,
    pub reason: Option<&'a str>,
}

/// Append one JSONL telemetry row to `~/.trimtok/usage.jsonl` (errors ignored).
pub fn log_agy_event(ev: &AgyEvent) {
    let data_dir = resolve_ccr_dir();
    let ms_rounded = (ev.ms * 100.0).round() / 100.0;
    let mut row = Map::new();
    row.insert("hook".into(), json!(ev.hook));
    row.insert("surface".into(), json!("agy-hook"));
    row.insert("cmd".into(), json!(ev.cmd));
    row.insert(
        "kind".into(),
        match ev.kind {
            Some(k) => json!(k),
            None => Value::Null,
        },
    );
    row.insert("shape".into(), json!(ev.shape));
    row.insert("gate".into(), json!(ev.gate));
    row.insert("before".into(), json!(ev.before));
    row.insert("after".into(), json!(ev.after));
    row.insert("saved".into(), json!((ev.before - ev.after).max(0)));
    row.insert("hash".into(), json!(""));
    row.insert(
        "reason".into(),
        match ev.reason {
            Some(r) => json!(r),
            None => Value::Null,
        },
    );
    row.insert("ms".into(), json!(ms_rounded));
    row.insert("ts".into(), json!(unix_secs()));
    row.insert("version".into(), json!(plugin_version()));
    let line = format!("{}\n", Value::Object(row));
    if let Ok(mut fh) = OpenOptions::new()
        .create(true)
        .append(true)
        .open(data_dir.join("usage.jsonl"))
    {
        let _ = fh.write_all(line.as_bytes());
    }
}

pub fn unix_secs() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs() as i64)
        .unwrap_or(0)
}

// ---------------------------------------------------------------------------
// Locking and atomic state writes
// ---------------------------------------------------------------------------

/// Advisory file lock with a bounded wait that fails open on contention,
/// mirroring `agy_common.FileLock` (0.25 s timeout, 10 ms retry, no lock on
/// timeout). std's `File::try_lock` uses LockFileEx on Windows and flock on
/// POSIX, so two hooks racing on the same conversation file serialise.
pub struct FileLock {
    file: Option<File>,
    locked: bool,
}

impl FileLock {
    pub fn acquire(lock_path: &Path) -> FileLock {
        let mut lock = FileLock {
            file: None,
            locked: false,
        };
        let Some(parent) = lock_path.parent() else {
            return lock;
        };
        if !parent.as_os_str().is_empty() {
            let _ = fs::create_dir_all(parent);
        }
        let Ok(mut fh) = OpenOptions::new()
            .read(true)
            .append(true)
            .create(true)
            .open(lock_path)
        else {
            return lock;
        };
        // Python writes a byte so Windows byte-range locking has something to
        // hold; std locks the whole file, but keep the file non-empty anyway.
        #[cfg(windows)]
        {
            if fh.metadata().map(|m| m.len() == 0).unwrap_or(false) {
                let _ = fh.write_all(b"0");
                let _ = fh.flush();
            }
        }
        let deadline = Instant::now() + Duration::from_millis(250);
        loop {
            match fh.try_lock() {
                Ok(()) => {
                    lock.locked = true;
                    break;
                }
                Err(fs::TryLockError::WouldBlock) => {
                    if Instant::now() >= deadline {
                        break;
                    }
                    std::thread::sleep(Duration::from_millis(10));
                }
                Err(fs::TryLockError::Error(_)) => break,
            }
        }
        lock.file = Some(fh);
        lock
    }
}

impl Drop for FileLock {
    fn drop(&mut self) {
        if let Some(fh) = self.file.take() {
            if self.locked {
                let _ = fh.unlock();
            }
        }
    }
}

pub fn atomic_write_json(path: &Path, data: &Value) {
    if let Some(parent) = path.parent() {
        let _ = fs::create_dir_all(parent);
    }
    let ns = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    let tmp = path.with_extension(format!("{}.{}.tmp", std::process::id(), ns));
    let text = serde_json::to_string(data).unwrap_or_else(|_| "{}".to_string());
    if fs::write(&tmp, text.as_bytes()).is_ok() {
        let mut renamed = false;
        for attempt in 0..5 {
            if fs::rename(&tmp, path).is_ok() {
                renamed = true;
                break;
            }
            if attempt < 4 {
                std::thread::sleep(Duration::from_millis(20));
            }
        }
        if !renamed {
            let _ = fs::remove_file(&tmp);
        }
    } else {
        let _ = fs::remove_file(&tmp);
    }
}

pub fn load_json_dict(path: &Path) -> Value {
    match fs::read_to_string(path) {
        Ok(text) => match serde_json::from_str::<Value>(&text) {
            Ok(v) if v.is_object() => v,
            _ => json!({}),
        },
        Err(_) => json!({}),
    }
}

// ---------------------------------------------------------------------------
// Per-conversation state
// ---------------------------------------------------------------------------

pub fn conv_state_path(conv_id: &str) -> PathBuf {
    let digest = sha256_hex(conv_id.as_bytes());
    state_cache_dir().join(format!("conv_{}.json", &digest[..16]))
}

/// Normalise a raw state object to the fixed seven-key shape (unknown keys are
/// dropped, exactly like `parse_conv_state`).
pub fn parse_conv_state(raw: &Value) -> Map<String, Value> {
    let empty = Map::new();
    let obj = raw.as_object().unwrap_or(&empty);
    let reads = obj
        .get("seen_reads")
        .filter(|v| v.is_object())
        .cloned()
        .unwrap_or_else(|| json!({}));
    let searches = obj
        .get("seen_searches")
        .filter(|v| v.is_object())
        .cloned()
        .unwrap_or_else(|| json!({}));
    let mut m = Map::new();
    m.insert(
        "threshold".into(),
        json!(py_int_value(obj.get("threshold"))),
    );
    m.insert(
        "last_idle_ts".into(),
        json!(py_str_or_empty(obj.get("last_idle_ts"))),
    );
    m.insert(
        "last_prewarn_ts".into(),
        json!(py_str_or_empty(obj.get("last_prewarn_ts"))),
    );
    m.insert("last_ctx".into(), json!(py_int_value(obj.get("last_ctx"))));
    m.insert("step_seq".into(), json!(py_int_value(obj.get("step_seq"))));
    m.insert("seen_reads".into(), reads);
    m.insert("seen_searches".into(), searches);
    m
}

/// `resolve_step_index`: use payload stepIdx when it is a real integer, else
/// advance the per-conversation fallback counter.
pub fn resolve_step_index(state: &mut Map<String, Value>, raw_step: Option<&Value>) -> i64 {
    let current = state
        .get("step_seq")
        .map(|v| py_int_value(Some(v)))
        .unwrap_or(0);
    let as_int = raw_step.and_then(|v| match v {
        Value::Number(n) => n.as_i64(),
        _ => None,
    });
    if let Some(step) = as_int {
        if step > current {
            state.insert("step_seq".into(), json!(step));
        }
        return step;
    }
    let nxt = current + 1;
    state.insert("step_seq".into(), json!(nxt));
    nxt
}

pub fn safe_mtime(path: &Path) -> f64 {
    fs::metadata(path)
        .and_then(|m| m.modified())
        .ok()
        .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

pub fn prune_old_convs(cache_dir: &Path) {
    let Ok(rd) = fs::read_dir(cache_dir) else {
        return;
    };
    let mut files: Vec<PathBuf> = Vec::new();
    for entry in rd.flatten() {
        let name = entry.file_name().to_string_lossy().into_owned();
        if name.starts_with("conv_") && name.ends_with(".json") {
            files.push(entry.path());
        }
    }
    if files.len() < MAX_CONV_FILES {
        return;
    }
    files.sort_by(|a, b| {
        safe_mtime(a)
            .partial_cmp(&safe_mtime(b))
            .unwrap_or(std::cmp::Ordering::Equal)
            .then_with(|| a.to_string_lossy().cmp(&b.to_string_lossy()))
    });
    let keep_from = files.len() - PRUNE_KEEP_CONVS;
    for old in &files[..keep_from] {
        let _ = fs::remove_file(old);
        let lock = old.with_file_name(format!(
            "{}.lock",
            old.file_name().unwrap_or_default().to_string_lossy()
        ));
        let _ = fs::remove_file(lock);
    }
}

pub fn save_conv_state(path: &Path, conv_state: &Map<String, Value>) {
    let is_new = !path.exists();
    atomic_write_json(path, &Value::Object(conv_state.clone()));
    if is_new {
        if let Some(parent) = path.parent() {
            prune_old_convs(parent);
        }
    }
}

/// Reset thresholds and read/search caches when context drops sharply after
/// `/compact`.
pub fn check_and_rearm_compaction(
    conv_state: &mut Map<String, Value>,
    ctx_tokens: i64,
    thresholds: &[i64],
) -> bool {
    if ctx_tokens <= 0 {
        return false;
    }
    let last_notified = conv_state
        .get("threshold")
        .map(|v| py_int_value(Some(v)))
        .unwrap_or(0);
    let prev_ctx = conv_state
        .get("last_ctx")
        .map(|v| py_int_value(Some(v)))
        .unwrap_or(0);
    let compacted = (last_notified > 0 && ctx_tokens < (last_notified as f64 * 0.70) as i64)
        || (prev_ctx >= 60_000 && ctx_tokens < (prev_ctx as f64 * 0.65) as i64);
    if !compacted {
        return false;
    }
    let mut new_floor = 0i64;
    for t in thresholds {
        if ctx_tokens >= *t {
            new_floor = *t;
        }
    }
    conv_state.insert("threshold".into(), json!(new_floor));
    conv_state.insert("seen_reads".into(), json!({}));
    conv_state.insert("seen_searches".into(), json!({}));
    true
}

// ---------------------------------------------------------------------------
// Transcript scanning
// ---------------------------------------------------------------------------

fn glob_chunks_best(log_dir: &str, sub: &str) -> Option<String> {
    let dir = Path::new(log_dir).join("chunks").join(sub);
    let rd = fs::read_dir(&dir).ok()?;
    let mut hits: Vec<(f64, String)> = Vec::new();
    for entry in rd.flatten() {
        let name = entry.file_name().to_string_lossy().into_owned();
        if name.starts_with('.') {
            continue; // Python glob("*") skips hidden files
        }
        let matches = if cfg!(windows) {
            name.to_lowercase().ends_with(".jsonl")
        } else {
            name.ends_with(".jsonl")
        };
        if !matches {
            continue;
        }
        let path = entry.path();
        hits.push((safe_mtime(&path), path_str(&path)));
    }
    hits.sort_by(|a, b| {
        b.0.partial_cmp(&a.0)
            .unwrap_or(std::cmp::Ordering::Equal)
            .then_with(|| b.1.cmp(&a.1))
    });
    hits.into_iter().next().map(|(_, p)| p)
}

/// Ordered existing, non-empty transcript JSONL files including rotated chunks.
pub fn resolve_transcript_candidates(transcript_path: &str, conv_id: &str) -> Vec<String> {
    let mut candidates: Vec<String> = Vec::new();
    if !transcript_path.is_empty() {
        let log_dir = py_dirname(transcript_path);
        candidates.push(py_join(&log_dir, "transcript_full.jsonl"));
        candidates.push(transcript_path.to_string());
        for sub in ["transcript_full", "transcript"] {
            if let Some(best) = glob_chunks_best(&log_dir, sub) {
                candidates.push(best);
            }
        }
    } else if !conv_id.is_empty() {
        let root = gemini_root();
        for surf in SURFACE_DIRS {
            let log_dir = root
                .join(surf)
                .join("brain")
                .join(conv_id)
                .join(".system_generated")
                .join("logs");
            if log_dir.is_dir() {
                let log_dir_s = path_str(&log_dir);
                candidates.push(py_join(&log_dir_s, "transcript_full.jsonl"));
                candidates.push(py_join(&log_dir_s, "transcript.jsonl"));
                for sub in ["transcript_full", "transcript"] {
                    if let Some(best) = glob_chunks_best(&log_dir_s, sub) {
                        candidates.push(best);
                    }
                }
                break;
            }
        }
    }

    let mut seen: Vec<String> = Vec::new();
    let mut existing: Vec<(f64, String)> = Vec::new();
    for p in candidates {
        if p.is_empty() {
            continue;
        }
        let norm = normcase_abspath(&p);
        if seen.contains(&norm) {
            continue;
        }
        seen.push(norm);
        let path = Path::new(&p);
        if path.is_file() && fs::metadata(path).map(|m| m.len() > 0).unwrap_or(false) {
            existing.push((safe_mtime(path), p));
        }
    }
    existing.sort_by(|a, b| b.0.partial_cmp(&a.0).unwrap_or(std::cmp::Ordering::Equal));
    existing.into_iter().map(|(_, p)| p).collect()
}

/// Tail-read the transcript JSONL (256 KB, doubling to 2 MB) for the newest
/// `(ctx_tokens, model, created_at)` row.
pub fn read_latest_context_tokens(transcript_path: &str, conv_id: &str) -> (i64, String, String) {
    for target in resolve_transcript_candidates(transcript_path, conv_id) {
        let Ok(mut fh) = File::open(&target) else {
            continue;
        };
        use std::io::{Read, Seek, SeekFrom};
        let Ok(size) = fh.seek(SeekFrom::End(0)) else {
            continue;
        };
        let mut window: u64 = INITIAL_TAIL_BYTES;
        loop {
            let start = size.saturating_sub(window);
            if fh.seek(SeekFrom::Start(start)).is_err() {
                break;
            }
            let want = std::cmp::min(window, size - start) as usize;
            let mut buf = vec![0u8; want];
            if fh.read_exact(&mut buf).is_err() {
                break;
            }
            let chunk = String::from_utf8_lossy(&buf).into_owned();
            let mut lines = py_splitlines(&chunk);
            lines.reverse();
            for line in lines {
                let line = py_strip(&line);
                if line.is_empty()
                    || (!line.contains("input_tokens") && !line.contains("cache_read_tokens"))
                {
                    continue;
                }
                let Ok(entry) = serde_json::from_str::<Value>(&line) else {
                    continue;
                };
                let Some(obj) = entry.as_object() else {
                    continue;
                };
                if !obj.contains_key("input_tokens") && !obj.contains_key("cache_read_tokens") {
                    continue;
                }
                // int(entry.get(k) or 0) raises on garbage -> skip the row.
                let parse_tok = |key: &str| -> Option<i64> {
                    match obj.get(key) {
                        None | Some(Value::Null) => Some(0),
                        Some(Value::Bool(b)) => Some(if *b { 1 } else { 0 }),
                        Some(Value::Number(n)) => Some(
                            n.as_i64()
                                .or_else(|| n.as_u64().map(|u| u as i64))
                                .unwrap_or_else(|| {
                                    n.as_f64().map(|f| f.trunc() as i64).unwrap_or(0)
                                }),
                        ),
                        Some(Value::String(s)) => py_int_str(s),
                        Some(_) => None,
                    }
                };
                let Some(in_tok) = parse_tok("input_tokens") else {
                    continue;
                };
                let Some(cache_tok) = parse_tok("cache_read_tokens") else {
                    continue;
                };
                return (
                    in_tok + cache_tok,
                    py_str_or_empty(obj.get("model")),
                    py_str_or_empty(obj.get("created_at")),
                );
            }
            if start == 0 || window >= MAX_TAIL_BYTES {
                break;
            }
            window = std::cmp::min(window * 2, MAX_TAIL_BYTES);
        }
    }
    (0, String::new(), String::new())
}

// ---------------------------------------------------------------------------
// Tool-path helpers
// ---------------------------------------------------------------------------

/// Resolve a relative tool file path against payload cwd / workspace roots.
pub fn resolve_tool_path(raw_path: &str, payload: &Map<String, Value>) -> String {
    if raw_path.is_empty() {
        return String::new();
    }
    if is_abs_path(raw_path) || Path::new(raw_path).exists() {
        return raw_path.to_string();
    }
    let mut bases: Vec<String> = Vec::new();
    for key in ["cwd", "workspaceRoot", "workspace_root"] {
        if let Some(v) = payload.get(key) {
            if let Some(s) = v.as_str() {
                let t = py_strip(s);
                if !t.is_empty() {
                    bases.push(t);
                }
            }
        }
    }
    match payload.get("workspacePaths") {
        Some(Value::Array(items)) => {
            for p in items {
                if let Some(s) = p.as_str() {
                    let t = py_strip(s);
                    if !t.is_empty() {
                        bases.push(t);
                    }
                }
            }
        }
        Some(Value::String(s)) => {
            let t = py_strip(s);
            if !t.is_empty() {
                bases.push(t);
            }
        }
        _ => {}
    }
    if let Some(pwd) = env_raw("PWD") {
        let t = py_strip(&pwd);
        if !t.is_empty() {
            bases.push(t);
        }
    }
    for base in bases {
        let cand = py_join(&base, raw_path);
        if Path::new(&cand).exists() {
            return cand;
        }
    }
    raw_path.to_string()
}

/// Drop cached read slices and warning markers for norm_path after a write.
pub fn invalidate_file_reads(seen: &mut Map<String, Value>, norm_path: &str) -> bool {
    let prefixes = [
        format!("{}|", norm_path),
        format!("single_line:{}|", norm_path),
        format!("subwarn:{}|", norm_path),
        format!("skel:{}", norm_path),
    ];
    let noise_key = format!("noise:{}", norm_path);
    let to_drop: Vec<String> = seen
        .keys()
        .filter(|k| **k == noise_key || prefixes.iter().any(|p| k.starts_with(p.as_str())))
        .cloned()
        .collect();
    for k in &to_drop {
        seen.remove(k);
    }
    !to_drop.is_empty()
}

// ---------------------------------------------------------------------------
// ISO-8601 idle time
// ---------------------------------------------------------------------------

/// Days since 1970-01-01 for a proleptic Gregorian date (Howard Hinnant).
fn days_from_civil(y: i64, m: i64, d: i64) -> i64 {
    let y = if m <= 2 { y - 1 } else { y };
    let era = if y >= 0 { y } else { y - 399 } / 400;
    let yoe = y - era * 400;
    let mp = (m + 9) % 12;
    let doy = (153 * mp + 2) / 5 + d - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    era * 146_097 + doe - 719_468
}

fn parse_iso_utc(created_at: &str) -> Option<f64> {
    let s = created_at.trim();
    let s = s.replace(['Z', 'z'], "+00:00");
    let bytes = s.as_bytes();
    if bytes.len() < 10 {
        return None;
    }
    // Date part: YYYY-MM-DD
    let date = &s[..10];
    let mut dparts = date.split('-');
    let y: i64 = dparts.next()?.parse().ok()?;
    let mo: i64 = dparts.next()?.parse().ok()?;
    let d: i64 = dparts.next()?.parse().ok()?;
    if !(1..=12).contains(&mo) || !(1..=31).contains(&d) {
        return None;
    }
    let mut secs = days_from_civil(y, mo, d) as f64 * 86_400.0;
    let rest = &s[10..];
    let rest = rest.trim_start();
    let rest = rest
        .strip_prefix('T')
        .or_else(|| rest.strip_prefix('t'))
        .unwrap_or(rest);
    // A bare date is a naive datetime in Python (tzinfo None) -> 0.0.
    if rest.is_empty() || !(rest.as_bytes()[0].is_ascii_digit()) {
        return None;
    }
    let (time_part, tz_part) = match rest.find(['+', '-']) {
        Some(idx) => (&rest[..idx], &rest[idx..]),
        None => (rest, ""),
    };
    let mut tparts = time_part.split(':');
    let hh: i64 = tparts.next()?.parse().ok()?;
    let mm: i64 = tparts.next().unwrap_or("0").parse().ok()?;
    let sec_str = tparts.next().unwrap_or("0");
    let (ss_str, frac_str) = match sec_str.find('.') {
        Some(idx) => (&sec_str[..idx], &sec_str[idx + 1..]),
        None => (sec_str, ""),
    };
    let ss: i64 = ss_str.parse().ok()?;
    if !(0..=23).contains(&hh) || !(0..=59).contains(&mm) || !(0..=61).contains(&ss) {
        return None;
    }
    let mut frac = 0.0f64;
    if !frac_str.is_empty() {
        let digits: String = frac_str
            .chars()
            .take_while(|c| c.is_ascii_digit())
            .collect();
        if digits.is_empty() {
            return None;
        }
        frac = format!("0.{}", digits).parse::<f64>().ok()?;
    }
    secs += (hh * 3600 + mm * 60 + ss) as f64 + frac;
    // Timezone offset is mandatory for a non-zero result (Python returns 0.0
    // for naive datetimes).
    if tz_part.is_empty() {
        return None;
    }
    let sign = if tz_part.starts_with('-') { -1.0 } else { 1.0 };
    let tz = &tz_part[1..];
    let tz = tz.replace(':', "");
    if tz.is_empty() || !tz.chars().all(|c| c.is_ascii_digit()) {
        return None;
    }
    let (th, tm) = if tz.len() >= 4 {
        (tz[..2].parse::<i64>().ok()?, tz[2..4].parse::<i64>().ok()?)
    } else if tz.len() >= 2 {
        (tz[..2].parse::<i64>().ok()?, 0)
    } else {
        return None;
    };
    if th > 23 || tm > 59 {
        return None;
    }
    secs -= sign * (th * 3600 + tm * 60) as f64;
    Some(secs)
}

/// Elapsed UTC seconds since an ISO-8601 `created_at`; 0.0 when absent, naive
/// or unparseable.
pub fn idle_seconds_since(created_at: &str) -> f64 {
    if created_at.is_empty() {
        return 0.0;
    }
    let Some(ts) = parse_iso_utc(created_at) else {
        return 0.0;
    };
    let now = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0);
    (now - ts).max(0.0)
}
