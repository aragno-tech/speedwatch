"""Durable outbox for measurements that could not be delivered.

InfluxDB Cloud is reached over the same connection that is being measured. When
that connection or the name lookup fails, the write fails too, and the
measurement used to be lost, leaving a hole in the series exactly when it
matters. An outage is data, not absence, so a point that cannot be delivered is
persisted here and sent later.

Two things matter for measurement integrity:

  * The point keeps the timestamp it was MEASURED at, not the one it was
    finally delivered at. Without that, a replayed backlog would claim the
    connection was fine at times it was not.
  * Nothing is ever dropped silently. The row cap is deliberately high, and
    hitting it is logged as an error rather than quietly trimming history.
"""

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
    last_error  TEXT
)
"""


def _connect():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(_CREATE)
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
        n = conn.execute("SELECT COUNT(*) FROM pending").fetchone()[0]
    finally:
        conn.close()
    return n


def pending_count():
    if not os.path.isfile(DB_PATH):
        return 0
    conn = _connect()
    try:
        return conn.execute("SELECT COUNT(*) FROM pending").fetchone()[0]
    finally:
        conn.close()


def over_cap():
    """True when the backlog has passed MAX_ROWS. Caller must log this loudly:
    nothing is trimmed here, because trimming would delete measurements."""
    return pending_count() > MAX_ROWS


def flush(write_points, limit=200):
    """Deliver pending points oldest first using write_points(payload).

    Each point is sent with its original measured_at. A row is deleted only
    after its write returned without raising. Stops at the first failure, so a
    resolver that is still down costs one attempt, not `limit` attempts.

    Returns (delivered, remaining, error_or_None).
    """
    if not os.path.isfile(DB_PATH):
        return 0, 0, None

    conn = _connect()
    delivered = 0
    err = None
    try:
        rows = conn.execute(
            "SELECT id, measured_at, measurement, tags_json, fields_json "
            "FROM pending ORDER BY id ASC LIMIT ?",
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
                conn.execute(
                    "UPDATE pending SET attempts = attempts + 1, last_error = ? WHERE id = ?",
                    (str(e)[:500], row_id)
                )
                conn.commit()
                break
            conn.execute("DELETE FROM pending WHERE id = ?", (row_id,))
            conn.commit()
            delivered += 1

        remaining = conn.execute("SELECT COUNT(*) FROM pending").fetchone()[0]
    finally:
        conn.close()
    return delivered, remaining, err
