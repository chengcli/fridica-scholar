#!/bin/sh
# Run as the local scholar user. Keep the private bucket name separate from the key.
set -eu
umask 077
case "${SCHOLAR_BACKUP_BUCKET:-}" in
    ''|*[!a-z0-9.-]*)
        echo "Set SCHOLAR_BACKUP_BUCKET to an S3 bucket name." >&2
        exit 1
        ;;
esac

cd "$(dirname "$0")/../.."
export PGHOST=/var/run/postgresql PGPORT=5432 PGUSER=scholar PGDATABASE=scholar
work=$(mktemp -d "${TMPDIR:-/var/tmp}/fridica-scholar.XXXXXXXXXX")
trap 'rm -rf -- "$work"' EXIT
trap 'exit 1' INT HUP TERM

archive="$work/scholar.dump"
python3 scripts/backup.py backup "$archive"
pg_restore --list "$archive" >/dev/null

stamp=$(date -u +%Y%m%dT%H%M%SZ)
key="fridica-scholar/$stamp-${work##*.}.dump"
# The CLI can include credential-provider errors in its diagnostics.
if ! aws s3 cp "$archive" "s3://$SCHOLAR_BACKUP_BUCKET/$key" --sse AES256 >/dev/null 2>&1; then
    echo "Scholar backup upload failed. Check AWS CLI, credentials and bucket access." >&2
    exit 1
fi
printf 'Uploaded %s\n' "$key"
