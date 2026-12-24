"""Back up a dedicated Scholar database or restore it to a new database.

Use libpq settings (PGHOST, PGPORT, PGUSER and a password file or PGPASSWORD).
Run with PostgreSQL client tools on PATH. Restore needs CREATEDB permission.

    PGDATABASE=scholar python3 scripts/backup.py backup scholar.dump
    PGDATABASE=restored python3 scripts/backup.py restore scholar.dump

The archive contains all data in the database. Keep it private and restore only
trusted archives. The restoring role owns the new objects. Reapply any grants
separately. A failed restore leaves its newly created database for inspection.
"""

import argparse
import os
import re
import subprocess
import tempfile
from pathlib import Path


def backup(path: Path) -> None:
    if path.exists() or path.is_symlink():
        raise SystemExit("Backup destination already exists.")
    subprocess.run(
        ["psql", "-Xqw", "-v", "ON_ERROR_STOP=1", "-c", "SELECT 1 FROM scholar_papers LIMIT 0"],
        stdout=subprocess.DEVNULL,
        check=True,
    )
    # Publish only a complete archive. A concurrent backup cannot overwrite it.
    with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
        archive = Path(tmp) / "scholar.dump"
        subprocess.run(["pg_dump", "-w", "-Fc", "-f", archive], check=True)
        os.link(archive, path)


def restore(path: Path, database: str) -> None:
    subprocess.run(
        ["pg_restore", "--list", path.absolute()],
        stdout=subprocess.DEVNULL,
        check=True,
    )
    # createdb fails if the requested name is already in use, even if empty.
    subprocess.run(["createdb", "-w", "--template=template0", database], check=True)
    subprocess.run(
        [
            "pg_restore",
            "-w",
            "--exit-on-error",
            "--single-transaction",
            "--no-owner",
            "--no-privileges",
            "--dbname",
            database,
            path.absolute(),
        ],
        check=True,
    )


if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("action", choices=["backup", "restore"])
    parser.add_argument("archive", type=Path)
    args = parser.parse_args()
    database = os.getenv("PGDATABASE", "")
    if not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_-]{0,62}", database):
        parser.error("Set PGDATABASE to a simple database name, without connection details.")
    try:
        if args.action == "backup":
            backup(args.archive)
        else:
            restore(args.archive, database)
    except subprocess.CalledProcessError as error:
        raise SystemExit(f"{error.cmd[0]} failed.") from None
    except OSError as error:
        raise SystemExit(str(error)) from None
