import os
import re
import sqlite3
from contextlib import closing
from pathlib import Path
from uuid import uuid4


DB_PATH = Path(os.getenv("STATE_DIRECTORY", ".")) / "error-reports.sqlite3"


def record_failure(user_id, url, stage, error):
    report_id = uuid4().hex
    reason = re.sub(r"\b\d{6,}:[A-Za-z0-9_-]{20,}\b", "<token>", str(error))
    with closing(sqlite3.connect(DB_PATH)) as connection, connection:
        connection.execute("""
            CREATE TABLE IF NOT EXISTS error_reports (
                id TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                url TEXT NOT NULL,
                stage TEXT NOT NULL,
                reason TEXT NOT NULL,
                failed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                submitted_at TEXT
            )
        """)
        connection.execute(
            "INSERT INTO error_reports (id, user_id, url, stage, reason) VALUES (?, ?, ?, ?, ?)",
            (report_id, user_id, url, stage, f"{type(error).__name__}: {reason}"),
        )
    return report_id


def submit(report_id, user_id):
    with closing(sqlite3.connect(DB_PATH)) as connection, connection:
        cursor = connection.execute(
            """UPDATE error_reports
               SET submitted_at = COALESCE(submitted_at, CURRENT_TIMESTAMP)
               WHERE id = ? AND user_id = ?""",
            (report_id, user_id),
        )
        return cursor.rowcount == 1
