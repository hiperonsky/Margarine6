import os
import re
import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4


DB_PATH = Path(os.getenv("STATE_DIRECTORY", ".")) / "error-reports.sqlite3"


def initialize_statistics():
    with closing(sqlite3.connect(DB_PATH)) as connection, connection:
        connection.execute("""
            CREATE TABLE IF NOT EXISTS handled_errors (
                report_id TEXT PRIMARY KEY,
                handled_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        connection.execute("""
            CREATE TABLE IF NOT EXISTS download_stats_start (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        connection.execute("INSERT OR IGNORE INTO download_stats_start (id) VALUES (1)")
        connection.execute("""
            CREATE TABLE IF NOT EXISTS successful_downloads (
                succeeded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        connection.execute("""
            CREATE INDEX IF NOT EXISTS successful_downloads_by_time
            ON successful_downloads (succeeded_at)
        """)


def mark_handled(report_id):
    with closing(sqlite3.connect(DB_PATH)) as connection, connection:
        try:
            report = connection.execute("SELECT 1 FROM error_reports WHERE id = ?", (report_id,)).fetchone()
        except sqlite3.OperationalError as error:
            if "no such table: error_reports" not in str(error):
                raise
            return False
        if not report:
            return False
        connection.execute("INSERT OR IGNORE INTO handled_errors (report_id) VALUES (?)", (report_id,))
        return True


def recent_failure_stats():
    counts = _read_rows("error_reports", """
        SELECT COUNT(*), COUNT(handled_errors.report_id),
               COUNT(CASE WHEN failed_at >= datetime('now', '-24 hours') THEN 1 END)
        FROM error_reports
        LEFT JOIN handled_errors ON handled_errors.report_id = error_reports.id
    """)
    return counts[0] if counts else (0, 0, 0)


def recent_success_stats():
    count = _read_rows("successful_downloads", """
        SELECT COUNT(*) FROM successful_downloads
        WHERE succeeded_at >= datetime('now', '-24 hours')
    """)
    coverage = _read_rows("download_stats_start", """
        SELECT started_at <= datetime('now', '-24 hours')
        FROM download_stats_start WHERE id = 1
    """)
    return (count[0][0] if count else 0, bool(coverage and coverage[0][0]))


def _record_daily_result(connection, day, succeeded, failed):
    connection.execute("""
        CREATE TABLE IF NOT EXISTS daily_downloads (
            day TEXT PRIMARY KEY,
            succeeded INTEGER NOT NULL,
            failed INTEGER NOT NULL
        )
    """)
    connection.execute("""
        INSERT INTO daily_downloads (day, succeeded, failed) VALUES (?, ?, ?)
        ON CONFLICT(day) DO UPDATE SET
            succeeded = daily_downloads.succeeded + excluded.succeeded,
            failed = daily_downloads.failed + excluded.failed
    """, (day, succeeded, failed))


def record_success(day, domain):
    with closing(sqlite3.connect(DB_PATH)) as connection, connection:
        connection.execute("""
            CREATE TABLE IF NOT EXISTS successful_domains (
                domain TEXT PRIMARY KEY,
                downloads INTEGER NOT NULL
            )
        """)
        connection.execute("""
            INSERT INTO successful_domains (domain, downloads) VALUES (?, 1)
            ON CONFLICT(domain) DO UPDATE SET downloads = successful_domains.downloads + 1
        """, (domain,))
        connection.execute("INSERT INTO successful_downloads DEFAULT VALUES")
        _record_daily_result(connection, day, succeeded=1, failed=0)


def record_failure(user_id, url, stage, error, day):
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
        _record_daily_result(connection, day, succeeded=0, failed=1)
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


def _read_rows(table_name, query, parameters=()):
    try:
        connection = sqlite3.connect(f"{DB_PATH.resolve().as_uri()}?mode=ro", uri=True)
    except sqlite3.OperationalError:
        if not DB_PATH.exists():
            return []
        raise

    with closing(connection):
        table = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (table_name,),
        ).fetchone()
        if table is None:
            return []
        return connection.execute(query, parameters).fetchall()


def list_failures(offset, limit, handled=None):
    return _read_rows("error_reports", """
        SELECT id, failed_at, url, stage, reason, submitted_at, handled_at
        FROM error_reports
        LEFT JOIN handled_errors ON handled_errors.report_id = error_reports.id
        WHERE (? IS NULL OR (handled_at IS NOT NULL) = ?)
        ORDER BY failed_at DESC, error_reports.rowid DESC
        LIMIT ? OFFSET ?
    """, (handled, handled, limit, offset))


def download_stats_by_domain():
    successful = dict(_read_rows("successful_domains", """
        SELECT domain, downloads FROM successful_domains
    """))
    failures = Counter()
    for url, count in _read_rows("error_reports", """
        SELECT url, COUNT(*) FROM error_reports GROUP BY url
    """):
        try:
            domain = urlsplit(url).hostname
        except ValueError:
            domain = None
        failures[domain or "Домен неизвестен"] += count

    return [
        (domain, successful.get(domain, 0), failures[domain])
        for domain in sorted(successful.keys() | failures.keys())
    ]
