use super::{Error, Result, Store};
use serde::{Deserialize, Serialize};
use serde_json::json;
use sqlx::types::Json;
use uuid::Uuid;

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct AuthorInput {
    /// Supply a stable client-generated UUID to make creation retryable.
    pub id: Option<Uuid>,
    pub name: String,
    pub orcid: Option<String>,
    #[serde(default)]
    pub aliases: Vec<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Author {
    pub id: Uuid,
    pub revision: i64,
    pub name: String,
    pub orcid: Option<String>,
    pub aliases: Vec<String>,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct AuthorUpdate {
    pub expected_revision: i64,
    pub name: String,
    pub orcid: Option<String>,
    #[serde(default)]
    pub aliases: Vec<String>,
}

#[derive(Debug, Copy, Clone, PartialEq, Eq, Serialize, Deserialize, sqlx::Type)]
#[serde(rename_all = "lowercase")]
#[sqlx(type_name = "text", rename_all = "lowercase")]
pub enum Status {
    Confirmed,
    Suggested,
    Rejected,
    Unlinked,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Decision {
    pub status: Status,
    pub expected_revision: i64,
    pub evidence: Option<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Link {
    pub id: Uuid,
    pub name: String,
    pub revision: i64,
    pub status: Status,
}

fn name(s: &str) -> Result<String> {
    let s = s.trim();
    if s.is_empty() || s.len() > 512 || s.chars().any(char::is_control) {
        return Err(Error::Invalid(
            "provide a nonempty author name or alias".into(),
        ));
    }
    Ok(s.to_owned())
}

// ORCID iDs use an ISO 7064 MOD 11-2 check digit. Do not merge by display name.
fn orcid(s: &str) -> Result<String> {
    let raw = s
        .trim()
        .strip_prefix("https://orcid.org/")
        .unwrap_or(s.trim());
    let digits = raw.replace('-', "").to_ascii_uppercase();
    let invalid = || Error::Invalid("invalid ORCID".into());
    if digits.len() != 16 || !digits.is_ascii() || !digits[..15].bytes().all(|b| b.is_ascii_digit())
    {
        return Err(invalid());
    }
    let total = digits[..15]
        .bytes()
        .fold(0u32, |n, b| (n + u32::from(b - b'0')) * 2);
    let check = b"0123456789X"[((12 - total % 11) % 11) as usize];
    if digits.as_bytes()[15] != check {
        return Err(invalid());
    }
    let formatted = format!(
        "{}-{}-{}-{}",
        &digits[..4],
        &digits[4..8],
        &digits[8..12],
        &digits[12..]
    );
    if raw.len() != 16 && !formatted.eq_ignore_ascii_case(raw) {
        return Err(invalid());
    }
    Ok(formatted)
}

fn aliases(input: &[String]) -> Result<Vec<String>> {
    let mut aliases = input.iter().map(|a| name(a)).collect::<Result<Vec<_>>>()?;
    aliases.sort_unstable();
    aliases.dedup();
    Ok(aliases)
}

impl Store {
    pub async fn create_author(&self, input: AuthorInput, actor: &str) -> Result<Author> {
        let author_name = name(&input.name)?;
        let aliases = aliases(&input.aliases)?;
        let orcid = input.orcid.as_deref().map(orcid).transpose()?;
        let id = input.id.unwrap_or_else(Uuid::new_v4);
        let mut tx = self.pool.begin().await?;
        let inserted = sqlx::query(
            "INSERT INTO scholar_authors(id,name,orcid,aliases)
            VALUES ($1,$2,$3,$4) ON CONFLICT DO NOTHING",
        )
        .bind(id)
        .bind(&author_name)
        .bind(&orcid)
        .bind(&aliases)
        .execute(&mut *tx)
        .await?
        .rows_affected();
        let mut rows = sqlx::query_scalar::<_, Json<Author>>(
            "SELECT to_jsonb(a) FROM scholar_authors a WHERE id=$1 OR orcid=$2",
        )
        .bind(id)
        .bind(&orcid)
        .fetch_all(&mut *tx)
        .await?;
        let Some(Json(author)) = rows.pop() else {
            return Err(Error::NotFound);
        };
        if !rows.is_empty()
            || input.id.is_some_and(|v| v != author.id)
            || author.name != author_name
            || author.orcid != orcid
            || author.aliases != aliases
        {
            return Err(Error::Conflict(
                "author ID or ORCID belongs to a different profile".into(),
            ));
        }
        if inserted > 0 {
            sqlx::query(
                "INSERT INTO scholar_events(actor,action,entity_id,details)
                        VALUES ($1,'author.created',$2,$3)",
            )
            .bind(actor)
            .bind(id)
            .bind(Json(&author))
            .execute(&mut *tx)
            .await?;
        }
        tx.commit().await?;
        Ok(author)
    }

    pub async fn update_author(
        &self,
        id: Uuid,
        input: AuthorUpdate,
        actor: &str,
    ) -> Result<Author> {
        let name = name(&input.name)?;
        let aliases = aliases(&input.aliases)?;
        let orcid = input.orcid.as_deref().map(orcid).transpose()?;
        let mut tx = self.pool.begin().await?;
        let Json(mut author) = sqlx::query_scalar::<_, Json<Author>>(
            "SELECT to_jsonb(a) FROM scholar_authors a WHERE id=$1 FOR UPDATE",
        )
        .bind(id)
        .fetch_optional(&mut *tx)
        .await?
        .ok_or(Error::NotFound)?;
        if author.name == name && author.aliases == aliases && author.orcid == orcid {
            tx.commit().await?;
            return Ok(author);
        }
        if author.revision != input.expected_revision {
            return Err(Error::Conflict(
                "author changed, refresh the profile".into(),
            ));
        }
        author.name = name;
        author.aliases = aliases;
        author.orcid = orcid;
        author.revision += 1;
        sqlx::query(
            "UPDATE scholar_authors SET name=$2,aliases=$3,orcid=$4,revision=$5 WHERE id=$1",
        )
        .bind(id)
        .bind(&author.name)
        .bind(&author.aliases)
        .bind(&author.orcid)
        .bind(author.revision)
        .execute(&mut *tx)
        .await
        .map_err(|err| {
            if err
                .as_database_error()
                .is_some_and(|e| e.is_unique_violation())
            {
                Error::Conflict("ORCID belongs to another profile".into())
            } else {
                err.into()
            }
        })?;
        sqlx::query(
            "INSERT INTO scholar_events(actor,action,entity_id,details)
                     VALUES ($1,'author.updated',$2,$3)",
        )
        .bind(actor)
        .bind(id)
        .bind(Json(&author))
        .execute(&mut *tx)
        .await?;
        tx.commit().await?;
        Ok(author)
    }

    pub async fn authors(&self) -> Result<Vec<Author>> {
        let rows = sqlx::query_scalar::<_, Json<Author>>(
            "SELECT to_jsonb(a) FROM scholar_authors a ORDER BY lower(name),id",
        )
        .fetch_all(&self.pool)
        .await?;
        Ok(rows.into_iter().map(|r| r.0).collect())
    }

    /// Serialize decisions on the paper even if the authorship does not yet
    /// exist. Retain the revision after unlink so delayed retries cannot resurrect it.
    pub async fn decide(
        &self,
        paper: Uuid,
        author: Uuid,
        d: Decision,
        actor: &str,
    ) -> Result<Link> {
        if d.expected_revision < 0
            || d.evidence
                .as_ref()
                .is_some_and(|s| s.trim().is_empty() || s.len() > 8192 || s.contains('\0'))
        {
            return Err(Error::Invalid("invalid revision or evidence".into()));
        }
        if d.status == Status::Suggested && d.evidence.is_none() {
            return Err(Error::Invalid("suggestions require evidence".into()));
        }
        let mut tx = self.pool.begin().await?;
        let name: String = sqlx::query_scalar(
            "SELECT a.name FROM scholar_papers p, scholar_authors a
                 WHERE p.id=$1 AND a.id=$2 FOR UPDATE OF p",
        )
        .bind(paper)
        .bind(author)
        .fetch_optional(&mut *tx)
        .await?
        .ok_or(Error::NotFound)?;
        let current: Option<(Status, i64, Option<String>)> = sqlx::query_as(
            "SELECT status,revision,evidence FROM scholar_authorships WHERE paper_id=$1 AND author_id=$2",
        )
        .bind(paper)
        .bind(author)
        .fetch_optional(&mut *tx)
        .await?;
        let revision = current.as_ref().map_or(0, |r| r.1);
        if let Some((status, _, evidence)) = &current {
            if *status == d.status {
                if *evidence != d.evidence {
                    return Err(Error::Conflict(
                        "decision already has different evidence".into(),
                    ));
                }
                tx.commit().await?;
                return Ok(Link {
                    id: author,
                    name,
                    status: d.status,
                    revision,
                });
            }
        }
        if d.expected_revision != revision || (current.is_some() && d.status == Status::Suggested) {
            return Err(Error::Conflict(
                "authorship changed or has a human decision, refresh the paper".into(),
            ));
        }
        if current.is_none() && d.status == Status::Unlinked {
            return Err(Error::NotFound);
        }
        let link = Link {
            id: author,
            name,
            status: d.status,
            revision: revision + 1,
        };
        sqlx::query(
            "INSERT INTO scholar_authorships(paper_id,author_id,status,revision,evidence)
            VALUES ($1,$2,$3,$4,$5) ON CONFLICT(paper_id,author_id)
            DO UPDATE SET status=EXCLUDED.status, revision=EXCLUDED.revision,
                          evidence=EXCLUDED.evidence",
        )
        .bind(paper)
        .bind(author)
        .bind(link.status)
        .bind(link.revision)
        .bind(&d.evidence)
        .execute(&mut *tx)
        .await?;
        sqlx::query(
            "INSERT INTO scholar_events(actor,action,entity_id,details)
                 VALUES ($1,'authorship.changed',$2,$3)",
        )
        .bind(actor)
        .bind(paper)
        .bind(json!({"link":link,"evidence":d.evidence}))
        .execute(&mut *tx)
        .await?;
        tx.commit().await?;
        Ok(link)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn validates_orcid_check_digit() {
        assert_eq!(
            orcid("https://orcid.org/0000-0002-1825-0097").unwrap(),
            "0000-0002-1825-0097"
        );
        assert_eq!(orcid("000000021694233x").unwrap(), "0000-0002-1694-233X");
        assert!(orcid("0000-0002-1825-0090").is_err());
        assert!(orcid("bad").is_err());
    }
}
