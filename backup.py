"""Make a private, verified SQLite snapshot without importing the Flask app."""

import argparse
import os
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path


def backup(source, directory):
    source = Path(source).expanduser().resolve(strict=True)
    directory = Path(directory).expanduser().resolve()
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-%f")
    destination = directory / f"gateway-{stamp}.sqlite3"
    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as original:
        if not original.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='clients'"
        ).fetchone():
            raise ValueError("This file has no gateway clients table. Check DATABASE_PATH.")
        os.close(os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
        with closing(sqlite3.connect(destination)) as copy:
            original.backup(copy)
            if copy.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise RuntimeError("Backup verification failed. Stop before changing the application.")
    return destination


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--database", default=os.getenv("DATABASE_PATH", Path(__file__).parent / "instance/gateway.sqlite3")
    )
    parser.add_argument("--directory", default="~/gateway-backups")
    args = parser.parse_args()
    print("Verified backup", backup(args.database, args.directory))
