//! Validate the producer-independent format before deriving any searchable rows.
use super::*;
use std::{collections::HashMap, io::Cursor, sync::LazyLock};

static SCHEMA: LazyLock<jsonschema::Validator> = LazyLock::new(|| {
    let schema = serde_json::from_str(include_str!(
        "../../../python/fridica_scholar/p4/document.schema.json"
    ))
    .expect("embedded article schema");
    jsonschema::validator_for(&schema).expect("valid article schema")
});

fn malformed() -> Error {
    invalid("invalid or incomplete article bundle")
}

// serde_json::Value normally resolves duplicate keys by keeping the last one.
// Reject ambiguous inputs before interpreting a producer's original bytes.
struct Unique(Value);
impl<'de> Deserialize<'de> for Unique {
    fn deserialize<D: serde::Deserializer<'de>>(d: D) -> std::result::Result<Self, D::Error> {
        use serde::de::{Error as _, MapAccess, SeqAccess, Visitor};
        struct Strict;
        impl<'de> Visitor<'de> for Strict {
            type Value = Unique;
            fn expecting(&self, f: &mut std::fmt::Formatter) -> std::fmt::Result {
                f.write_str("JSON without duplicate keys or NUL")
            }
            fn visit_bool<E>(self, v: bool) -> std::result::Result<Unique, E> {
                Ok(Unique(v.into()))
            }
            fn visit_i64<E>(self, v: i64) -> std::result::Result<Unique, E> {
                Ok(Unique(v.into()))
            }
            fn visit_u64<E>(self, v: u64) -> std::result::Result<Unique, E> {
                Ok(Unique(v.into()))
            }
            fn visit_f64<E>(self, v: f64) -> std::result::Result<Unique, E> {
                Ok(Unique(v.into()))
            }
            fn visit_unit<E>(self) -> std::result::Result<Unique, E> {
                Ok(Unique(Value::Null))
            }
            fn visit_str<E: serde::de::Error>(self, v: &str) -> std::result::Result<Unique, E> {
                if v.contains('\0') {
                    return Err(E::custom("NUL"));
                }
                Ok(Unique(v.into()))
            }
            fn visit_seq<A: SeqAccess<'de>>(
                self,
                mut a: A,
            ) -> std::result::Result<Unique, A::Error> {
                let mut items = vec![];
                while let Some(Unique(item)) = a.next_element()? {
                    items.push(item);
                }
                Ok(Unique(Value::Array(items)))
            }
            fn visit_map<A: MapAccess<'de>>(
                self,
                mut a: A,
            ) -> std::result::Result<Unique, A::Error> {
                let mut out = serde_json::Map::new();
                while let Some(key) = a.next_key::<String>()? {
                    if key.contains('\0') || out.contains_key(&key) {
                        return Err(A::Error::custom("invalid key"));
                    }
                    out.insert(key, a.next_value::<Unique>()?.0);
                }
                Ok(Unique(Value::Object(out)))
            }
        }
        d.deserialize_any(Strict)
    }
}

pub(super) fn manifest(data: &[u8], source: &str, receipt: &Value) -> Result<Value> {
    if receipt["manifest_sha256"] != digest(data) {
        return Err(malformed());
    }
    let Unique(doc) = serde_json::from_slice(data).map_err(|_| malformed())?;
    if doc["source_sha256"] != source
        || doc["page_count"] != receipt["page_count"]
        || doc["pages"]
            .as_array()
            .is_none_or(|a| Some(a.len() as u64) != doc["page_count"].as_u64())
        || !SCHEMA.is_valid(&doc)
    {
        return Err(malformed());
    }
    let mut previous = HashMap::new();
    let mut count = 0;
    for (i, page) in doc["pages"].as_array().unwrap().iter().enumerate() {
        let n = i + 1;
        if page["number"] != n
            || !(page["state"] == "ok" || page["state"] == "blank")
            || page["raster"]["path"] != format!("pages/{n:04}.png")
        {
            return Err(malformed());
        }
        for (b, block) in page["blocks"].as_array().unwrap().iter().enumerate() {
            count += 1;
            let id = format!("p{n}b{}", b + 1);
            let content = &block["content"];
            let kind = content["kind"].as_str().unwrap();
            let bounds = &block["bbox_pt"];
            let [x, y, right, bottom] = [0, 1, 2, 3].map(|idx| bounds[idx].as_f64().unwrap());
            if count > 50000
                || block["id"] != id
                || x >= right
                || y >= bottom
                || right > page["width_pt"].as_f64().unwrap()
                || bottom > page["height_pt"].as_f64().unwrap()
                || block["continues"]
                    .as_str()
                    .is_some_and(|c| previous.remove(c) != Some(kind))
                || (kind == "equation"
                    && ["text", "latex"]
                        .iter()
                        .any(|&key| content[key].as_str().is_none_or(|v| v.trim().is_empty())))
                || (kind == "text" && content["text"].as_str().unwrap().contains("[unreadable]"))
            {
                return Err(malformed());
            }
            previous.insert(id, kind);
            if kind == "table" {
                table(content)?;
            }
        }
    }
    if count == 0 {
        return Err(malformed());
    }
    Ok(doc)
}

fn table(content: &Value) -> Result<()> {
    fn index(v: &Value) -> Result<usize> {
        v.as_u64()
            .filter(|i| (1..=1_000_000).contains(i))
            .map(|i| i as usize)
            .ok_or_else(malformed)
    }
    let rows = index(&content["rows"])?;
    let cols = index(&content["columns"])?;
    if rows > 1_000_000 / cols {
        return Err(malformed());
    }
    let mut seen = vec![false; rows * cols];
    for cell in content["cells"].as_array().unwrap() {
        let r = index(&cell["row"])? - 1;
        let c = index(&cell["column"])? - 1;
        let end = r + cell.get("row_span").map(index).transpose()?.unwrap_or(1);
        let width = cell.get("column_span").map(index).transpose()?.unwrap_or(1);
        if end > rows || c + width > cols || cell["text"].is_null() {
            return Err(malformed());
        }
        for row in r..end {
            let start = row * cols + c;
            let span = &mut seen[start..start + width];
            if span.contains(&true) {
                return Err(malformed());
            }
            span.fill(true);
        }
    }
    if seen.contains(&false) {
        return Err(malformed());
    }
    Ok(())
}

pub(super) fn verify_png(data: &[u8], page: &Value) -> Result<()> {
    let raster = &page["raster"];
    if raster["sha256"] != digest(data) {
        return Err(malformed());
    }
    let mut reader = png::Decoder::new(Cursor::new(data))
        .read_info()
        .map_err(|_| malformed())?;
    let info = reader.info();
    let (w, h) = (
        page["width_pt"].as_f64().unwrap(),
        page["height_pt"].as_f64().unwrap(),
    );
    if raster["width_px"] != info.width
        || raster["height_px"] != info.height
        || u64::from(info.width) * u64::from(info.height) > 32_000_000
        || (f64::from(info.width) * h - f64::from(info.height) * w).abs() > w.max(h)
        || info.color_type != png::ColorType::Rgb
        || info.bit_depth != png::BitDepth::Eight
        || info.trns.is_some()
        || info.animation_control.is_some()
    {
        return Err(malformed());
    }
    // Decode row by row so admitting a large page doesn't require a second raster in RAM.
    while reader.next_row().map_err(|_| malformed())?.is_some() {}
    reader.finish().map_err(|_| malformed())
}

fn projection(content: &Value) -> String {
    // Excerpts contain transcriptions only. A generated figure description
    // is available to the encoder, never presented as a source quotation.
    let mut parts = vec![];
    for key in ["label", "caption", "text", "latex"] {
        if let Some(text) = content[key].as_str() {
            parts.push(text);
        }
    }
    if let Some(labels) = content["labels"].as_array() {
        parts.extend(labels.iter().filter_map(Value::as_str));
    }
    if let Some(cells) = content["cells"].as_array() {
        parts.extend(cells.iter().filter_map(|c| c["text"].as_str()));
    }
    parts.join(" ")
}

// Preserve the actual words at the join without fabricating a continuous
// quotation. The two verbatim slices share the original 2,048-character limit.
fn excerpts(text: &str, continued: bool) -> (&str, Option<&str>) {
    let Some((end, _)) = text.char_indices().nth(2048) else {
        return (text, None);
    };
    if !continued {
        return (&text[..end], None);
    }
    let (head_end, _) = text[..end].char_indices().nth_back(511).unwrap();
    let (tail_start, _) = text.char_indices().nth_back(511).unwrap();
    (&text[..head_end], Some(&text[tail_start..]))
}

async fn units(tx: &mut Tx<'_>, grant: &Grant, id: Uuid, rows: &[Value]) -> Result<()> {
    sqlx::query(
        "INSERT INTO scholar_units (scope,parse_id,unit_id,kind,evidence,document)
        SELECT $1,$2,u.unit_id,u.kind,u.evidence,to_tsvector('simple',u.body)
        FROM jsonb_to_recordset($3) AS u(unit_id text, kind text, evidence jsonb, body text)",
    )
    .bind(&grant.scope)
    .bind(id)
    .bind(sqlx::types::Json(rows))
    .execute(&mut **tx)
    .await?;
    Ok(())
}

pub(super) async fn project(tx: &mut Tx<'_>, grant: &Grant, id: Uuid, doc: &Value) -> Result<()> {
    let paragraphs = super::super::paragraphs::paragraph_context(doc);
    units(
        tx,
        grant,
        id,
        &[json!({"unit_id":"article","kind":"article","body":""})],
    )
    .await?;
    for page in doc["pages"].as_array().unwrap() {
        if page["state"] == "blank" {
            continue;
        }
        let n = &page["number"];
        let mut rows = vec![];
        let mut style = String::new();
        let mut evidence = |unit: &str, kind: &str, bbox: &Value, body: String| {
            let context = paragraphs.get(unit);
            let (excerpt, tail) = excerpts(&body, context.is_some_and(|c| c.has_after()));
            let mut region = json!({"unit_id":unit,"kind":kind,"page":n,"bbox_pt":bbox,
                "width_pt":page["width_pt"],"height_pt":page["height_pt"],
                "raster":page["raster"],"excerpt":excerpt});
            // Index both sides of a split sentence. Keep the quoted excerpt
            // and its rectangle specific to the hit, with separate citations
            // for the surrounding text.
            if let Some(tail) = tail {
                region["excerpt_tail"] = json!(tail);
            }
            let body = if let Some(context) = context {
                region["context"] = json!(context);
                context.with_text(&body)
            } else {
                body
            };
            rows.push(json!({"unit_id":unit,"kind":kind,"body":body,"evidence":region}));
        };
        for block in page["blocks"].as_array().unwrap() {
            let content = &block["content"];
            style.push_str(&format!(
                "{} {} {}\n",
                content["role"], block["style"], block["bbox_pt"]
            ));
            evidence(
                block["id"].as_str().unwrap(),
                content["kind"].as_str().unwrap(),
                &block["bbox_pt"],
                projection(content),
            );
        }
        evidence(&format!("style:{n}"), "style", &Value::Null, style);
        evidence(&format!("page:{n}"), "page", &Value::Null, String::new());
        for chunk in rows.chunks(128) {
            units(tx, grant, id, chunk).await?;
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn long_excerpt_keeps_the_join_and_marks_the_gap_between_slices() {
        let text = format!("{}x{}", "α".repeat(1536), "β".repeat(512));
        let (start, end) = excerpts(&text, true);
        assert_eq!(start, "α".repeat(1536));
        assert_eq!(end.unwrap(), "β".repeat(512));
        let prefix = text.chars().take(2048).collect::<String>();
        assert_eq!(excerpts(&text, false), (prefix.as_str(), None));
        assert_eq!(excerpts(&prefix, true), (prefix.as_str(), None));
    }

    #[test]
    fn ambiguous_and_unstorable_json() {
        assert!(serde_json::from_str::<Unique>(r#"[{"a":1,"\u0061":2}]"#).is_err());
        assert!(serde_json::from_str::<Unique>(r#"{"value":"\u0000"}"#).is_err());
    }

    #[test]
    fn reference_bundle_and_corruptions() {
        let data = include_bytes!("../../../docs/p4/example/out/document.json");
        let receipt: Value =
            serde_json::from_str(include_str!("../../../docs/p4/example/receipt.json")).unwrap();
        let doc: Value = serde_json::from_slice(data).unwrap();
        let source = doc["source_sha256"].as_str().unwrap();
        manifest(data, source, &receipt).unwrap();
        let png = include_bytes!("../../../docs/p4/example/out/pages/0001.png");
        verify_png(png, &doc["pages"][0]).unwrap();
        let mut changed = doc.clone();
        changed["pages"][0]["blocks"][5]["content"]["cells"][1]["column"] = json!(1);
        let bad = serde_json::to_vec(&changed).unwrap();
        let mut updated = receipt;
        updated["manifest_sha256"] = json!(digest(&bad));
        assert!(manifest(&bad, source, &updated).is_err());
        let truncated = &png[..png.len() / 2];
        changed["pages"][0]["raster"]["sha256"] = json!(digest(truncated));
        assert!(verify_png(truncated, &changed["pages"][0]).is_err());
    }
}
