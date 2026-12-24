"""Pre-migration snapshots. Backups must succeed before schema/data changes."""
import json
import os
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path

import config
from security import credential_cipher

TABLES = ("tracked_courses", "activation_keys", "activated_users", "bot_settings", "bot_users", "user_sis_accounts")


def backup_sqlite() -> Path | None:
    source = Path(config.DATABASE_PATH)
    if not source.exists() or source.stat().st_size == 0:
        return None
    config.DATABASE_BACKUP_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = config.DATABASE_BACKUP_DIR / ("sqlite-" + datetime.now().strftime("%Y%m%d-%H%M%S-%f") + ".db")
    os.close(os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    # SQLite's backup API also includes committed WAL contents.
    with closing(sqlite3.connect(str(source))) as src, closing(sqlite3.connect(str(target))) as dst:
        src.backup(dst)
        if dst.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise RuntimeError("Database backup integrity check failed; migration stopped.")
    os.chmod(target, 0o600)
    return target


def backup_postgres(cursor) -> Path | None:
    snapshot = {}
    for table in TABLES:
        cursor.execute("SELECT to_regclass(%s) AS table_name", (table,))
        row = cursor.fetchone()
        if row and row["table_name"]:
            cursor.execute('SELECT * FROM "' + table + '"')
            snapshot[table] = [dict(row) for row in cursor.fetchall()]
    if not snapshot:
        return None
    payload = json.dumps(snapshot, ensure_ascii=False, default=str).encode("utf-8")
    encrypted = credential_cipher().encrypt(payload)
    config.DATABASE_BACKUP_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = config.DATABASE_BACKUP_DIR / ("postgres-" + datetime.now().strftime("%Y%m%d-%H%M%S-%f") + ".json.fernet")
    with target.open("xb") as stream:
        os.chmod(target, 0o600)
        stream.write(encrypted)
        stream.flush()
        os.fsync(stream.fileno())
    return target
