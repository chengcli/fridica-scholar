//! Cross-block constraints on the schema-validated article, and the subset of
//! attribute evidence that can be used for search.
use serde_json::Value;
use std::collections::{HashMap, HashSet};

fn has_marker(value: &Value, reference: bool) -> bool {
    match value {
        Value::String(text) => {
            let lower = text.to_ascii_lowercase();
            lower.contains("[unreadable]")
                || (lower.contains("[damaged reference]")
                    && !(reference && text.contains("[damaged reference]")))
        }
        Value::Array(items) => items.iter().any(|v| has_marker(v, reference)),
        Value::Object(map) => map.values().any(|v| has_marker(v, reference)),
        _ => false,
    }
}

fn supports_context(block: &Value) -> bool {
    let content = &block["content"];
    match content["kind"].as_str() {
        Some("text") => !matches!(
            content["role"].as_str(),
            Some("header" | "footer" | "reference")
        ),
        Some("figure" | "table") => content["caption"]
            .as_str()
            .is_some_and(|s| !s.trim().is_empty()),
        _ => false,
    }
}

fn duplicates_content(candidate: &str, content: &Value) -> bool {
    ["text", "latex", "label", "caption", "description"]
        .iter()
        .filter_map(|&key| content[key].as_str())
        .chain(
            content["labels"]
                .as_array()
                .into_iter()
                .flatten()
                .filter_map(Value::as_str),
        )
        .any(|text| text.trim() == candidate.trim())
}

// Restored prose may be indexed after audit. Its inferred fragments must
// still identify exact, nonoverlapping spans in the displayed paragraph.
fn valid_restoration(block: &Value, attrs: &[Value]) -> bool {
    let content = &block["content"];
    if block["method"] != "mixed"
        || !matches!(content["role"].as_str(), Some("paragraph" | "abstract"))
        || attrs.len() > 4
    {
        return false;
    }
    let text = content["text"].as_str().unwrap();
    let mut end = 0;
    let mut letters = text.chars().filter(|c| c.is_alphabetic()).count();
    for attr in attrs {
        let Some(offset) = attr["name"]
            .as_str()
            .and_then(|s| s.strip_prefix("restoration."))
            .and_then(|s| s.parse::<usize>().ok())
        else {
            return false;
        };
        let Some(fill) = attr["value"].as_str() else {
            return false;
        };
        if attr["status"] != "inferred"
            || attr["sources"].as_array().unwrap().len() != 1
            || attr["sources"][0] != block["id"]
            || offset < end
            || fill.len() > 24
            || !fill.bytes().all(|c| c.is_ascii_alphabetic() || c == b' ')
            || fill.contains("  ")
            || !(1..=3).contains(&fill.split_whitespace().count())
            || !text.chars().skip(offset).take(fill.len()).eq(fill.chars())
        {
            return false;
        }
        end = offset + fill.len() + 1;
        letters -= fill.bytes().filter(|c| c.is_ascii_alphabetic()).count();
    }
    letters >= 12
}

pub(super) fn valid_block(block: &Value, blocks: &HashMap<&str, &Value>) -> bool {
    let content = &block["content"];
    let kind = content["kind"].as_str().unwrap();
    let reference = kind == "text" && content["role"] == "reference" && block["method"] == "manual";
    if has_marker(content, reference) {
        return false;
    }
    if kind == "text" {
        if let Some(attrs) = block["attributes"].as_array() {
            return valid_restoration(block, attrs);
        }
    }
    let mut names = HashSet::new();
    for attr in block["attributes"].as_array().into_iter().flatten() {
        let name = attr["name"].as_str().unwrap();
        let status = attr["status"].as_str().unwrap();
        let value = &attr["value"];
        if !names.insert(name) || has_marker(value, false) {
            return false;
        }
        let Some(sources) = attr["sources"]
            .as_array()
            .unwrap()
            .iter()
            .map(|id| blocks.get(id.as_str().unwrap()).copied())
            .collect::<Option<Vec<_>>>()
        else {
            return false;
        };
        let supported = match status {
            "observed" => sources.iter().any(|source| source["id"] == block["id"]),
            "contextual" => {
                kind == "figure"
                    // A disputed figure can keep its prior caption attribution
                    // in a partial bundle for reassessment. Complete manifests
                    // never admit any flagged block.
                    && sources.iter().all(|source| {
                        source["id"] == block["id"]
                            || source["issues"].as_array().unwrap().is_empty()
                    })
                    && sources.iter().any(|source| supports_context(source))
            }
            "inferred" => !duplicates_content(value.as_str().unwrap(), content),
            "unknown" => true,
            _ => false,
        };
        if !supported {
            return false;
        }
        let allowed = match kind {
            "figure" => match name {
                "labels" => false,
                "caption" | "description" if status == "observed" => &content[name] == value,
                "caption" | "description" => content[name].is_null(),
                _ => true,
            },
            "equation" => match name {
                "text" | "latex" | "label" => {
                    matches!(status, "unknown" | "inferred") && content[name].is_null()
                }
                _ => {
                    (name.starts_with("symbol.") || name.starts_with("fragment."))
                        && content["text"].is_null()
                        && content["latex"].is_null()
                }
            },
            _ => false,
        };
        if !allowed {
            return false;
        }
    }
    if kind == "equation" {
        // A missing sign invalidates both representations. A value in either
        // primary field would otherwise appear as a verified quotation.
        let fields = ["text", "latex"];
        return fields
            .iter()
            .all(|&key| content[key].as_str().is_some_and(|s| !s.trim().is_empty()))
            || fields
                .iter()
                .all(|&key| content[key].is_null() && names.contains(key));
    }
    true
}

/// Keep the evidence intact and the quoted excerpt unchanged. Only verified
/// visual observations and explicitly attributed context affect lexical rank.
pub(super) fn project(block: &Value, evidence: &mut Value, body: &mut String) {
    let Some(attrs) = block.get("attributes") else {
        return;
    };
    evidence["attributes"] = attrs.clone();
    if block["content"]["kind"] != "figure" {
        return;
    }
    for attr in attrs.as_array().unwrap() {
        let status = match attr["status"].as_str() {
            Some("observed") => "Observed",
            Some("contextual") => "Contextual",
            _ => continue,
        };
        let ids = attr["sources"]
            .as_array()
            .unwrap()
            .iter()
            .filter_map(Value::as_str)
            .collect::<Vec<_>>()
            .join(", ");
        let name = attr["name"].as_str().unwrap();
        let value = attr["value"].as_str().unwrap();
        body.push_str(&format!("\n{status} {name} ({ids}) — {value}"));
    }
}
