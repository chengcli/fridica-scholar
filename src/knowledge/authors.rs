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
    pub openalex_id: Option<String>,
    #[serde(default)]
    pub aliases: Vec<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Author {
    pub id: Uuid,
    pub revision: i64,
    pub name: String,
    pub orcid: Option<String>,
    pub openalex_id: Option<String>,
    pub aliases: Vec<String>,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct AuthorUpdate {
    pub expected_revision: i64,
    pub name: String,
    // An omitted identifier is unchanged. Only an explicit null clears it.
    #[serde(default, deserialize_with = "present_id")]
    pub orcid: Option<Option<String>>,
    #[serde(default, deserialize_with = "present_id")]
    pub openalex_id: Option<Option<String>>,
    #[serde(default)]
    pub aliases: Vec<String>,
}

fn present_id<'de, D: serde::Deserializer<'de>>(
    d: D,
) -> std::result::Result<Option<Option<String>>, D::Error> {
    Option::<String>::deserialize(d).map(Some)
}

#[derive(Debug, Copy, Clone, PartialEq, Eq, Serialize, Deserialize, sqlx::Type)]
#[serde(rename_all = "lowercase")]
#[sqlx(type_name = "text", rename_all = "lowercase")]
pub enum Status {
    Confirmed,
    Suggested,
    Rejected,
    Unlinked,
    Withdrawn,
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
pub(super) fn orcid(s: &str) -> Result<String> {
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
        let openalex = input
            .openalex_id
            .as_deref()
            .map(|s| super::openalex::id(s, 'A'))
            .transpose()?;
        let id = input.id.unwrap_or_else(Uuid::new_v4);
        if id.is_nil() {
            return Err(Error::Invalid("author UUID cannot be nil".into()));
        }
        let mut tx = self.pool.begin().await?;
        if openalex.is_some() || orcid.is_some() {
            super::discovery::lock_identities(&mut tx).await?;
        }
        let inserted = sqlx::query(
            "INSERT INTO scholar_authors(id,name,orcid,aliases,openalex_id)
            VALUES ($1,$2,$3,$4,$5) ON CONFLICT DO NOTHING",
        )
        .bind(id)
        .bind(&author_name)
        .bind(&orcid)
        .bind(&aliases)
        .bind(&openalex)
        .execute(&mut *tx)
        .await
        .map_err(|err| {
            if err.as_database_error().and_then(|e| e.constraint())
                == Some("scholar_entity_ids_pkey")
            {
                Error::Conflict("UUID already belongs to another Scholar record".into())
            } else {
                err.into()
            }
        })?
        .rows_affected();
        // A merged UUID is still reserved. Even an exact replay must not return
        // its old profile as an active person or silently edit the survivor.
        let mut rows = sqlx::query_scalar::<_, Json<Author>>(
            "SELECT to_jsonb(a) FROM scholar_authors a
             WHERE redirect_to IS NULL AND (id=$1 OR orcid=$2 OR openalex_id=$3) FOR SHARE",
        )
        .bind(id)
        .bind(&orcid)
        .bind(&openalex)
        .fetch_all(&mut *tx)
        .await?;
        let Some(Json(author)) = rows.pop() else {
            return Err(Error::Conflict("author UUID is retired".into()));
        };
        if !rows.is_empty()
            || input.id.is_some_and(|v| v != author.id)
            || author.name != author_name
            || author.orcid != orcid
            || author.openalex_id != openalex
            || author.aliases != aliases
        {
            return Err(Error::Conflict(
                "author identifier belongs to a different profile".into(),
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
            if author.orcid.is_some() || author.openalex_id.is_some() {
                super::discovery::claim_identity(&mut tx, &author).await?;
                super::discovery::refresh(&mut tx, author.id, None).await?;
            }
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
        let mut tx = self.pool.begin().await?;
        super::discovery::lock_identities(&mut tx).await?;
        let Json(mut author) = sqlx::query_scalar::<_, Json<Author>>(
            "SELECT to_jsonb(a) FROM scholar_authors a WHERE id=$1 AND redirect_to IS NULL FOR UPDATE",
        )
        .bind(id)
        .fetch_optional(&mut *tx)
        .await?
        .ok_or(Error::NotFound)?;
        let orcid = match input.orcid {
            None => author.orcid.clone(),
            Some(value) => value.as_deref().map(orcid).transpose()?,
        };
        let openalex = match input.openalex_id {
            None => author.openalex_id.clone(),
            Some(value) => value
                .as_deref()
                .map(|s| super::openalex::id(s, 'A'))
                .transpose()?,
        };
        if author.name == name
            && author.aliases == aliases
            && author.orcid == orcid
            && author.openalex_id == openalex
        {
            tx.commit().await?;
            return Ok(author);
        }
        if author.revision != input.expected_revision {
            return Err(Error::Conflict(
                "author changed, refresh the profile".into(),
            ));
        }
        // Publishing a verified edition holds a share lock on this profile.
        // Keep each published position tied to its reviewed ORCID.
        if author.orcid != orcid
            && sqlx::query_scalar::<_, bool>(
                "SELECT EXISTS(SELECT FROM scholar_article_authors
                 WHERE author_id=$1 AND verified_orcid IS DISTINCT FROM $2)",
            )
            .bind(id)
            .bind(&orcid)
            .fetch_one(&mut *tx)
            .await?
        {
            return Err(Error::Conflict(
                "correct verified catalogue authorships before changing this ORCID".into(),
            ));
        }
        // The profile row is locked here and when a source position is linked.
        if (author.orcid != orcid || author.openalex_id != openalex)
            && sqlx::query_scalar::<_, bool>(
                "SELECT EXISTS(SELECT FROM scholar_byline_entries b
                 WHERE author_id=$1 AND retired_at IS NULL AND NOT scholar_byline_matches(b,$2,$3))"
            ).bind(id).bind(&orcid).bind(&openalex).fetch_one(&mut *tx).await?
        {
            return Err(Error::Conflict("resolve conflicting verified byline links before changing identifiers".into()));
        }
        author.name = name;
        author.aliases = aliases;
        author.orcid = orcid;
        author.openalex_id = openalex;
        author.revision += 1;
        sqlx::query(
            "UPDATE scholar_authors SET name=$2,aliases=$3,orcid=$4,revision=$5,openalex_id=$6 WHERE id=$1",
        )
        .bind(id)
        .bind(&author.name)
        .bind(&author.aliases)
        .bind(&author.orcid)
        .bind(author.revision)
        .bind(&author.openalex_id)
        .execute(&mut *tx)
        .await
        .map_err(|err| {
            if err
                .as_database_error()
                .is_some_and(|e| e.is_unique_violation())
            {
                Error::Conflict("ORCID or OpenAlex ID belongs to another profile".into())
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
        super::discovery::claim_identity(&mut tx, &author).await?;
        super::discovery::profile_changed(&mut tx, author.id).await?;
        tx.commit().await?;
        Ok(author)
    }

    pub async fn author(&self, id: Uuid) -> Result<Author> {
        sqlx::query_scalar::<_, Json<Author>>(
            "SELECT to_jsonb(a) FROM scholar_authors a WHERE id=$1 AND redirect_to IS NULL",
        )
        .bind(id)
        .fetch_optional(&self.pool)
        .await?
        .map(|v| v.0)
        .ok_or(Error::NotFound)
    }

    pub async fn authors(&self) -> Result<Vec<Author>> {
        let rows = sqlx::query_scalar::<_, Json<Author>>(
            "SELECT to_jsonb(a) FROM scholar_authors a WHERE redirect_to IS NULL ORDER BY lower(name),id",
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
        if d.status == Status::Withdrawn {
            return Err(Error::Invalid(
                "only discovery can withdraw a stale suggestion".into(),
            ));
        }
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
                 WHERE p.id=$1 AND a.id=$2 AND a.redirect_to IS NULL FOR NO KEY UPDATE OF p,a",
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
            "INSERT INTO scholar_authorships(paper_id,author_id,status,revision,evidence,source)
            VALUES ($1,$2,$3,$4,$5,$6) ON CONFLICT(paper_id,author_id)
            DO UPDATE SET status=EXCLUDED.status, revision=EXCLUDED.revision,
                          evidence=EXCLUDED.evidence,score=NULL,source=EXCLUDED.source",
        )
        .bind(paper)
        .bind(author)
        .bind(link.status)
        .bind(link.revision)
        .bind(&d.evidence)
        .bind(actor)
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
        if d.status == Status::Confirmed || current.is_some_and(|v| v.0 == Status::Confirmed) {
            super::discovery::refresh(&mut tx, author, None).await?;
        }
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
