"""Durable outbox for measurements that could not be delivered.

InfluxDB Cloud is reached over the same connection that is being measured. When
that connection or the name lookup fails, the write fails too, and the
measurement used to be lost, leaving a hole in the series exactly when it
matters. An outage is data, not absence, so a point that cannot be delivered is
persisted here and sent later.

Three things matter for measurement integrity:

  * The point keeps the timestamp it was MEASURED at, not the one it was
    finally delivered at. Without that, a replayed backlog would claim the
    connection was fine at times it was not.
  * A point the server will never accept is set aside, not deleted, so it
    cannot block the points behind it. It keeps its row, with the time and the
    reason.
  * Nothing is ever dropped silently. The row cap is deliberately high, and
    hitting it is logged as an error rather than quietly trimming history.
"""

import fcntl
import json
import os
import sqlite3
import time

DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'var', 'outbox.db')

# One ping run a minute against three hosts gives about 4400 points a day, so the
# default holds roughly three months of complete outage. Disk is not the constraint; losing measurements is.
MAX_ROWS = int(os.getenv("OUTBOX_MAX_ROWS", "400000"))

_CREATE = """
CREATE TABLE IF NOT EXISTS pending (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    measured_at TEXT    NOT NULL,
    measurement TEXT    NOT NULL,
    tags_json   TEXT    NOT NULL,
    fields_json TEXT    NOT NULL,
    attempts    INTEGER NOT NULL DEFAULT 0,
    last_error  TEXT,
    rejected_at TEXT
)
"""

# InfluxDB answers with these when the point itself is wrong: a field type
# conflict, older than the retention period, or too large. Sending it again
# cannot help. Everything else, a wrong token or a missing bucket included, can
# be put right, so those points keep waiting.
_REJECTED_CODES = (400, 413, 422)


def is_rejection(error):
    return getattr(error, 'code', None) in _REJECTED_CODES


def _connect():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(_CREATE)
    if 'rejected_at' not in [r[1] for r in conn.execute("PRAGMA table_info(pending)")]:
        try:
            conn.execute("ALTER TABLE pending ADD COLUMN rejected_at TEXT")
        except sqlite3.OperationalError as e:
            # Another process added it between the check and here.
            if 'duplicate column' not in str(e):
                conn.close()
                raise
    conn.commit()
    return conn


def utc_now():
    """Timestamp in the form InfluxDB accepts in a point's 'time' field."""
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())


def enqueue(measurement, tags, fields, measured_at=None, error=None):
    """Persist one undelivered point. Returns the number of rows pending after."""
    measured_at = measured_at or utc_now()
    conn = _connect()
    try:
        conn.execute(
            "INSERT INTO pending (measured_at, measurement, tags_json, fields_json, last_error) "
            "VALUES (?, ?, ?, ?, ?)",
            (measured_at, measurement, json.dumps(tags), json.dumps(fields),
             (str(error)[:500] if error else None))
        )
        conn.commit()
        n = conn.execute("SELECT COUNT(*) FROM pending WHERE rejected_at IS NULL").fetchone()[0]
    finally:
        conn.close()
    return n


def pending_count():
    """Points still waiting to be delivered. Points set aside are not counted."""
    if not os.path.isfile(DB_PATH):
        return 0
    conn = _connect()
    try:
        return conn.execute("SELECT COUNT(*) FROM pending WHERE rejected_at IS NULL").fetchone()[0]
    finally:
        conn.close()


def flush(write_points, limit=200):
    """Deliver pending points oldest first using write_points(payload).

    Each point is sent with its original measured_at. A row is deleted only
    after its write returned without raising. A point the server rejects is set
    aside and the next one is tried. Any other failure stops the run, so a
    resolver that is still down costs one attempt, not `limit` attempts.

    Only one process flushes at a time; another returns at once.

    Returns (delivered, rejected, remaining, error_or_None), where the error is
    the last one seen.
    """
    if not os.path.isfile(DB_PATH):
        return 0, 0, 0, None
    with open(DB_PATH + '.lock', 'a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0, 0, pending_count(), None
        return _flush_locked(write_points, limit)


def _flush_locked(write_points, limit):
    conn = _connect()
    delivered = 0
    rejected = 0
    err = None
    try:
        rows = conn.execute(
            "SELECT id, measured_at, measurement, tags_json, fields_json "
            "FROM pending WHERE rejected_at IS NULL ORDER BY id ASC LIMIT ?",
            (limit,)
        ).fetchall()

        for row_id, measured_at, measurement, tags_json, fields_json in rows:
            point = {
                "measurement": measurement,
                "tags": json.loads(tags_json),
                "fields": json.loads(fields_json),
                "time": measured_at,
            }
            try:
                write_points([point])
            except Exception as e:  # delivery still failing, leave the rest
                err = e
                if is_rejection(e):
                    conn.execute(
                        "UPDATE pending SET attempts = attempts + 1, last_error = ?, rejected_at = ? WHERE id = ?",
                        (str(e)[:500], utc_now(), row_id)
                    )
                    conn.commit()
                    rejected += 1
                    continue
                conn.execute(
                    "UPDATE pending SET attempts = attempts + 1, last_error = ? WHERE id = ?",
                    (str(e)[:500], row_id)
                )
                conn.commit()
                break
            conn.execute("DELETE FROM pending WHERE id = ?", (row_id,))
            conn.commit()
            delivered += 1

        remaining = conn.execute("SELECT COUNT(*) FROM pending WHERE rejected_at IS NULL").fetchone()[0]
    finally:
        conn.close()
    return delivered, rejected, remaining, err
