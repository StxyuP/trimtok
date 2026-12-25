//! KV-cache prompt stabilization (dynamic fragment extraction and appendix relocation).

use regex::Regex;
use std::collections::HashSet;
use std::sync::OnceLock;

const APPENDIX_START: &str = "<!-- kv-lock: dynamic context -->";
const APPENDIX_END: &str = "<!-- end kv-lock -->";
const APPENDIX_SEP: &str = "---";

/// Extracted dynamic token from prompt prose.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct DynamicFragment {
    pub name: String,
    pub original: String,
    pub placeholder: String,
}

fn appendix_block_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(
            r"(?m)\n*---\s*\n*<!-- kv-lock: dynamic context -->([\s\S]*?)<!-- end kv-lock -->\n*",
        )
        .expect("APPENDIX_BLOCK_RE")
    })
}

fn fence_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"(?m)(```[\s\S]*?```)").expect("FENCE_RE"))
}

fn appendix_kv_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"^([a-z][a-z0-9_-]*):\s*(.*)$").expect("APPENDIX_KV_RE"))
}

fn dynamic_patterns() -> &'static Vec<(&'static str, Regex, &'static str)> {
    static PATS: OnceLock<Vec<(&'static str, Regex, &'static str)>> = OnceLock::new();
    PATS.get_or_init(|| {
        vec![
            (
                "date",
                Regex::new(
                    r"(?i)\b(?:\d{4}-\d{2}-\d{2}(?:T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})?)?|(?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday),[ \t]+(?:January|February|March|April|May|June|July|August|September|October|November|December)[ \t]+\d{1,2},[ \t]+\d{4}|(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[ \t]+\d{1,2},[ \t]+\d{4})\b",
                )
                .expect("DATE_RE"),
                "<date>",
            ),
            (
                "time",
                Regex::new(r"\b\d{2}:\d{2}:\d{2}(?:[ \t]*(?:UTC|GMT|[A-Z]{3}))?\b")
                    .expect("TIME_RE"),
                "<time>",
            ),
            (
                "uuid",
                Regex::new(
                    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b",
                )
                .expect("UUID_RE"),
                "<uuid>",
            ),
            (
                "jwt",
                Regex::new(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b")
                    .expect("JWT_RE"),
                "<jwt>",
            ),
        ]
    })
}

/// Split `text` by `fence_re()`, alternating `[prose, fence, prose, ...]`.
fn split_fences(text: &str) -> Vec<&str> {
    let mut parts = Vec::new();
    let mut last = 0usize;
    for m in fence_re().find_iter(text) {
        parts.push(&text[last..m.start()]);
        parts.push(m.as_str());
        last = m.end();
    }
    parts.push(&text[last..]);
    parts
}

/// Extract unique dynamic fragments from prose text outside fences and appendices.
fn extract_from_prose(prose_text: &str) -> Vec<DynamicFragment> {
    let mut fragments = Vec::new();
    let mut seen = HashSet::new();
    for (name, rx, placeholder) in dynamic_patterns() {
        for m in rx.find_iter(prose_text) {
            let val = m.as_str().trim();
            if !val.is_empty() && seen.insert(val.to_string()) {
                fragments.push(DynamicFragment {
                    name: (*name).to_string(),
                    original: val.to_string(),
                    placeholder: (*placeholder).to_string(),
                });
            }
        }
    }
    fragments
}

/// Extract dynamic tokens outside fenced code blocks and existing kv-lock appendices.
pub fn extract_dynamic_impl(content: &str) -> Vec<DynamicFragment> {
    if content.is_empty() {
        return Vec::new();
    }
    let parts = split_fences(content);
    let prose_joined: String = parts
        .iter()
        .enumerate()
        .filter(|(i, _)| i % 2 == 0)
        .map(|(_, p)| appendix_block_re().replace_all(p, "\n").into_owned())
        .collect::<Vec<_>>()
        .join("\n");
    extract_from_prose(&prose_joined)
}

/// Stabilize prompt text by replacing dynamic values with placeholders and appending originals.
pub fn stabilize_prompt_impl(content: &str) -> String {
    if content.is_empty() {
        return content.to_string();
    }
    let parts = split_fences(content);
    let mut existing_frags: Vec<DynamicFragment> = Vec::new();
    let mut seen_originals: HashSet<String> = HashSet::new();
    let mut cleaned_parts: Vec<String> = Vec::with_capacity(parts.len());

    for (i, part) in parts.iter().enumerate() {
        if i % 2 == 1 {
            cleaned_parts.push((*part).to_string());
            continue;
        }
        for cap in appendix_block_re().captures_iter(part) {
            let body = cap.get(1).map(|m| m.as_str()).unwrap_or("");
            let mut pairs: Vec<(String, String)> = Vec::new();
            for line in body.lines() {
                if let Some(km) = appendix_kv_re().captures(line) {
                    let k = km.get(1).map(|m| m.as_str().trim()).unwrap_or("");
                    let v = km.get(2).map(|m| m.as_str().trim()).unwrap_or("");
                    pairs.push((k.to_string(), v.to_string()));
                } else if let Some(last) = pairs.last_mut() {
                    let t = line.trim();
                    if !t.is_empty() {
                        last.1.push('\n');
                        last.1.push_str(t);
                    }
                }
            }
            for (k, v) in pairs {
                if !v.is_empty() && seen_originals.insert(v.clone()) {
                    existing_frags.push(DynamicFragment {
                        placeholder: format!("<{}>", k),
                        name: k,
                        original: v,
                    });
                }
            }
        }
        cleaned_parts.push(appendix_block_re().replace_all(part, "\n").into_owned());
    }

    let prose_text = cleaned_parts
        .iter()
        .enumerate()
        .filter(|(i, _)| i % 2 == 0)
        .map(|(_, p)| p.as_str())
        .collect::<Vec<_>>()
        .join("\n");
    let new_fragments = extract_from_prose(&prose_text);
    if new_fragments.is_empty() && existing_frags.is_empty() {
        return content.to_string();
    }

    let mut combined_frags = existing_frags;
    for frag in new_fragments {
        if seen_originals.insert(frag.original.clone()) {
            combined_frags.push(frag);
        }
    }

    let mut sorted_frags: Vec<&DynamicFragment> = combined_frags.iter().collect();
    sorted_frags.sort_by(|a, b| {
        b.original
            .chars()
            .count()
            .cmp(&a.original.chars().count())
    });

    let mut prefix = String::new();
    for (i, part) in cleaned_parts.iter().enumerate() {
        if i % 2 == 1 {
            prefix.push_str(part);
        } else {
            let mut prose = part.clone();
            for frag in &sorted_frags {
                prose = prose.replace(&frag.original, &frag.placeholder);
            }
            prefix.push_str(&prose);
        }
    }
    let trimmed_prefix = prefix.trim_end();

    let mut out = String::with_capacity(trimmed_prefix.len() + 128);
    out.push_str(trimmed_prefix);
    out.push('\n');
    out.push('\n');
    out.push_str(APPENDIX_SEP);
    out.push('\n');
    out.push_str(APPENDIX_START);
    for frag in &combined_frags {
        out.push('\n');
        out.push_str(&frag.name);
        out.push_str(": ");
        out.push_str(&frag.original);
    }
    out.push('\n');
    out.push_str(APPENDIX_END);
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn stabilizes_and_is_idempotent() {
        let p = "Date 2026-12-25T17:15:30Z id 123e4567-e89b-12d3-a456-426614174000\n```\n2026-01-01\n```";
        let once = stabilize_prompt_impl(p);
        let twice = stabilize_prompt_impl(&once);
        assert_eq!(once, twice);
        assert!(once.contains("<date>"));
        assert!(once.contains("<uuid>"));
        assert!(once.contains("2026-01-01"));
    }

    #[test]
    fn skips_lowercase_words_after_time() {
        let p = "At 17:15:30 for you";
        let out = stabilize_prompt_impl(p);
        assert!(out.contains("<time> for you"));
    }
}
