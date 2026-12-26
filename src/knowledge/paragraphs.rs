//! Reading context for both the search index and the Python embedding worker.
//! Keep the original manifest and each block's citation coordinates intact.
use serde::Serialize;
use serde_json::Value;
use std::collections::{HashMap, HashSet};

// Bound additional text per side, even on a long chain of continuations.
const CONTEXT_CHARS: usize = 512;

#[derive(Default, Serialize)]
pub struct Context<'a> {
    #[serde(skip_serializing_if = "Option::is_none")]
    before: Option<Fragment<'a>>,
    #[serde(skip_serializing_if = "Option::is_none")]
    after: Option<Fragment<'a>>,
}

#[derive(Serialize)]
struct Fragment<'a> {
    unit_id: &'a str,
    page: u64,
    bbox_pt: [f64; 4],
    excerpt: &'a str,
    inferred: bool,
}

impl Context<'_> {
    pub(super) fn has_after(&self) -> bool {
        self.after.is_some()
    }

    pub(super) fn with_text(&self, text: &str) -> String {
        [
            self.before.as_ref().map(|f| f.excerpt),
            Some(text),
            self.after.as_ref().map(|f| f.excerpt),
        ]
        .into_iter()
        .flatten()
        .collect::<Vec<_>>()
        .join(" ")
    }
}

#[derive(Clone, Copy)]
struct Paragraph<'a> {
    id: &'a str,
    page: u64,
    bounds: [f64; 4],
    text: &'a str,
    role: &'a str,
}

impl<'a> Paragraph<'a> {
    fn read(page: &Value, block: &'a Value) -> Option<Self> {
        let content = &block["content"];
        let role = content["role"].as_str()?;
        if content["kind"] != "text" || !matches!(role, "paragraph" | "abstract") {
            return None;
        }
        let b = &block["bbox_pt"];
        Some(Self {
            id: block["id"].as_str()?,
            page: page["number"].as_u64()?,
            bounds: [
                b[0].as_f64()?,
                b[1].as_f64()?,
                b[2].as_f64()?,
                b[3].as_f64()?,
            ],
            text: content["text"].as_str()?.trim(),
            role,
        })
    }

    fn fragment(self, before: bool, inferred: bool) -> Fragment<'a> {
        let mut indices = self.text.char_indices();
        let excerpt = if before {
            indices
                .nth_back(CONTEXT_CHARS - 1)
                .map_or(self.text, |(i, _)| &self.text[i..])
        } else {
            indices
                .nth(CONTEXT_CHARS)
                .map_or(self.text, |(i, _)| &self.text[..i])
        };
        Fragment {
            unit_id: self.id,
            page: self.page,
            bbox_pt: self.bounds,
            excerpt,
            inferred,
        }
    }

    // Older producers split paragraphs at column boundaries without marking
    // them. Require a layout break AND evidence of an unfinished sentence.
    fn flows_into(self, next: Self, across_float: bool) -> bool {
        let [left, _, right, bottom] = self.bounds;
        let [x, y, end, _] = next.bounds;
        let column = right <= x && y < bottom;
        let below = across_float && bottom <= y && left < end && x < right;
        (column || below)
            && self.role == next.role
            && self
                .text
                .ends_with(|c: char| c.is_alphanumeric() || c == ',')
            && next
                .text
                .starts_with(|c: char| c.is_lowercase() || c.is_ascii_digit())
    }
}

/// Extract bounded neighboring fragments from an already validated article.
/// Explicit links take precedence at both ends, even across page boundaries.
pub fn paragraph_context(doc: &Value) -> HashMap<&str, Context<'_>> {
    let pages = doc["pages"].as_array().into_iter().flatten();
    let explicit: HashSet<_> = pages
        .clone()
        .flat_map(|page| page["blocks"].as_array().into_iter().flatten())
        .filter_map(|b| b["continues"].as_str())
        .collect();
    let mut context: HashMap<&str, Context<'_>> = HashMap::new();
    let mut seen = HashMap::new();
    for page in pages {
        let mut previous: Option<Paragraph> = None;
        let mut across_float = false;
        for block in page["blocks"].as_array().into_iter().flatten() {
            let Some(current) = Paragraph::read(page, block) else {
                let content = &block["content"];
                if matches!(content["kind"].as_str(), Some("figure" | "table")) {
                    across_float = true;
                } else if !(across_float && content["role"] == "footnote") {
                    // Headings, lists, equations and references end the flow.
                    previous = None;
                    across_float = false;
                }
                continue;
            };
            let link = block["continues"].as_str();
            let prior = match link {
                Some(id) => seen.get(id).copied(),
                None => previous
                    .filter(|p| !explicit.contains(p.id) && p.flows_into(current, across_float)),
            };
            if let Some(prior) = prior.filter(|p| p.role == current.role) {
                context.entry(prior.id).or_default().after =
                    Some(current.fragment(false, link.is_none()));
                context.entry(current.id).or_default().before =
                    Some(prior.fragment(true, link.is_none()));
            }
            if explicit.contains(current.id) {
                seen.insert(current.id, current);
            }
            previous = Some(current);
            across_float = false;
        }
    }
    context
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn paragraph(id: &str, text: &str, bounds: [u16; 4]) -> Value {
        json!({"id":id, "bbox_pt":bounds,
            "content":{"kind":"text","role":"paragraph","text":text}})
    }

    #[test]
    fn infer_only_across_a_layout_break_with_an_unfinished_sentence() {
        let left = paragraph("p1b1", "The waves", [10, 600, 200, 700]);
        let right = paragraph("p1b2", "carry energy.", [230, 10, 420, 90]);
        let mut doc = json!({"pages":[{"number":1,"blocks":[left,right]}]});
        let context = paragraph_context(&doc);
        assert_eq!(
            context["p1b1"].with_text("The waves"),
            "The waves carry energy."
        );
        let prev = context["p1b2"].before.as_ref().unwrap();
        assert!(prev.inferred);
        assert_eq!(prev.unit_id, "p1b1");
        assert_eq!(prev.bbox_pt, [10., 600., 200., 700.]);

        for (a, b) in [
            ("Done.", "next"),
            ("End?”", "next"),
            ("unfinished", "Introduction"),
        ] {
            let mut other = doc.clone();
            other["pages"][0]["blocks"][0]["content"]["text"] = json!(a);
            other["pages"][0]["blocks"][1]["content"]["text"] = json!(b);
            assert!(paragraph_context(&other).is_empty());
        }
        for barrier in [
            json!({"kind":"text","role":"heading"}),
            json!({"kind":"text","role":"reference"}),
            json!({"kind":"equation"}),
        ] {
            let other = json!({"pages":[{"number":1,"blocks":[left,{"content":barrier},right]}]});
            assert!(paragraph_context(&other).is_empty());
        }
        doc["pages"][0]["blocks"][1]["bbox_pt"] = json!([10, 710, 200, 730]);
        assert!(paragraph_context(&doc).is_empty());
    }

    #[test]
    fn explicit_links_win_and_long_chains_have_bounded_unicode_context() {
        let a = paragraph("p1b1", &"α".repeat(700), [10, 600, 200, 700]);
        let other = paragraph("p1b2", "unrelated", [230, 10, 420, 90]);
        let mut b = paragraph("p2b1", "middle", [10, 20, 200, 60]);
        b["continues"] = json!("p1b1");
        let mut c = paragraph("p2b2", &"δ".repeat(700), [10, 100, 200, 120]);
        c["continues"] = json!("p2b1");
        let doc = json!({"pages":[{"number":1,"blocks":[a,other]},{"number":2,"blocks":[b,c]}]});
        let context = paragraph_context(&doc);
        assert!(!context.contains_key("p1b2"));
        let middle = &context["p2b1"];
        let prev = middle.before.as_ref().unwrap();
        assert!(!prev.inferred);
        assert_eq!(prev.page, 1);
        assert_eq!(
            middle.with_text("middle"),
            format!(
                "{} middle {}",
                "α".repeat(CONTEXT_CHARS),
                "δ".repeat(CONTEXT_CHARS)
            )
        );
    }

    #[test]
    fn table_and_notes_stay_out_of_the_continued_sentence() {
        let a = paragraph("p1b1", "The results for", [10, 15, 200, 40]);
        let b = paragraph("p1b4", "both groups agree.", [10, 400, 200, 500]);
        let doc = json!({"pages":[{"number":1,"blocks":[a,
            {"content":{"kind":"table"}},
            {"content":{"kind":"text","role":"footnote","text":"Note."}},b]}]});
        let context = paragraph_context(&doc);
        assert_eq!(context.len(), 2);
        assert_eq!(
            context["p1b4"].with_text("both groups agree."),
            "The results for both groups agree."
        );
    }
}
