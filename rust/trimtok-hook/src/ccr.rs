//! Native SQLite WAL CCR writer (`ccr.rs`) — wire-compatible with `trimtok/ccr.py`.
//!
//! Shares `~/.trimtok/trimtok_ccr_v2.sqlite3` with Python `FastCCRStore`:
//! - Tables: `chunks`, `chunks_fts` (FTS5), `meta` (`alias_seq`)
//! - Aliases: `#c<base62(alias_seq)>`
//! - Payload framing: raw UTF-8 TEXT when `< 1500` bytes, else `b"zlib:" + zlib(level=6)` BLOB
//! - FTS5 text cap: 16,384 Unicode chars (head 8,192 / signal lines 4,096 / tail 4,096)
//! - Retention: TTL = 168h, max_entries = 5,000, max_bytes = 52,428,800
//! - Auto-vacuum: `INCREMENTAL` on newly created empty databases; `incremental_vacuum(64)`
//!   after TTL/eviction deletes outside the transaction.
//!
//! Fail-open contract: never panics and never returns `Some("#c...")` unless SQLite
//! `COMMIT` succeeded. Never evicts `pinned=1` rows or the newly inserted `sha`.

use std::collections::HashMap;
use std::fs;
use std::io::Write;
use std::path::Path;
use std::sync::OnceLock;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use flate2::write::ZlibEncoder;
use flate2::Compression;
use regex::Regex;
use rusqlite::types::Value as SqlValue;
use rusqlite::{params, Connection, Error as SqlError, ErrorCode, OptionalExtension};
use sha2::{Digest, Sha256};

use crate::common;

pub const DB_FILENAME: &str = "trimtok_ccr_v2.sqlite3";
pub const DEFAULT_TTL_HOURS: u64 = 168;
pub const DEFAULT_MAX_ENTRIES: usize = 5000;
pub const DEFAULT_MAX_BYTES: usize = 52_428_800;

const COMPRESS_THRESHOLD_BYTES: usize = 1500;
const MAX_FTS_CHARS: usize = 16_384;
const DDL_BUSY_TIMEOUT_MS: u32 = 10_000;
const WRITE_BUSY_TIMEOUT_MS: u32 = 250;
const BASE62: &[u8; 62] = b"0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ";

/// Encode a non-negative integer as Base62 matching `trimtok/ccr.py::_to_base62`.
pub fn to_base62(mut num: u64) -> String {
    if num == 0 {
        return "0".to_string();
    }
    let mut out = Vec::with_capacity(12);
    while num > 0 {
        let rem = (num % 62) as usize;
        num /= 62;
        out.push(BASE62[rem]);
    }
    out.reverse();
    // Safe: BASE62 contains only ASCII bytes.
    String::from_utf8(out).unwrap_or_else(|_| "0".to_string())
}

/// Lowercase SHA-256 hex digest of UTF-8 content bytes.
fn sha256_hex(content: &str) -> String {
    let digest = Sha256::digest(content.as_bytes());
    let mut hex = String::with_capacity(64);
    for b in digest {
        use std::fmt::Write as _;
        let _ = write!(&mut hex, "{b:02x}");
    }
    hex
}

/// Frame payload matching `trimtok/ccr.py::_compress_payload` (zlib fallback path):
/// `< 1500` UTF-8 bytes -> SQLite TEXT; `>= 1500` bytes -> `b"zlib:" + zlib(level=6)` BLOB.
fn compress_payload(content: &str) -> SqlValue {
    let raw = content.as_bytes();
    if raw.len() < COMPRESS_THRESHOLD_BYTES {
        return SqlValue::Text(content.to_string());
    }
    let mut encoder = ZlibEncoder::new(Vec::with_capacity(raw.len() / 2 + 5), Compression::new(6));
    if encoder.write_all(raw).is_ok() {
        if let Ok(compressed) = encoder.finish() {
            let mut framed = Vec::with_capacity(5 + compressed.len());
            framed.extend_from_slice(b"zlib:");
            framed.extend_from_slice(&compressed);
            return SqlValue::Blob(framed);
        }
    }
    SqlValue::Text(content.to_string())
}

fn fts_signal_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(
            r"(?i)(?:error|exception|traceback|failed|fatal|panic|critical|^\s*(?:async\s+)?(?:def|class|function|func|fn|struct|interface|type)\b|^\s*#{1,4}\s)",
        )
        .expect("valid FTS signal regex")
    })
}

/// Byte offset after the first `max_chars` Unicode scalar values (or `s.len()`).
fn byte_idx_after_chars(s: &str, max_chars: usize) -> usize {
    if max_chars == 0 {
        return 0;
    }
    match s.char_indices().nth(max_chars) {
        Some((idx, _)) => idx,
        None => s.len(),
    }
}

/// Byte offset `tail_chars` Unicode scalar values before `s.len()` (or `0`).
fn byte_idx_tail_chars(s: &str, tail_chars: usize) -> usize {
    if tail_chars == 0 {
        return s.len();
    }
    match s.char_indices().rev().nth(tail_chars - 1) {
        Some((idx, _)) => idx,
        None => 0,
    }
}

/// Truncate `s` to at most `max_chars` Unicode scalar values without allocating when unnecessary.
fn truncate_chars(s: &str, max_chars: usize) -> &str {
    &s[..byte_idx_after_chars(s, max_chars)]
}

/// Bound FTS5 plaintext size while keeping head, tail, and middle symbol/fault lines.
/// Matches `trimtok/ccr.py::_fts_index_text` using Unicode scalar value budgets.
pub fn fts_index_text(content: &str, max_chars: usize) -> String {
    if content.is_empty() || max_chars == 0 {
        return String::new();
    }
    // Fast path: UTF-8 byte length is an upper bound on Unicode scalar count.
    if content.len() <= max_chars {
        return content.to_string();
    }
    let total_chars = content.chars().count();
    if total_chars <= max_chars {
        return content.to_string();
    }

    let head_budget = max_chars / 2; // 8,192 chars
    let tail_budget = max_chars / 4; // 4,096 chars
    let mid_budget = max_chars - head_budget - tail_budget; // 4,096 chars

    let head_end = byte_idx_after_chars(content, head_budget);
    let tail_start = byte_idx_tail_chars(content, tail_budget);
    let head = &content[..head_end];
    let tail = &content[tail_start..];

    let mut sig_lines: Vec<&str> = Vec::new();
    let mut used = 0usize;
    let re = fts_signal_re();

    if head_end < tail_start {
        let mid = &content[head_end..tail_start];
        for line in mid.split('\n') {
            if used >= mid_budget {
                break;
            }
            if line.is_empty() {
                continue;
            }
            let raw_ln = truncate_chars(line, 320);
            let s = raw_ln.trim();
            if !s.is_empty() && re.is_match(s) {
                let piece = truncate_chars(s, 240);
                let piece_chars = piece.chars().count();
                if used + piece_chars + 1 > mid_budget {
                    break;
                }
                sig_lines.push(piece);
                used += piece_chars + 1;
            }
        }
    }

    let mut out = String::with_capacity(content.len().min(max_chars.saturating_mul(4)));
    out.push_str(head);
    if !sig_lines.is_empty() {
        out.push('\n');
        for (i, line) in sig_lines.iter().enumerate() {
            if i > 0 {
                out.push('\n');
            }
            out.push_str(line);
        }
    }
    out.push('\n');
    out.push_str(tail);

    let final_end = byte_idx_after_chars(&out, max_chars);
    out.truncate(final_end);
    out
}

fn now_unix_secs() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

fn is_lock_error(err: &SqlError) -> bool {
    match err {
        SqlError::SqliteFailure(ffi_err, msg) => {
            matches!(ffi_err.code, ErrorCode::DatabaseBusy | ErrorCode::DatabaseLocked)
                || msg
                    .as_deref()
                    .map(|m| {
                        let low = m.to_ascii_lowercase();
                        low.contains("locked") || low.contains("busy")
                    })
                    .unwrap_or(false)
        }
        _ => {
            let low = err.to_string().to_ascii_lowercase();
            low.contains("locked") || low.contains("busy")
        }
    }
}

/// Open and initialize the CCR SQLite database with WAL pragmas and schema compatibility.
/// Returns `(conn, fts_ok)` or `None` on failure.
fn open_store(dir: &Path) -> Option<(Connection, bool)> {
    let db_path = dir.join(DB_FILENAME);
    let exists = db_path.is_file();
    if !exists {
        fs::create_dir_all(dir).ok()?;
    }
    let conn = Connection::open(&db_path).ok()?;

    if exists {
        conn.execute_batch(&format!(
            "PRAGMA busy_timeout={WRITE_BUSY_TIMEOUT_MS};
             PRAGMA synchronous=NORMAL;
             PRAGMA temp_store=MEMORY;"
        ))
        .ok()?;
        let ready: i64 = conn
            .query_row(
                "SELECT (SELECT COUNT(*) FROM sqlite_master WHERE name IN ('chunks','chunks_fts','meta','idx_alias'))
                      + (SELECT COUNT(*) FROM pragma_table_info('chunks') WHERE name IN ('sha','pinned'))",
                [],
                |r| r.get(0),
            )
            .unwrap_or(0);
        if ready == 6 {
            return Some((conn, true));
        }
    }

    // SQLite only honors PRAGMA auto_vacuum=INCREMENTAL before any page is written.
    let page_count: i64 = conn
        .query_row("PRAGMA page_count;", [], |r| r.get(0))
        .unwrap_or(1);
    if page_count == 0 {
        let _ = conn.execute_batch("PRAGMA auto_vacuum=INCREMENTAL;");
    }

    conn.execute_batch(&format!("PRAGMA busy_timeout={DDL_BUSY_TIMEOUT_MS};"))
        .ok()?;
    conn.execute_batch(
        "PRAGMA journal_mode=WAL;
         PRAGMA synchronous=NORMAL;
         PRAGMA temp_store=MEMORY;
         PRAGMA journal_size_limit=4194304;
         PRAGMA wal_autocheckpoint=100;
         CREATE TABLE IF NOT EXISTS chunks (
             sha TEXT PRIMARY KEY,
             alias TEXT UNIQUE,
             content BLOB,
             created_at REAL,
             pinned INTEGER DEFAULT 0
         );",
    )
    .ok()?;

    let fts_ok = conn
        .execute_batch("CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(alias, content);")
        .is_ok();

    // Migrate legacy schema (sha12 -> sha) and ensure pinned exists.
    let mut cols: Vec<String> = Vec::new();
    if let Ok(mut stmt) = conn.prepare("PRAGMA table_info(chunks)") {
        if let Ok(rows) = stmt.query_map([], |r| r.get::<_, String>(1)) {
            for col in rows.flatten() {
                cols.push(col);
            }
        }
    }
    if !cols.iter().any(|c| c == "sha") && cols.iter().any(|c| c == "sha12") {
        let _ = conn.execute_batch("ALTER TABLE chunks RENAME COLUMN sha12 TO sha;");
    }
    if !cols.iter().any(|c| c == "pinned") {
        let _ = conn.execute_batch("ALTER TABLE chunks ADD COLUMN pinned INTEGER DEFAULT 0;");
    }

    conn.execute_batch(
        "CREATE INDEX IF NOT EXISTS idx_alias ON chunks(alias);
         CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);",
    )
    .ok()?;

    conn.execute_batch(&format!("PRAGMA busy_timeout={WRITE_BUSY_TIMEOUT_MS};"))
        .ok()?;

    Some((conn, fts_ok))
}

fn delete_fts_alias(conn: &Connection, fts_ok: bool, alias: &str) {
    if fts_ok && !alias.is_empty() {
        let _ = conn.execute("DELETE FROM chunks_fts WHERE alias = ?1", params![alias]);
    }
}

fn try_put_once(
    conn: &Connection,
    fts_ok: bool,
    sha: &str,
    content: &str,
    ttl_hours: u64,
    max_entries: usize,
    max_bytes: usize,
) -> Result<(String, bool), SqlError> {
    conn.execute_batch("BEGIN IMMEDIATE")?;
    let res = (|| -> Result<(String, bool), SqlError> {
        let now = now_unix_secs();

        // Dedupe hit: refresh created_at and keep existing alias.
        let existing: Option<Option<String>> = conn
            .query_row(
                "SELECT alias FROM chunks WHERE sha = ?1",
                params![sha],
                |r| r.get(0),
            )
            .optional()?;
        if let Some(Some(alias)) = existing {
            if !alias.is_empty() {
                conn.execute(
                    "UPDATE chunks SET created_at = ?1 WHERE sha = ?2",
                    params![now, sha],
                )?;
                return Ok((alias, false));
            }
        }

        // Advance alias sequence monotonically.
        conn.execute(
            "INSERT INTO meta (key, value) VALUES ('alias_seq', '1')
             ON CONFLICT(key) DO UPDATE SET value = CAST(CAST(value AS INTEGER) + 1 AS TEXT)",
            [],
        )?;
        let seq_raw: Option<String> = conn
            .query_row("SELECT value FROM meta WHERE key = 'alias_seq'", [], |r| {
                r.get(0)
            })
            .optional()?;
        let seq_num: u64 = seq_raw
            .as_deref()
            .and_then(|s| s.parse::<u64>().ok())
            .filter(|&n| n > 0)
            .unwrap_or(1);
        let alias = format!("#c{}", to_base62(seq_num));

        let payload = compress_payload(content);
        conn.execute(
            "INSERT INTO chunks (sha, alias, content, created_at) VALUES (?1, ?2, ?3, ?4)
             ON CONFLICT(sha) DO UPDATE SET content = excluded.content, created_at = excluded.created_at",
            params![sha, &alias, payload, now],
        )?;

        if fts_ok {
            let fts_text = fts_index_text(content, MAX_FTS_CHARS);
            let _ = conn.execute(
                "INSERT INTO chunks_fts (alias, content) VALUES (?1, ?2)",
                params![&alias, fts_text],
            );
        }

        let mut did_delete = false;

        // Opportunistic TTL sweep (at most once every 50 writes).
        if ttl_hours > 0 && seq_num % 50 == 0 {
            let expire_before = now - (ttl_hours as f64) * 3600.0;
            did_delete |= sweep_expired_in_tx(conn, fts_ok, sha, expire_before);
        }

        // Entry cap enforcement every write (never evicts pinned=1 or new sha).
        if max_entries > 0 {
            let total_cnt: i64 = conn
                .query_row("SELECT COUNT(*) FROM chunks", [], |r| r.get(0))
                .unwrap_or(0);
            if total_cnt > max_entries as i64 {
                let excess = total_cnt - max_entries as i64;
                did_delete |= evict_excess_entries_in_tx(conn, fts_ok, sha, excess);
            }
        }

        // Byte cap enforcement (every write when cap <= 1 MiB, else every 25 writes).
        if max_bytes > 0 && (max_bytes <= 1_048_576 || seq_num % 25 == 0) {
            did_delete |= evict_excess_bytes_in_tx(conn, fts_ok, sha, max_bytes);
        }

        Ok((alias, did_delete))
    })();

    match res {
        Ok(pair) => {
            if let Err(err) = conn.execute_batch("COMMIT") {
                let _ = conn.execute_batch("ROLLBACK");
                return Err(err);
            }
            Ok(pair)
        }
        Err(err) => {
            let _ = conn.execute_batch("ROLLBACK");
            Err(err)
        }
    }
}

fn sweep_expired_in_tx(conn: &Connection, fts_ok: bool, keep_sha: &str, expire_before: f64) -> bool {
    let mut aliases: Vec<String> = Vec::new();
    if let Ok(mut stmt) = conn.prepare(
        "SELECT alias FROM chunks
         WHERE sha != ?1 AND created_at < ?2 AND (pinned IS NULL OR pinned = 0)",
    ) {
        if let Ok(rows) = stmt.query_map(params![keep_sha, expire_before], |r| {
            r.get::<_, Option<String>>(0)
        }) {
            for a in rows.flatten().flatten() {
                aliases.push(a);
            }
        }
    }
    for a in &aliases {
        delete_fts_alias(conn, fts_ok, a);
    }
    let deleted = conn
        .execute(
            "DELETE FROM chunks
             WHERE sha != ?1 AND created_at < ?2 AND (pinned IS NULL OR pinned = 0)",
            params![keep_sha, expire_before],
        )
        .unwrap_or(0);
    deleted > 0
}

fn evict_excess_entries_in_tx(
    conn: &Connection,
    fts_ok: bool,
    keep_sha: &str,
    excess: i64,
) -> bool {
    let mut victims: Vec<(String, Option<String>)> = Vec::new();
    if let Ok(mut stmt) = conn.prepare(
        "SELECT sha, alias FROM chunks
         WHERE sha != ?1 AND (pinned IS NULL OR pinned = 0)
         ORDER BY created_at ASC LIMIT ?2",
    ) {
        if let Ok(rows) = stmt.query_map(params![keep_sha, excess], |r| {
            Ok((r.get::<_, String>(0)?, r.get::<_, Option<String>>(1)?))
        }) {
            for v in rows.flatten() {
                victims.push(v);
            }
        }
    }
    let mut did_delete = false;
    for (v_sha, v_alias) in victims {
        if let Some(ref alias) = v_alias {
            delete_fts_alias(conn, fts_ok, alias);
        }
        if conn
            .execute("DELETE FROM chunks WHERE sha = ?1", params![v_sha])
            .unwrap_or(0)
            > 0
        {
            did_delete = true;
        }
    }
    did_delete
}

fn evict_excess_bytes_in_tx(
    conn: &Connection,
    fts_ok: bool,
    keep_sha: &str,
    max_bytes: usize,
) -> bool {
    let p_bytes: i64 = conn
        .query_row(
            "SELECT COALESCE(SUM(LENGTH(CAST(content AS BLOB))), 0) FROM chunks",
            [],
            |r| r.get(0),
        )
        .unwrap_or(0);
    let mut fts_lens: HashMap<String, i64> = HashMap::new();
    if fts_ok {
        if let Ok(mut stmt) =
            conn.prepare("SELECT alias, LENGTH(CAST(content AS BLOB)) FROM chunks_fts")
        {
            if let Ok(rows) = stmt.query_map([], |r| {
                Ok((r.get::<_, Option<String>>(0)?, r.get::<_, i64>(1)?))
            }) {
                for (alias, len) in rows.flatten() {
                    if let Some(a) = alias {
                        fts_lens.insert(a, len);
                    }
                }
            }
        }
    }
    let mut total_bytes: i64 = p_bytes + fts_lens.values().sum::<i64>();
    if total_bytes <= max_bytes as i64 {
        return false;
    }

    let mut candidates: Vec<(String, Option<String>, i64)> = Vec::new();
    if let Ok(mut stmt) = conn.prepare(
        "SELECT sha, alias, LENGTH(CAST(content AS BLOB)) FROM chunks
         WHERE sha != ?1 AND (pinned IS NULL OR pinned = 0)
         ORDER BY created_at ASC",
    ) {
        if let Ok(rows) = stmt.query_map(params![keep_sha], |r| {
            Ok((
                r.get::<_, String>(0)?,
                r.get::<_, Option<String>>(1)?,
                r.get::<_, i64>(2)?,
            ))
        }) {
            for c in rows.flatten() {
                candidates.push(c);
            }
        }
    }

    let mut did_delete = false;
    for (v_sha, v_alias, v_sz) in candidates {
        if total_bytes <= max_bytes as i64 {
            break;
        }
        let mut fts_sz = 0i64;
        if let Some(ref alias) = v_alias {
            delete_fts_alias(conn, fts_ok, alias);
            fts_sz = fts_lens.remove(alias).unwrap_or(0);
        }
        if conn
            .execute("DELETE FROM chunks WHERE sha = ?1", params![v_sha])
            .unwrap_or(0)
            > 0
        {
            did_delete = true;
            total_bytes -= v_sz + fts_sz;
        }
    }
    did_delete
}

/// Store `content` in `dir/trimtok_ccr_v2.sqlite3` with explicit retention options.
/// Returns `Some("#c...")` only after `COMMIT` succeeds; otherwise `None` (fail-open).
pub fn put_in_dir_with_opts(
    dir: &Path,
    content: &str,
    ttl_hours: u64,
    max_entries: usize,
    max_bytes: usize,
) -> Option<String> {
    if content.is_empty() {
        return None;
    }
    let eff_max_entries = if max_entries == 0 {
        DEFAULT_MAX_ENTRIES
    } else {
        max_entries
    };
    let eff_max_bytes = if max_bytes == 0 {
        DEFAULT_MAX_BYTES
    } else {
        max_bytes
    };
    let sha = sha256_hex(content);
    let (conn, fts_ok) = open_store(dir)?;

    let t_start = Instant::now();
    for attempt in 0..3u64 {
        match try_put_once(
            &conn,
            fts_ok,
            &sha,
            content,
            ttl_hours,
            eff_max_entries,
            eff_max_bytes,
        ) {
            Ok((alias, did_delete)) => {
                if did_delete {
                    // Run incremental vacuum strictly outside the transaction.
                    let _ = conn.execute_batch("PRAGMA incremental_vacuum(64);");
                }
                return Some(alias);
            }
            Err(err) => {
                if is_lock_error(&err)
                    && t_start.elapsed() >= Duration::from_millis(WRITE_BUSY_TIMEOUT_MS as u64)
                {
                    return None;
                }
                if attempt < 2 {
                    std::thread::sleep(Duration::from_millis(15 * (attempt + 1)));
                    continue;
                }
                return None;
            }
        }
    }
    None
}

/// Store `content` in `dir/trimtok_ccr_v2.sqlite3` with default retention limits.
pub fn put_in_dir(dir: &Path, content: &str) -> Option<String> {
    put_in_dir_with_opts(
        dir,
        content,
        DEFAULT_TTL_HOURS,
        DEFAULT_MAX_ENTRIES,
        DEFAULT_MAX_BYTES,
    )
}

/// Store `content` in the canonical CCR directory (`~/.trimtok/trimtok_ccr_v2.sqlite3`).
pub fn put(content: &str) -> Option<String> {
    let dir = common::resolve_ccr_dir();
    put_in_dir(&dir, content)
}

/// Append one JSONL telemetry row with explicit CCR `hash` ref to `~/.trimtok/usage.jsonl`.
#[allow(clippy::too_many_arguments)]
pub fn log_agy_event_with_hash(
    hook: &str,
    cmd: &str,
    gate: &str,
    before: i64,
    after: i64,
    ms: f64,
    kind: Option<&str>,
    shape: &str,
    reason: Option<&str>,
    hash: &str,
) {
    let data_dir = common::resolve_ccr_dir();
    let ms_rounded = (ms * 100.0).round() / 100.0;
    let mut row = serde_json::Map::new();
    row.insert("hook".into(), serde_json::json!(hook));
    row.insert("surface".into(), serde_json::json!("agy-hook"));
    row.insert("cmd".into(), serde_json::json!(cmd));
    row.insert(
        "kind".into(),
        match kind {
            Some(k) => serde_json::json!(k),
            None => serde_json::Value::Null,
        },
    );
    row.insert("shape".into(), serde_json::json!(shape));
    row.insert("gate".into(), serde_json::json!(gate));
    row.insert("before".into(), serde_json::json!(before));
    row.insert("after".into(), serde_json::json!(after));
    row.insert("saved".into(), serde_json::json!((before - after).max(0)));
    row.insert("hash".into(), serde_json::json!(hash));
    row.insert(
        "reason".into(),
        match reason {
            Some(r) => serde_json::json!(r),
            None => serde_json::Value::Null,
        },
    );
    row.insert("ms".into(), serde_json::json!(ms_rounded));
    row.insert("ts".into(), serde_json::json!(common::unix_secs()));
    row.insert("version".into(), serde_json::json!(common::plugin_version()));
    let line = format!("{}\n", serde_json::Value::Object(row));
    if let Ok(mut fh) = fs::OpenOptions::new()
        .create(true)
        .append(true)
        .open(data_dir.join("usage.jsonl"))
    {
        let _ = fh.write_all(line.as_bytes());
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::path::PathBuf;
    use std::process::Command;

    struct TempDirGuard(PathBuf);

    impl TempDirGuard {
        fn new(label: &str) -> Self {
            let pid = std::process::id();
            let nanos = SystemTime::now()
                .duration_since(UNIX_EPOCH)
                .unwrap_or_default()
                .as_nanos();
            let path = std::env::temp_dir().join(format!("trimtok_ccr_test_{label}_{pid}_{nanos}"));
            let _ = fs::create_dir_all(&path);
            Self(path)
        }

        fn path(&self) -> &Path {
            &self.0
        }
    }

    impl Drop for TempDirGuard {
        fn drop(&mut self) {
            let _ = fs::remove_dir_all(&self.0);
        }
    }

    #[test]
    fn base62_encoding_matches_python() {
        assert_eq!(to_base62(0), "0");
        assert_eq!(to_base62(1), "1");
        assert_eq!(to_base62(9), "9");
        assert_eq!(to_base62(10), "a");
        assert_eq!(to_base62(35), "z");
        assert_eq!(to_base62(36), "A");
        assert_eq!(to_base62(61), "Z");
        assert_eq!(to_base62(62), "10");
        assert_eq!(to_base62(3843), "ZZ");
        assert_eq!(to_base62(3844), "100");
    }

    #[test]
    fn payload_framing_raw_vs_zlib() {
        let small = "a".repeat(COMPRESS_THRESHOLD_BYTES - 1);
        match compress_payload(&small) {
            SqlValue::Text(s) => assert_eq!(s, small),
            other => panic!("expected raw TEXT for <1500B, got {other:?}"),
        }

        let large = "hello trimtok ccr!\n".repeat(120); // > 1500 bytes
        assert!(large.len() >= COMPRESS_THRESHOLD_BYTES);
        match compress_payload(&large) {
            SqlValue::Blob(b) => {
                assert!(b.starts_with(b"zlib:"));
                assert_eq!(b[5], 0x78, "expected zlib header byte 0x78");
                assert!(
                    matches!(b[6], 0x01 | 0x5e | 0x9c | 0xda | 0x20),
                    "unexpected zlib flags byte: {:#x}",
                    b[6]
                );
            }
            other => panic!("expected zlib BLOB for >=1500B, got {other:?}"),
        }
    }

    #[test]
    fn fts_index_text_preserves_head_signals_and_tail() {
        let short = "short line";
        assert_eq!(fts_index_text(short, MAX_FTS_CHARS), short);

        let head_marker = "HEAD_MARKER_UNIQUE_001\n";
        let head_pad = "h".repeat(8200);
        let mid_noise = "plain filler line without keywords\n".repeat(200);
        let mid_sig_1 = "ERROR: critical failure in worker pool\n";
        let mid_sig_2 = "fn recover_state() -> bool {\n";
        let tail_pad = "t".repeat(4000);
        let tail_marker = "\nTAIL_MARKER_UNIQUE_999";

        let full = format!("{head_marker}{head_pad}{mid_noise}{mid_sig_1}{mid_noise}{mid_sig_2}{mid_noise}{tail_pad}{tail_marker}");
        assert!(full.chars().count() > MAX_FTS_CHARS);

        let indexed = fts_index_text(&full, MAX_FTS_CHARS);
        assert!(indexed.chars().count() <= MAX_FTS_CHARS);
        assert!(indexed.contains("HEAD_MARKER_UNIQUE_001"));
        assert!(indexed.contains("ERROR: critical failure in worker pool"));
        assert!(indexed.contains("fn recover_state()"));
        assert!(indexed.contains("TAIL_MARKER_UNIQUE_999"));

        // Verify multibyte Unicode characters do not panic and obey char limit.
        let unicode = "สวัสดีโลก\nERROR: พังแล้ว\n".repeat(1200);
        let u_indexed = fts_index_text(&unicode, MAX_FTS_CHARS);
        assert!(u_indexed.chars().count() <= MAX_FTS_CHARS);
    }

    #[test]
    fn empty_returns_none_and_dedupe_returns_same_alias() {
        let tmp = TempDirGuard::new("dedupe");
        assert_eq!(put_in_dir(tmp.path(), ""), None);

        let a1 = put_in_dir(tmp.path(), "alpha beta gamma").expect("first put");
        let a2 = put_in_dir(tmp.path(), "alpha beta gamma").expect("dedupe put");
        let a3 = put_in_dir(tmp.path(), "delta epsilon").expect("second distinct put");

        assert_eq!(a1, "#c1");
        assert_eq!(a2, a1);
        assert_eq!(a3, "#c2");
    }

    #[test]
    fn new_db_sets_auto_vacuum_incremental() {
        let tmp = TempDirGuard::new("autovac");
        let alias = put_in_dir(tmp.path(), "vacuum check payload").expect("put");
        assert_eq!(alias, "#c1");

        let conn = Connection::open(tmp.path().join(DB_FILENAME)).expect("open db");
        let auto_vacuum: i64 = conn
            .query_row("PRAGMA auto_vacuum;", [], |r| r.get(0))
            .expect("query auto_vacuum");
        assert_eq!(auto_vacuum, 2, "expected INCREMENTAL (2)");

        let journal_mode: String = conn
            .query_row("PRAGMA journal_mode;", [], |r| r.get(0))
            .expect("query journal_mode");
        assert_eq!(journal_mode.to_ascii_lowercase(), "wal");
    }

    #[test]
    fn ttl_sweep_respects_pinned_and_evicts_expired() {
        let tmp = TempDirGuard::new("ttl");
        let db_path = tmp.path().join(DB_FILENAME);

        // Seed #c1 (expired, unpinned) and #c2 (expired, pinned=1).
        let a_unpinned = put_in_dir(tmp.path(), "old unpinned payload").expect("put unpinned");
        let a_pinned = put_in_dir(tmp.path(), "old pinned payload").expect("put pinned");

        let conn = Connection::open(&db_path).expect("open db");
        let very_old = now_unix_secs() - (200.0 * 3600.0);
        conn.execute(
            "UPDATE chunks SET created_at = ?1 WHERE alias = ?2",
            params![very_old, &a_unpinned],
        )
        .expect("age unpinned");
        conn.execute(
            "UPDATE chunks SET created_at = ?1, pinned = 1 WHERE alias = ?2",
            params![very_old, &a_pinned],
        )
        .expect("age and pin");
        // Jump alias_seq to 49 so the next insert is seq_num=50, triggering TTL sweep.
        conn.execute(
            "UPDATE meta SET value = '49' WHERE key = 'alias_seq'",
            [],
        )
        .expect("bump seq");
        drop(conn);

        let a_new = put_in_dir(tmp.path(), "fresh payload at seq 50").expect("put fresh");
        assert_eq!(a_new, format!("#c{}", to_base62(50)));

        let conn = Connection::open(&db_path).expect("open db");
        let remaining: Vec<String> = {
            let mut stmt = conn
                .prepare("SELECT alias FROM chunks ORDER BY alias ASC")
                .expect("prepare");
            stmt.query_map([], |r| r.get(0))
                .expect("query")
                .map(|r| r.expect("row"))
                .collect()
        };
        assert!(!remaining.contains(&a_unpinned), "expired unpinned row must be evicted");
        assert!(remaining.contains(&a_pinned), "expired pinned row must survive TTL sweep");
        assert!(remaining.contains(&a_new), "newly inserted row must survive TTL sweep");

        let fts_count_unpinned: i64 = conn
            .query_row(
                "SELECT COUNT(*) FROM chunks_fts WHERE alias = ?1",
                params![&a_unpinned],
                |r| r.get(0),
            )
            .expect("fts query");
        assert_eq!(fts_count_unpinned, 0, "evicted row FTS entry must be removed");
    }

    #[test]
    fn max_entries_eviction_keeps_pinned_and_new_row() {
        let tmp = TempDirGuard::new("cap");
        let db_path = tmp.path().join(DB_FILENAME);

        let a1 = put_in_dir_with_opts(tmp.path(), "row one", 168, 2, 0).expect("put 1");
        let a2 = put_in_dir_with_opts(tmp.path(), "row two", 168, 2, 0).expect("put 2");
        let conn = Connection::open(&db_path).expect("open");
        conn.execute("UPDATE chunks SET pinned = 1 WHERE alias = ?1", params![&a1])
            .expect("pin a1");
        drop(conn);

        let a3 = put_in_dir_with_opts(tmp.path(), "row three", 168, 2, 0).expect("put 3");
        let conn = Connection::open(&db_path).expect("open");
        let remaining: Vec<String> = {
            let mut stmt = conn
                .prepare("SELECT alias FROM chunks ORDER BY alias ASC")
                .expect("prepare");
            stmt.query_map([], |r| r.get(0))
                .expect("query")
                .map(|r| r.expect("row"))
                .collect()
        };
        assert!(remaining.contains(&a1), "pinned row {a1} must remain");
        assert!(remaining.contains(&a3), "newly inserted row {a3} must remain");
        assert!(!remaining.contains(&a2), "oldest unpinned row {a2} must be evicted");
    }

    #[test]
    fn cross_format_readable_by_python_ccr() {
        let tmp = TempDirGuard::new("py_compat");
        let small = "hello from rust raw text";
        let large = "line from rust zlib payload with ERROR signal\n".repeat(100);

        let a_small = put_in_dir(tmp.path(), small).expect("put small");
        let a_large = put_in_dir(tmp.path(), &large).expect("put large");

        let repo_root = Path::new(env!("CARGO_MANIFEST_DIR"))
            .join("..")
            .join("..");
        let py_script = r#"
import json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from trimtok.ccr import FastCCRStore
store = FastCCRStore(Path(sys.argv[2]))
out = {
    "small": store.get(sys.argv[3]),
    "large": store.get(sys.argv[4]),
    "search": store.search("ERROR"),
}
store.close()
print(json.dumps(out))
"#;
        let py_exe = if cfg!(windows) { "python" } else { "python3" };
        let output = match Command::new(py_exe)
            .args([
                "-c",
                py_script,
                &repo_root.to_string_lossy(),
                &tmp.path().to_string_lossy(),
                &a_small,
                &a_large,
            ])
            .output()
        {
            Ok(out) => out,
            Err(_) => {
                // Fallback to py launcher if python stub isn't available.
                Command::new("py")
                    .args([
                        "-3",
                        "-c",
                        py_script,
                        &repo_root.to_string_lossy(),
                        &tmp.path().to_string_lossy(),
                        &a_small,
                        &a_large,
                    ])
                    .output()
                    .expect("python interpreter required for cross-format test")
            }
        };

        assert!(
            output.status.success(),
            "python check failed: {}",
            String::from_utf8_lossy(&output.stderr)
        );
        let parsed: serde_json::Value =
            serde_json::from_slice(&output.stdout).expect("valid json from python");
        assert_eq!(parsed["small"].as_str(), Some(small));
        assert_eq!(parsed["large"].as_str(), Some(large.as_str()));
        let search_hits = parsed["search"].as_array().expect("search list");
        assert!(
            search_hits
                .iter()
                .any(|item| item.get("ref").and_then(|v| v.as_str()) == Some(&a_large)
                    || item.get("alias").and_then(|v| v.as_str()) == Some(&a_large)),
            "expected Python FTS search to return {a_large}, got {search_hits:?}"
        );
    }
}
