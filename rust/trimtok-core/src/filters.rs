//! Command-specific terminal output filters preserving fault and conflict lines.

use crate::{fault_line, FOLD_KEEP_PREFIX};
use regex::Regex;
use std::collections::{BTreeSet, HashMap};
use std::sync::OnceLock;

/// Line importance check mirroring `signals.is_important`.
#[inline]
fn is_important(line: &str) -> bool {
    !line.is_empty() && (line.starts_with(FOLD_KEEP_PREFIX) || fault_line(line))
}

fn re_compound() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"(?:&&|\|\||<<|[;|\n`]|[$][(]|\s&\s)").expect("RE_COMPOUND"))
}

fn re_leading_env() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(r#"^(?:[A-Za-z_][A-Za-z0-9_]*=(?:"[^"]*"|'[^']*'|\S+)\s+|env\s+)*"#)
            .expect("RE_LEADING_ENV")
    })
}

fn re_git_log_commits() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"(?m)^commit [0-9a-f]{7,}").expect("RE_GIT_LOG_COMMITS"))
}

fn re_git_log_authors() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"(?m)^Author:\s*(.+)").expect("RE_GIT_LOG_AUTHORS"))
}

fn re_git_log_dates() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"(?m)^Date:\s*(.+)").expect("RE_GIT_LOG_DATES"))
}

fn re_git_log_patch_flag() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(r"(?:^|\s)(?:-p\b|--patch\b|--stat\b|--numstat\b|--shortstat\b)")
            .expect("RE_GIT_LOG_PATCH_FLAG")
    })
}

fn re_git_status_mod() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"(?m)^[ \t]*modified:\s*(.+)").expect("RE_GIT_STATUS_MOD"))
}

fn re_git_status_add() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"(?m)^[ \t]*new file:\s*(.+)").expect("RE_GIT_STATUS_ADD"))
}

fn re_git_status_del() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"(?m)^[ \t]*deleted:\s*(.+)").expect("RE_GIT_STATUS_DEL"))
}

fn re_git_status_tracked_tab() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(r"^\t(?:modified|new file|deleted|renamed|copied|typechange|both \w+):")
            .expect("RE_GIT_STATUS_TRACKED_TAB")
    })
}

fn re_ls_line() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"^[d\-lcbps][rwx\-sStT]{9}[+@.]?\s+").expect("RE_LS_LINE"))
}

fn re_human_size() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"(?i)^(\d+(?:\.\d+)?)([KMGT])i?B?$").expect("RE_HUMAN_SIZE"))
}

fn re_npm_added() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"added \d+ packages").expect("RE_NPM_ADDED"))
}

fn re_npm_tree() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"(?m)^\s*[+`├└]--\s*(.+)").expect("RE_NPM_TREE"))
}

fn re_npm_install_cmd() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(r"(?i)^(?:\S*[/\\])?npm(?:\.(?:cmd|exe))?\s+(?:install|i|ci)\b")
            .expect("RE_NPM_INSTALL_CMD")
    })
}

fn re_pip_installed() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"Successfully installed (.+)").expect("RE_PIP_INSTALLED"))
}

fn re_pip_satisfied() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(r"Requirement already satisfied: (.+)").expect("RE_PIP_SATISFIED")
    })
}

fn re_docker_ps_hdr() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"(?i)CONTAINER ID\s+IMAGE").expect("RE_DOCKER_PS_HDR"))
}

#[derive(Clone, Copy)]
enum FilterKind {
    GitLog,
    GitStatus,
    GitPush,
    GitFetch,
    Ls,
    Npm,
    Pnpm,
    Yarn,
    Pip,
    Find,
    DockerPs,
    DockerPull,
}

fn filter_table() -> &'static Vec<(Regex, FilterKind)> {
    static TABLE: OnceLock<Vec<(Regex, FilterKind)>> = OnceLock::new();
    TABLE.get_or_init(|| {
        let specs: &[(&str, FilterKind)] = &[
            (r"(?i)^(?:\S*[/\\])?git(?:\.exe)?\s+log\b", FilterKind::GitLog),
            (
                r"(?i)^(?:\S*[/\\])?git(?:\.exe)?\s+status\b",
                FilterKind::GitStatus,
            ),
            (
                r"(?i)^(?:\S*[/\\])?git(?:\.exe)?\s+push\b",
                FilterKind::GitPush,
            ),
            (
                r"(?i)^(?:\S*[/\\])?git(?:\.exe)?\s+fetch\b",
                FilterKind::GitFetch,
            ),
            (r"(?i)^(?:\S*[/\\])?ls(?:\.exe)?\s+-", FilterKind::Ls),
            (r"(?i)^(?:\S*[/\\])?npm(?:\.(?:cmd|exe))?\b", FilterKind::Npm),
            (
                r"(?i)^(?:\S*[/\\])?pnpm(?:\.(?:cmd|exe))?\s+(?:install|i|add)\b",
                FilterKind::Pnpm,
            ),
            (
                r"(?i)^(?:\S*[/\\])?yarn(?:\.(?:cmd|exe))?\s+(?:install|add)\b",
                FilterKind::Yarn,
            ),
            (r"(?i)^(?:\S*[/\\])?pip(?:3)?(?:\.exe)?\b", FilterKind::Pip),
            (r"(?i)^(?:\S*[/\\])?find(?:\.exe)?\b", FilterKind::Find),
            (
                r"(?i)^(?:\S*[/\\])?docker(?:\.exe)?\s+(?:container\s+)?(?:ps|ls)\b",
                FilterKind::DockerPs,
            ),
            (
                r"(?i)^(?:\S*[/\\])?docker(?:\.exe)?\s+pull\b",
                FilterKind::DockerPull,
            ),
        ];
        specs
            .iter()
            .map(|(pat, kind)| (Regex::new(pat).expect("filter regex"), *kind))
            .collect()
    })
}

fn git_log_filter(output: &str, command: &str) -> Option<String> {
    if re_git_log_patch_flag().is_match(command) || output.contains("diff --git ") {
        return None;
    }
    let commit_count = re_git_log_commits().find_iter(output).count();
    if commit_count < 3 {
        return None;
    }
    let mut authors = BTreeSet::new();
    for cap in re_git_log_authors().captures_iter(output) {
        if let Some(m) = cap.get(1) {
            authors.insert(m.as_str().to_string());
        }
    }
    let dates: Vec<&str> = re_git_log_dates()
        .captures_iter(output)
        .filter_map(|c| c.get(1).map(|m| m.as_str()))
        .collect();
    let mut lines = vec![format!(
        "[tt:git_log] {} commits, {} authors",
        commit_count,
        authors.len()
    )];
    if !authors.is_empty() {
        let top: Vec<&str> = authors.iter().take(5).map(|s| s.as_str()).collect();
        lines.push(format!("  authors: {}", top.join(", ")));
    }
    if !dates.is_empty() {
        lines.push(format!(
            "  range: {} .. {}",
            dates[dates.len() - 1].trim(),
            dates[0].trim()
        ));
    }
    Some(lines.join("\n"))
}

fn git_status_filter(output: &str) -> Option<String> {
    if output.contains("Unmerged paths:")
        || output.contains("both modified:")
        || output.contains("both added:")
    {
        return None;
    }
    let modified = re_git_status_mod().find_iter(output).count();
    let added = re_git_status_add().find_iter(output).count();
    let deleted = re_git_status_del().find_iter(output).count();
    let untracked = output
        .lines()
        .filter(|ln| ln.starts_with('\t') && !re_git_status_tracked_tab().is_match(ln))
        .count();
    if modified + added + deleted + untracked < 3 {
        return None;
    }
    let mut parts = Vec::new();
    if modified > 0 {
        parts.push(format!("{} modified", modified));
    }
    if added > 0 {
        parts.push(format!("{} added", added));
    }
    if deleted > 0 {
        parts.push(format!("{} deleted", deleted));
    }
    if untracked > 0 {
        parts.push(format!("{} untracked", untracked));
    }
    Some(format!("[tt:git_status] {}", parts.join(", ")))
}

fn parse_ls_size(tok: &str) -> Option<f64> {
    if !tok.is_empty() && tok.bytes().all(|b| b.is_ascii_digit()) {
        return tok.parse::<f64>().ok();
    }
    let caps = re_human_size().captures(tok)?;
    let num = caps.get(1)?.as_str().parse::<f64>().ok()?;
    let unit = caps.get(2)?.as_str().to_ascii_lowercase();
    let mult = match unit.as_str() {
        "k" => 1024.0,
        "m" => 1024.0 * 1024.0,
        "g" => 1024.0 * 1024.0 * 1024.0,
        "t" => 1024.0 * 1024.0 * 1024.0 * 1024.0,
        _ => return None,
    };
    Some((num * mult).floor())
}

fn ls_filter(output: &str) -> Option<String> {
    let lines: Vec<&str> = output
        .trim()
        .lines()
        .filter(|ln| !ln.trim().is_empty())
        .collect();
    if lines.len() < 5 {
        return None;
    }
    let entry_lines: Vec<&str> = lines
        .iter()
        .copied()
        .filter(|ln| re_ls_line().is_match(ln))
        .collect();
    if entry_lines.len() < 3 {
        return None;
    }
    let skip_total = usize::from(lines[0].trim_start().starts_with("total "));
    let body_count = lines.len().saturating_sub(skip_total);
    if body_count == 0 || entry_lines.len() * 10 < body_count * 6 {
        return None;
    }
    let dirs = entry_lines.iter().filter(|ln| ln.starts_with('d')).count();
    let files = entry_lines.iter().filter(|ln| ln.starts_with('-')).count();
    if files + dirs < 3 {
        return None;
    }
    let mut total_size = 0.0_f64;
    let mut parsed_any = false;
    for ln in &entry_lines {
        if let Some(tok) = ln.split_whitespace().nth(4) {
            if let Some(sz) = parse_ls_size(tok) {
                total_size += sz;
                parsed_any = true;
            }
        }
    }
    if parsed_any {
        let size_str = if total_size < 1024.0 * 1024.0 {
            format!("{:.1}KB", total_size / 1024.0)
        } else {
            format!("{:.1}MB", total_size / (1024.0 * 1024.0))
        };
        return Some(format!("[tt:ls] {} files, {} dirs, {} total", files, dirs, size_str));
    }
    Some(format!("[tt:ls] {} files, {} dirs", files, dirs))
}

fn summary_line<'a>(lines: &[&'a str], pkg_style: bool) -> &'a str {
    if pkg_style && lines.len() > 1 {
        if lines[0].contains("added") || lines[0].contains("packages") {
            return lines[0];
        }
        for ln in lines.iter().rev() {
            if ln.starts_with("Done in ") || ln.contains("added ") {
                return ln;
            }
        }
    }
    lines[lines.len() - 1]
}

fn make_summary_filter(output: &str, tag: &str, pkg_style: bool) -> Option<String> {
    let lines: Vec<&str> = output
        .lines()
        .map(str::trim)
        .filter(|ln| !ln.is_empty())
        .collect();
    if lines.len() < 4 {
        return None;
    }
    Some(format!("[tt:{}] {}", tag, summary_line(&lines, pkg_style)))
}

fn npm_filter(output: &str, command: &str) -> Option<String> {
    let lines: Vec<&str> = output
        .lines()
        .map(str::trim)
        .filter(|ln| !ln.is_empty())
        .collect();
    if lines.len() < 4 {
        return None;
    }
    let pkg_count = re_npm_tree().find_iter(output).count();
    if pkg_count >= 3 {
        return Some(format!("[tt:npm] {} packages listed", pkg_count));
    }
    if let Some(m) = re_npm_added().find(output) {
        return Some(format!("[tt:npm] {}", m.as_str()));
    }
    if output.to_ascii_lowercase().contains("up to date") {
        return Some("[tt:npm] up to date".to_string());
    }
    if re_npm_install_cmd().is_match(command) {
        return Some(format!("[tt:npm] {}", summary_line(&lines, true)));
    }
    None
}

fn pip_filter(output: &str) -> Option<String> {
    if let Some(cap) = re_pip_installed().captures(output) {
        let pkgs: Vec<&str> = cap
            .get(1)
            .map(|m| m.as_str().split_whitespace().collect())
            .unwrap_or_default();
        let shown: Vec<&str> = pkgs.iter().take(5).copied().collect();
        return Some(format!(
            "[tt:pip] installed {} packages: {}",
            pkgs.len(),
            shown.join(", ")
        ));
    }
    let req_count = re_pip_satisfied().find_iter(output).count();
    if req_count >= 3 {
        return Some(format!("[tt:pip] {} requirements already satisfied", req_count));
    }
    None
}

fn find_filter(output: &str) -> Option<String> {
    let trimmed = output.trim();
    let lines: Vec<&str> = trimmed.lines().collect();
    if lines.len() < 5 {
        return None;
    }
    let mut exts: HashMap<String, (usize, usize)> = HashMap::new();
    let mut seq = 0usize;
    for ln in &lines {
        let s = ln.trim();
        let base = s.rsplit(['/', '\\']).next().unwrap_or(s);
        let ext = match base.rfind('.') {
            Some(idx) if idx > 0 => base[idx..].to_ascii_lowercase(),
            _ => "(no ext)".to_string(),
        };
        let entry = exts.entry(ext).or_insert_with(|| {
            let cur = seq;
            seq += 1;
            (cur, 0)
        });
        entry.1 += 1;
    }
    if exts.len() < 2 {
        return None;
    }
    let mut ranked: Vec<(String, usize, usize)> = exts
        .into_iter()
        .map(|(ext, (order, n))| (ext, order, n))
        .collect();
    ranked.sort_by(|a, b| b.2.cmp(&a.2).then_with(|| a.1.cmp(&b.1)));
    let parts: Vec<String> = ranked
        .iter()
        .take(5)
        .map(|(ext, _, n)| format!("{}: {}", ext, n))
        .collect();
    Some(format!("[tt:find] {} files — {}", lines.len(), parts.join(", ")))
}

fn docker_ps_filter(output: &str) -> Option<String> {
    let lines: Vec<&str> = output
        .lines()
        .map(str::trim)
        .filter(|ln| !ln.is_empty())
        .collect();
    if lines.len() < 2 || !re_docker_ps_hdr().is_match(lines[0]) {
        return None;
    }
    let rows = &lines[1..];
    if rows.len() < 2 {
        return None;
    }
    let mut images = BTreeSet::new();
    let mut names = Vec::new();
    for r in rows {
        let parts: Vec<&str> = r.split_whitespace().collect();
        if let Some(img) = parts.get(1) {
            images.insert((*img).to_string());
        }
        if parts.len() >= 7 {
            names.push(parts[parts.len() - 1]);
        }
    }
    let uniq: Vec<&str> = images.iter().take(4).map(|s| s.as_str()).collect();
    let name_snippet = if !names.is_empty() {
        format!(", names: {}", names.iter().take(4).copied().collect::<Vec<_>>().join(", "))
    } else {
        String::new()
    };
    Some(format!(
        "[tt:docker_ps] {} containers ({}{})",
        rows.len(),
        uniq.join(", "),
        name_snippet
    ))
}

/// Try registered command filters and return a compact summary, or `None`.
pub fn try_command_filter_impl(command: &str, output: &str) -> Option<String> {
    if command.is_empty() || output.chars().count() < 32 {
        return None;
    }
    if re_compound().is_match(command) {
        return None;
    }
    let head = re_leading_env().replace(command.trim(), "");
    let matched = filter_table()
        .iter()
        .find(|(re, _)| re.is_match(&head))
        .map(|(_, kind)| *kind)?;
    if output.lines().any(is_important) {
        return None;
    }
    match matched {
        FilterKind::GitLog => git_log_filter(output, &head),
        FilterKind::GitStatus => git_status_filter(output),
        FilterKind::GitPush => make_summary_filter(output, "git_push", false),
        FilterKind::GitFetch => make_summary_filter(output, "git_fetch", false),
        FilterKind::Ls => ls_filter(output),
        FilterKind::Npm => npm_filter(output, &head),
        FilterKind::Pnpm => make_summary_filter(output, "pnpm", true),
        FilterKind::Yarn => make_summary_filter(output, "yarn", true),
        FilterKind::Pip => pip_filter(output),
        FilterKind::Find => find_filter(output),
        FilterKind::DockerPs => docker_ps_filter(output),
        FilterKind::DockerPull => make_summary_filter(output, "docker_pull", false),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn summarizes_git_status_and_skips_conflicts() {
        let ok = "On branch main\n\tmodified:   a.py\n\tmodified:   b.py\n\tnew file:   c.py";
        assert_eq!(
            try_command_filter_impl("git status", ok).as_deref(),
            Some("[tt:git_status] 2 modified, 1 added")
        );
        let conflict = format!("{}\nUnmerged paths:\n\tboth modified:   a.py", ok);
        assert!(try_command_filter_impl("git status", &conflict).is_none());
    }

    #[test]
    fn skips_compound_commands_and_fault_lines() {
        let out = "On branch main\n\tmodified:   a.py\n\tmodified:   b.py\n\tnew file:   c.py";
        assert!(try_command_filter_impl("git status && ls -la", out).is_none());
        let bad = format!("{}\nERROR: boom", out);
        assert!(try_command_filter_impl("git status", &bad).is_none());
    }
}
