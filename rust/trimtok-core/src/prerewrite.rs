//! Pre-execution argv rewriting for noisy developer CLI tools.

use regex::Regex;
use std::sync::OnceLock;

const SHELL_OPS: &[&str] = &["|", ";", "&&", "||", ">", "<"];

fn pytest_verbosity_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"^-[vq]+$").expect("PYTEST_VERBOSITY_RE"))
}

/// Append noise-reducing flags to an argv list without re-parsing shell strings.
pub fn rewrite_argv_impl(argv: &[String]) -> Vec<String> {
    if argv.is_empty() {
        return Vec::new();
    }
    if argv
        .iter()
        .any(|a| SHELL_OPS.iter().any(|op| a.contains(op)))
    {
        return argv.to_vec();
    }
    let head = argv[0].as_str();
    let args = &argv[1..];

    if head == "pytest" {
        if args.iter().any(|a| a == "--") {
            return argv.to_vec();
        }
        let has_flag = args.iter().any(|a| {
            pytest_verbosity_re().is_match(a)
                || a == "--verbose"
                || a == "--quiet"
                || a == "--tb"
                || a.starts_with("--tb=")
        });
        if has_flag {
            return argv.to_vec();
        }
        let mut out = argv.to_vec();
        out.push("-q".to_string());
        out.push("--tb=short".to_string());
        return out;
    }

    if head == "git" && args.first().map(|s| s.as_str()) == Some("log") {
        if !args[1..].iter().any(|a| a.starts_with('-')) {
            let mut out = Vec::with_capacity(argv.len() + 3);
            out.push("git".to_string());
            out.push("log".to_string());
            out.push("--oneline".to_string());
            out.push("-n".to_string());
            out.push("25".to_string());
            out.extend_from_slice(&args[1..]);
            return out;
        }
    }

    if head == "cargo" && args.first().map(|s| s.as_str()) == Some("test") {
        if !args.iter().any(|a| a == "--") {
            let mut out = argv.to_vec();
            out.push("--".to_string());
            out.push("--quiet".to_string());
            return out;
        }
    }

    argv.to_vec()
}

#[cfg(test)]
mod tests {
    use super::*;

    fn sv(xs: &[&str]) -> Vec<String> {
        xs.iter().map(|s| s.to_string()).collect()
    }

    #[test]
    fn rewrites_pytest_git_log_and_cargo_test() {
        assert_eq!(
            rewrite_argv_impl(&sv(&["pytest", "tests/"])),
            sv(&["pytest", "tests/", "-q", "--tb=short"])
        );
        assert_eq!(
            rewrite_argv_impl(&sv(&["git", "log", "README.md"])),
            sv(&["git", "log", "--oneline", "-n", "25", "README.md"])
        );
        assert_eq!(
            rewrite_argv_impl(&sv(&["cargo", "test"])),
            sv(&["cargo", "test", "--", "--quiet"])
        );
    }

    #[test]
    fn skips_explicit_flags_and_shell_ops() {
        assert_eq!(rewrite_argv_impl(&sv(&["pytest", "-v"])), sv(&["pytest", "-v"]));
        assert_eq!(
            rewrite_argv_impl(&sv(&["pytest", "|", "grep", "err"])),
            sv(&["pytest", "|", "grep", "err"])
        );
        assert_eq!(
            rewrite_argv_impl(&sv(&["git", "log", "-n", "5"])),
            sv(&["git", "log", "-n", "5"])
        );
    }
}
