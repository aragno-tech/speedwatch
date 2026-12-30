import smtplib
from email.mime.text import MIMEText
import socket
import ssl
import subprocess
import os
import tempfile
import json
import sys
import time
import datetime
import logging
from logging.handlers import RotatingFileHandler
import fcntl
from dotenv import load_dotenv
from influxdb import InfluxDBClient

# speedwatch.py runs from the project root, where "lib" is a package; the cron
# job for pingtest.py runs the file inside lib/, where it is not. Import the
# sibling either way rather than let a ModuleNotFoundError cost a measurement.
try:
    from lib import outbox as _outbox
except ImportError:  # pragma: no cover - depends on how the caller was started
    import outbox as _outbox

for _d in ('var', 'log'):
    os.makedirs(os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', _d), exist_ok=True)

load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '.env'))
EMAIL_SENDER = os.getenv("EMAIL_SENDER")
EMAIL_PASSWORD = os.getenv("EMAIL_PASSWORD")
INFLUXDB_TOKEN = os.getenv("INFLUXDB_TOKEN")
INFLUXDB_URL = os.getenv("INFLUXDB_URL")
INFLUXDB_BUCKET = os.getenv("INFLUXDB_BUCKET")
STORAGE = os.getenv("STORAGE", "influxdb")
# EMAIL_RECIPIENTS is expected as a comma-separated string in .env
RECIPIENTS = [r.strip() for r in os.getenv("EMAIL_RECIPIENTS", "").split(",") if r.strip()]
# One log file per job. Both cron jobs previously wrote the same speed.log
# through separate RotatingFileHandlers; concurrent writes and rotation
# interleaved and corrupted the file.
# speedwatch.py keeps speed.log so its history stays continuous; every other
# entry point gets <script>.log. Override with LOG_NAME in .env.
_ENTRY_NAME = os.path.splitext(os.path.basename(sys.argv[0] or ''))[0]
LOG_NAME = os.getenv("LOG_NAME") or ('speed' if _ENTRY_NAME in ('speedwatch', '') else _ENTRY_NAME)
LOG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'log', f'{LOG_NAME}.log')
DEVICE_HOST = os.getenv("DEVICE_HOST") or socket.gethostname()
DEVICE_ADDRESS = os.getenv("DEVICE_ADDRESS")
LOG = os.getenv("LOG", "true").lower() == "true"
DEBUG = os.getenv("DEBUG", "true").lower() == "true"
LOG_MAX_BYTES = int(os.getenv("LOG_MAX_BYTES", str(1 * 1024 * 1024)))  # default 1MB
LOG_BACKUP_COUNT = int(os.getenv("LOG_BACKUP_COUNT", "3"))
SERVER_SKIP_LOG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'log', 'server_skip.log')


# One timestamp format for every human-readable log: date, time and UTC offset, so a line is never ambiguous across
# days or across a DST change. InfluxDB time fields keep their own UTC format.
STAMP_FORMAT = '%Y-%m-%d %H:%M:%S%z'


def stamp(dt=None):
    """Local time in STAMP_FORMAT. A naive datetime is taken as local time;
    astimezone() is what makes %z produce an offset instead of nothing."""
    return (dt or datetime.datetime.now()).astimezone().strftime(STAMP_FORMAT)


class _SharedRotatingFileHandler(RotatingFileHandler):
    """RotatingFileHandler that is safe when several processes write the same
    file. pingtest runs every minute and runs can overlap when lookups hang.
    The stock handler judges size from its own open stream: after one process
    rotated, another still held the old, full file and rotated again, pushing
    the new small file and then the history out of the backups. Here size is read from the path on disk, a stream that
    no longer points at the path is reopened, and rotation happens under an
    exclusive lock with the size checked again once the lock is held."""

    def _reopen_if_rotated(self):
        try:
            disk = os.stat(self.baseFilename)
        except FileNotFoundError:
            disk = None
        if self.stream is not None:
            mine = os.fstat(self.stream.fileno())
            if disk is None or (mine.st_ino, mine.st_dev) != (disk.st_ino, disk.st_dev):
                self.stream.close()
                self.stream = None
        if self.stream is None:
            self.stream = self._open()
            disk = os.fstat(self.stream.fileno())
        return disk

    def shouldRollover(self, record):
        if self.maxBytes <= 0:
            return False
        disk = self._reopen_if_rotated()
        return disk.st_size + len(self.format(record)) + 1 >= self.maxBytes

    def doRollover(self):
        with open(self.baseFilename + '.lock', 'a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            disk = self._reopen_if_rotated()
            if disk.st_size >= self.maxBytes * 0.9:
                super().doRollover()
            # Otherwise another process rotated while we waited; the stream
            # now points at its fresh file and the record goes there.


def _make_rotating_logger(name, path, stamped=False):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    handler = _SharedRotatingFileHandler(path, maxBytes=LOG_MAX_BYTES, backupCount=LOG_BACKUP_COUNT)
    if stamped:
        # Full date, time and UTC offset on every line, so a line can be placed
        # on a day and is not ambiguous after a DST change.
        handler.setFormatter(logging.Formatter('%(asctime)s %(message)s',
                                               datefmt=STAMP_FORMAT))
    else:
        handler.setFormatter(logging.Formatter('%(message)s'))
    logger = logging.getLogger(name)
    logger.setLevel(logging.INFO)
    logger.addHandler(handler)
    logger.propagate = False
    return logger


_logger = None
_skip_logger = None


def _get_logger():
    global _logger
    if _logger is None:
        _logger = _make_rotating_logger(f'speedwatch.{LOG_NAME}', LOG_PATH, stamped=True)
    return _logger


def _get_skip_logger():
    global _skip_logger
    if _skip_logger is None:
        _skip_logger = _make_rotating_logger('speedwatch.skip', SERVER_SKIP_LOG_PATH, stamped=True)
    return _skip_logger
SERVER_COUNT = int(os.getenv("SERVER_COUNT", "5"))
MONITOR_SERVER_IDS = [s.strip() for s in os.getenv("MONITOR_SERVER_IDS", "").split(",") if s.strip()]
THROTTLE_BLOCK_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'var', 'throttle_block')
THROTTLE_MIN = 3600    # first cooldown after a rate-limit hit
THROTTLE_MAX = 86400   # cap
THROTTLE_MARGIN = 900

# Ookla started refusing tests at the end of October 2026 that it had accepted
# before; no limit is published (see "How often to test" in SETUP_GUIDE.md).
# Backoff and one notice per episode. A fixed one hour block, with the server
# list still fetched from Ookla during it, never let the limit expire, and every
# blocked run sent another "All servers failed" email.


def _read_throttle():
    """Throttle state as a dict, or None. Also accepts the bare timestamp the
    old code wrote, read as a one hour block."""
    if not os.path.isfile(THROTTLE_BLOCK_PATH):
        return None
    with open(THROTTLE_BLOCK_PATH, 'r') as f:
        raw = f.read().strip()
    try:
        d = json.loads(raw)
        if isinstance(d, dict) and 'until' in d:
            return d
    except ValueError:
        pass
    try:
        t = float(raw)
        return {"until": t + THROTTLE_MIN, "cooldown": THROTTLE_MIN, "since": t}
    except ValueError:
        return None


def _write_throttle(d):
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(THROTTLE_BLOCK_PATH), prefix='.throttle.', suffix='.tmp')
    with os.fdopen(fd, 'w') as f:
        json.dump(d, f)
    os.replace(tmp, THROTTLE_BLOCK_PATH)


def is_throttle_blocked():
    d = _read_throttle()
    return bool(d) and time.time() < d["until"]


def throttle_remaining_hours():
    d = _read_throttle()
    return max(0.0, (d["until"] - time.time()) / 3600.0) if d else 0.0


def set_throttle_block():
    """Record a rate-limit hit and start a cooldown.

    A hit soon after the previous block expired belongs to the same episode,
    so the cooldown doubles, capped at THROTTLE_MAX; otherwise a new episode
    starts at THROTTLE_MIN. Returns True only when a new episode starts, so the
    caller mails once per episode instead of once per hit.
    """
    now = time.time()
    d = _read_throttle()
    # The margin covers cron: with tests once an hour, the next one comes just as
    # the hour is up, and a few seconds would otherwise decide.
    if d and now - d["until"] < d["cooldown"] + THROTTLE_MARGIN:
        cooldown, since, new_episode = min(d["cooldown"] * 2, THROTTLE_MAX), d["since"], False
    else:
        cooldown, since, new_episode = THROTTLE_MIN, now, True
    _write_throttle({"until": now + cooldown, "cooldown": cooldown, "since": since})
    return new_episode


def clear_throttle():
    """A test succeeded: the episode is over."""
    if os.path.isfile(THROTTLE_BLOCK_PATH):
        os.remove(THROTTLE_BLOCK_PATH)


def build_influx_payload(measurement, tags, fields, timestamp=None):
    point = {"measurement": measurement, "tags": tags, "fields": fields}
    if timestamp:
        # Explicit measurement time. Required for replayed points so a backlog
        # cannot claim the connection was fine at a time it was not; sent for
        # live points too, so live and replayed rows are stamped the same way.
        point["time"] = timestamp
    return [point]


# One line per speedwatch run. open_run_line() writes a
# line break and the timestamp but no trailing newline; everything the run
# logs afterwards is appended to that same line; the next run's open supplies
# the break that closes it. A run that dies leaves its timestamp alone on a
# line, which is how a crash shows. Only speedwatch.py opens a run line, so
# every other entry point, pingtest included, keeps ordinary logged lines.
_run_line_open = False
_run_line_has_text = False
_run_line_started = None


def _rotate_run_log_if_needed():
    """Rotate like RotatingFileHandler (speed.log -> .1 -> .2 ...), but only
    here, before a new line opens, so a run's line is never split across two
    files the way a size check on every write could split it."""
    try:
        if os.path.getsize(LOG_PATH) < LOG_MAX_BYTES:
            return
    except FileNotFoundError:
        return
    for i in range(LOG_BACKUP_COUNT - 1, 0, -1):
        src = f"{LOG_PATH}.{i}"
        if os.path.exists(src):
            os.replace(src, f"{LOG_PATH}.{i + 1}")
    os.replace(LOG_PATH, f"{LOG_PATH}.1")


def _ends_with_newline(path):
    """True for a missing or empty file, or one whose last byte is a newline.
    Checked rather than assumed: the log's older lines and any message written
    before a run line opened end with a newline, and starting with another
    would leave a blank line."""
    try:
        with open(path, 'rb') as f:
            f.seek(0, os.SEEK_END)
            if f.tell() == 0:
                return True
            f.seek(-1, os.SEEK_END)
            return f.read(1) == b'\n'
    except FileNotFoundError:
        return True


def open_run_line():
    global _run_line_open, _run_line_has_text
    if not LOG:
        return
    try:
        _rotate_run_log_if_needed()
        lead = "" if _ends_with_newline(LOG_PATH) else "\n"
        with open(LOG_PATH, 'a') as f:
            f.write(lead + stamp())
    except OSError as e:
        sys.stderr.write(f"{stamp()} log not writable: {e}\n")
    global _run_line_started
    _run_line_started = time.monotonic()
    _run_line_open = True
    _run_line_has_text = False


def close_run_line():
    """Append the run's total time and mark it finished. Called only at the
    points where a run ends cleanly, so a line without "total" is a run that
    did not finish: a crash, or a process that was killed."""
    global _run_line_open
    if not (LOG and _run_line_open):
        return
    _append_to_run_line(f"total {time.monotonic() - _run_line_started:.0f} s")
    _run_line_open = False


def _append_to_run_line(text):
    """Add one entry to the open line. Any line break inside the text, from an
    exception message for instance, is folded away so the run stays one line."""
    global _run_line_has_text
    entry = " ".join(text.split())
    if not entry:
        return
    try:
        with open(LOG_PATH, 'a') as f:
            f.write((" | " if _run_line_has_text else " ") + entry)
    except OSError as e:
        # A full disk must not cost the measurement.
        sys.stderr.write(f"{stamp()} log not writable ({e}): {entry}\n")
        return
    _run_line_has_text = True


def write_log(text):
    if LOG:
        if _run_line_open:
            _append_to_run_line(text)
        else:
            _get_logger().info(text.rstrip())


def write_server_log(text):
    # The logger stamps the line.
    if LOG:
        _get_skip_logger().info(text.rstrip())


def debug_log(text):
    if DEBUG:
        print(text)


# Seconds for connecting and for each wait on a reply from the mail server.
MAIL_TIMEOUT = 30


def send_email(subject, body, recipients, sender=EMAIL_SENDER, password=EMAIL_PASSWORD):
    """Send one mail. Never raises: a notice that cannot be sent is logged, and
    must not end a run that has a measurement to finish. Does nothing when email
    is not set up."""
    if not (sender and password and recipients):
        return
    hostname = socket.gethostname()
    body = body + "\n\nFrom: " + hostname
    msg = MIMEText(body)
    msg['Subject'] = subject
    msg['From'] = sender
    msg['To'] = ', '.join(recipients)
    # Without a context smtplib does not check the server's certificate, and the
    # password would go to whoever answered. If it cannot be verified this
    # raises before login and no mail is sent.
    try:
        with smtplib.SMTP_SSL('smtp.gmail.com', 465, timeout=MAIL_TIMEOUT,
                              context=ssl.create_default_context()) as smtp_server:
            smtp_server.login(sender, password)
            smtp_server.sendmail(sender, recipients, msg.as_string())
    except (OSError, smtplib.SMTPException) as e:
        write_log(f"(Mail) could not send {subject!r}: {_short(e)}")
        return
    print("Message sent!")


def write_result(tags, fields):
    """Write one speed result to the active storage backend (STORAGE env var)."""
    if STORAGE in ("sqlite", "both"):
        import lib.storage_sqlite as _sq
        try:
            _sq.write_record(tags, fields)
        except Exception as e:
            # Must not keep the result from InfluxDB as well. The log is the
            # last place left for it.
            write_log(f"(SQLite) could not store {json.dumps(tags)} {json.dumps(fields)}: {_short(e)}")
    if STORAGE in ("influxdb", "both"):
        # Through deliver(), so a speed result survives a failed write the same
        # way a ping does. The measurement name stays "Ookla": renaming it
        # would split the existing series in two.
        deliver("Ookla", tags, fields)


def write_test_result(tags, fields):
    """Write one dummy result straight to the active backend. Raises on failure
    and never uses the outbox."""
    if STORAGE in ("sqlite", "both"):
        import lib.storage_sqlite as _sq
        _sq.write_record(tags, fields)
        _sq.delete_test_records()
    if STORAGE in ("influxdb", "both"):
        create_influx_client().write_points(
            build_influx_payload("Ookla", tags, fields, timestamp=_outbox.utc_now()))


# Without a timeout the library waits forever for a reply, and a run can hang
# until someone stops it. Seconds per attempt,
# for connecting and for each wait on data. A write that gives up goes to the
# outbox with its own timestamp, and resending a point InfluxDB did receive
# overwrites it rather than adding a second one.
INFLUX_TIMEOUT = 10
INFLUX_ATTEMPTS = 2


def create_influx_client():
    # verify_ssl: the library's default is False, which sent the token to
    # whoever answered, with the warning silenced. If the certificate cannot be
    # verified the write fails and the point waits in the outbox.
    return InfluxDBClient(
        verify_ssl=True,
        timeout=INFLUX_TIMEOUT,
        retries=INFLUX_ATTEMPTS,
        host=INFLUXDB_URL,
        port=443,
        ssl=True,
        database=INFLUXDB_BUCKET,
        username='',  # InfluxDB v1 compatibility: token is passed as password
        password=INFLUXDB_TOKEN,
        headers={'Content-Type': 'text/plain; charset=utf-8'}
    )

_influx_client = None


def _get_client():
    """One client per process run instead of one per point.

    create_influx_client() resolves the InfluxDB hostname on every call, so a
    pingtest run was asking the resolver for the same name up to five times a
    minute. A local resolver may rate limit that, and a monitor must not become
    the thing it measures.
    """
    global _influx_client
    if _influx_client is None:
        _influx_client = create_influx_client()
    return _influx_client


def _drop_client():
    """Forget the cached client after a failed write, so the next attempt
    builds a fresh connection rather than retrying a broken one."""
    global _influx_client
    _influx_client = None


def deliver(measurement, tags, fields):
    """Write one point to InfluxDB, or persist it for later if that fails.

    Returns True when delivered, False when it went to the outbox. Never
    raises on a delivery failure: losing the measurement is the worse outcome.
    """
    measured_at = _outbox.utc_now()
    try:
        payload = build_influx_payload(measurement, tags, fields, timestamp=measured_at)
        _get_client().write_points(payload)
        return True
    except Exception as e:
        _drop_client()
        try:
            n = _outbox.enqueue(measurement, tags, fields, measured_at=measured_at, error=e)
        except Exception as oe:
            # Full disk or a locked database. The log is the last place left.
            write_log(f"(Outbox) could not store {measurement} {measured_at} {json.dumps(tags)} "
                      f"{json.dumps(fields)}: {_short(oe)}")
            return False
        write_log(f"(Outbox) {measurement} buffered, {n} points pending. Cause: {_short(e)}")
        if n > _outbox.MAX_ROWS:
            write_log(
                f"(Outbox) WARNING: {n} points pending, over the limit "
                f"{_outbox.MAX_ROWS}. Nothing is deleted, but check the delivery."
            )
        return False


def _short(e):
    """One-line cause, so the log says why without a stack trace."""
    text = str(e).replace('\n', ' ')
    return text[:200] if len(text) > 200 else text


def _speedtest_running():
    """True while an Ookla speedtest is in flight. A monitor must not become
    the thing it measures, so a backlog flush waits rather than adding its own traffic to a measurement."""
    try:
        return subprocess.run(['/usr/bin/pgrep', '-x', 'speedtest'],
                              stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL).returncode == 0
    except Exception:
        return False


def flush_outbox(limit=200):
    """Try to deliver buffered points. Returns (delivered, remaining)."""
    try:
        waiting = _outbox.pending_count()
    except Exception as e:
        write_log(f"(Outbox) cannot be read: {_short(e)}")
        return 0, 0
    if waiting == 0:
        return 0, 0
    if _speedtest_running():
        return 0, waiting
    try:
        client = _get_client()
    except Exception as e:
        write_log(f"(Outbox) could not create client: {_short(e)}")
        return 0, waiting
    try:
        delivered, rejected, remaining, err = _outbox.flush(client.write_points, limit=limit)
    except Exception as e:
        write_log(f"(Outbox) cannot be read: {_short(e)}")
        return 0, 0
    if rejected:
        write_log(f"(Outbox) WARNING: {rejected} points rejected by the database and set aside in var/outbox.db. Cause: {_short(err)}")
    if delivered:
        write_log(f"(Outbox) delivered {delivered} buffered points, {remaining} left")
    elif err is not None and not rejected:
        write_log(f"(Outbox) delivery still failing, {remaining} pending. Cause: {_short(err)}")
    return delivered, remaining
