import ipaddress
import json
import subprocess
import sys
import datetime
import time

from lib.speedwatch_lib import (
    write_log, write_server_log, debug_log, send_email, write_result, write_test_result, flush_outbox, stamp, open_run_line, close_run_line,
    RECIPIENTS, DEVICE_HOST, DEVICE_ADDRESS,
    is_throttle_blocked, set_throttle_block, clear_throttle, throttle_remaining_hours, STORAGE,
    INFLUXDB_TOKEN, INFLUXDB_URL, INFLUXDB_BUCKET
)
from lib.server_selector import get_server_candidates, record_server_used

_last_stderr = ""

# A test takes 10 to 40 seconds. Far beyond that the CLI is stuck, and without a
# limit the run would hang until someone stopped it.
SPEEDTEST_TIMEOUT = 180
# When the preferred server fails, try at most this many others, with a pause
# before each. Several calls in the same second can trigger Ookla's rate limit.
MAX_FALLBACKS = 3
SERVER_PAUSE = 90


def run_speedtest(server_id=None):
    # --accept-license and --accept-gdpr are required for non-interactive/headless use
    cmd = ['/usr/bin/speedtest', '--accept-license', '--accept-gdpr', '-f', 'json', '--progress=no']
    if server_id:
        cmd += ['-s', str(server_id)]
    # On a timeout run() kills the CLI and raises; the caller logs it as a
    # failed test.
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          timeout=SPEEDTEST_TIMEOUT)
    return proc.stdout.decode('utf-8'), proc.stderr.decode('utf-8')


def extract_result(stdout):
    """Find the result object in the CLI's JSON output.

    Returns (result, messages): the object whose "type" is "result", or None,
    and the messages of any other objects the CLI printed. The CLI sometimes
    answers with a log object instead of a result. The code used to take
    whatever came back as a result and crash on data['server'].
    """
    result, messages = None, []
    for line in stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            messages.append(line[:200])
            continue
        if isinstance(obj, dict) and obj.get('type') == 'result' and 'server' in obj:
            result = obj
        elif isinstance(obj, dict):
            messages.append(str(obj.get('message') or obj.get('error') or obj)[:200])
    return result, messages


def parse_speedtest_json(data):
    srv = data['server']
    return {
        'server':   f"{srv['name']} - {srv['location']} (id: {srv['id']})",
        'ping':     data['ping']['latency'],
        'jitter':   data['ping']['jitter'],
        'download': data['download']['bandwidth'] * 8 / 1_000_000,
        'upload':   data['upload']['bandwidth'] * 8 / 1_000_000,
        # The CLI leaves packetLoss out when it could not measure it. None, not
        # 0: a loss nobody measured must not look like a perfect line.
        'ploss':    data.get('packetLoss'),
    }


def ip_version(result):
    """4 or 6: the IP version the CLI ran the test over, or None if unclear.

    The CLI picks the version itself and may change it without notice. Both the local address
    and the server address in the result must agree, since a guess stored as a
    measurement is worse than a missing value. Never raises: a missing version
    must not cost the sample.
    """
    found = []
    for section, key in (('interface', 'internalIp'), ('server', 'ip')):
        try:
            addr = ipaddress.ip_address(result[section][key])
        except (KeyError, TypeError, ValueError):
            return None
        mapped = getattr(addr, 'ipv4_mapped', None)
        found.append(4 if mapped else addr.version)
    return found[0] if found[0] == found[1] else None


def run_test_for_server(server_id=None):
    """Run a speedtest against the given server. Returns True on success, False on failure."""
    global _last_stderr
    server_label = server_id if server_id else "closest"

    if is_throttle_blocked():
        write_log(f"(Throttle block) Skipping speedtest — {throttle_remaining_hours():.1f} h left")
        write_server_log(f"SKIP server={server_label} reason=throttle_block")
        debug_log("Throttle block active, skipping")
        return False

    try:
        # Only the CLI is timed, so the figure on the log line is Ookla's time
        # and not Ookla plus the InfluxDB write.
        t0 = time.monotonic()
        stdout, stderr = run_speedtest(server_id)
        ookla_seconds = time.monotonic() - t0
        _last_stderr = stderr
        if "Limit reached" in stderr or "Limit reached" in stdout:
            new_episode = set_throttle_block()
            hours = throttle_remaining_hours()
            write_log(f"(Throttle) Ookla rate limit hit — blocking CLI for {hours:.0f} h")
            write_server_log(f"SKIP server={server_label} reason=rate_limit stderr={stderr.strip()!r}")
            if new_episode:
                send_email(f"Speedtest throttled: {DEVICE_HOST}",
                           f"Ookla rate limit hit. CLI blocked for {hours:.0f} h, doubling on repeat hits up to 24 h. "
                           "No further mail until the episode ends.", RECIPIENTS)
            return False
        if not stdout:
            write_log(f"(Speedtest error) Server not found: {server_label}")
            write_server_log(f"SKIP server={server_label} reason=no_output stderr={stderr.strip()!r}")
            return False
        result, messages = extract_result(stdout)
        if result is None:
            said = "; ".join(messages) or "no result object"
            write_log(f"(Speedtest error) No result from {server_label}: {said}")
            write_server_log(f"SKIP server={server_label} reason=no_result stdout={stdout.strip()[:500]!r} stderr={stderr.strip()[:300]!r}")
            return False
    except Exception as e:
        write_log(f"(Speedtest error) Exception for server {server_label}: {e}")
        write_server_log(f"SKIP server={server_label} reason=exception error={str(e)!r}")
        return False

    try:
        data = parse_speedtest_json(result)
        for key in ('download', 'upload', 'ping', 'jitter'):
            data[key] = float(data[key])
        if data['ploss'] is not None:
            data['ploss'] = float(data['ploss'])
    except (KeyError, TypeError, ValueError) as e:
        # A result with a value missing is a failed test, not a crash.
        write_log(f"(Speedtest error) Incomplete result from {server_label}: {type(e).__name__} {e}")
        write_server_log(f"SKIP server={server_label} reason=incomplete_result stdout={stdout.strip()[:500]!r}")
        return False
    tags = {"host": DEVICE_HOST, "address": DEVICE_ADDRESS, "server": data['server']}
    fields = {
        "download": float(data['download']),
        "upload": float(data['upload']),
        "ping": float(data['ping']),
        "jitter": float(data['jitter']),
    }
    if data['ploss'] is not None:
        fields["ploss"] = data['ploss']
    else:
        write_server_log(f"NOTE server={server_label} packet loss not reported by Ookla")
    # A field, not a tag: a new tag value would split the existing series.
    version = ip_version(result)
    if version is not None:
        fields["ip_version"] = float(version)
    else:
        iface, srv = result.get('interface') or {}, result.get('server') or {}
        write_server_log(f"NOTE server={server_label} ip_version unclear: "
                         f"internalIp={iface.get('internalIp')!r} server.ip={srv.get('ip')!r}")
    debug_log(f"Writing result via {STORAGE}: {tags} {fields}")
    write_result(tags, fields)

    # The run line already carries the timestamp; this entry adds the server,
    # the result and how long the test took. data['server'] ends in
    # "(id: N)", which would repeat the label.
    name = data['server'].rsplit(' (id:', 1)[0]
    write_log(f"{server_label} {name}: {float(data['download']):.1f} Mbit/s, {ookla_seconds:.0f} s")
    return True


if __name__ == "__main__":
    # A crash used to leave a START line and nothing else when cron discards
    # output. Write any uncaught exception to the log, stamped like every other
    # line, then let it reach stderr as before. Redirect stderr in cron to keep
    # the traceback, for example 2>> log/speedwatch.err.log.
    import traceback

    def _log_crash(exc_type, exc, tb):
        try:
            write_log(f"Crash: {exc_type.__name__}: {exc} (traceback on stderr)")
        finally:
            sys.stderr.write(f"{stamp()} (Crash)\n")
            sys.__excepthook__(exc_type, exc, tb)

    sys.excepthook = _log_crash

    args = sys.argv[1:]

    # Parse --storage=<backend> override
    import lib.speedwatch_lib as _swlib
    storage_override = None
    for arg in args:
        if arg.startswith('--storage='):
            storage_override = arg.split('=', 1)[1]
            args = [a for a in args if a != arg]
            break
    if storage_override:
        if storage_override not in ('influxdb', 'sqlite', 'both'):
            print(f"Error: invalid --storage value '{storage_override}'. Must be influxdb, sqlite, or both.")
            sys.exit(1)
        _swlib.STORAGE = storage_override

    # Re-read STORAGE after any override
    active_storage = _swlib.STORAGE

    if '-h' in args or '--help' in args:
        print(
            "Usage: python3 speedwatch.py [OPTIONS] [SERVER_ID ...]\n"
            "\n"
            "  No arguments    Rotate through MONITOR_SERVER_IDS if set; otherwise auto-select from speedtest -L\n"
            "  SERVER_ID ...   Run against specific Ookla server ID(s), e.g. 8018 12919\n"
            "\n"
            "Options:\n"
            "  -h, --help              Show this help message and exit\n"
            "  -v, --verbose           Print debug output to stdout\n"
            "  --storage=<backend>     Override storage backend for this run: influxdb, sqlite, or both\n"
            "  --test-write            Write a dummy result to the active storage backend and exit\n"
            "\n"
            f"Active storage backend: {active_storage}  (set STORAGE= in .env or use --storage=)\n"
            "Find server IDs with: speedtest -L"
        )
        sys.exit(0)

    # Validate InfluxDB config before any write attempt
    if active_storage in ('influxdb', 'both'):
        missing = [k for k, v in [
            ('INFLUXDB_URL', INFLUXDB_URL),
            ('INFLUXDB_TOKEN', INFLUXDB_TOKEN),
            ('INFLUXDB_BUCKET', INFLUXDB_BUCKET),
        ] if not v]
        if missing:
            print(f"Error: InfluxDB backend requires these .env keys to be set: {', '.join(missing)}")
            sys.exit(1)

    if '-v' in args or '--verbose' in args:
        _swlib.DEBUG = True
        args = [a for a in args if a not in ('-v', '--verbose')]
    test_write = '--test-write' in args
    args = [a for a in args if a != '--test-write']

    # Anything remaining must be a numeric server ID
    invalid = [a for a in args if not a.isdigit()]
    if invalid:
        print(f"Error: unrecognised argument(s): {', '.join(invalid)}")
        print("Server IDs must be integers. Run with -h for usage.")
        sys.exit(1)

    if test_write:
        # Written directly and never buffered: a failed write must be seen here,
        # and the dummy point must not be delivered later as a measurement.
        try:
            write_test_result(
                {'host': DEVICE_HOST, 'address': DEVICE_ADDRESS, 'server': 'test'},
                {'download': 1.0, 'upload': 1.0, 'ping': 1.0, 'jitter': 1.0, 'ploss': 0.0}
            )
        except Exception as e:
            print(f'{active_storage} write FAILED: {e}')
            sys.exit(1)
        print(f'{active_storage} write OK')
        sys.exit(0)
    server_ids = args
    open_run_line()

    if server_ids:
        # Manual override: server IDs supplied as arguments (useful for testing)
        for i, server_id in enumerate(server_ids):
            run_test_for_server(server_id)
            # Sleep between servers to avoid hitting the Ookla throttle limit
            if i < len(server_ids) - 1:
                time.sleep(SERVER_PAUSE)
    else:
        # Normal cron invocation: auto-select next preferred server, fall back if it fails.
        # The block is checked FIRST: fetching the server list also calls
        # Ookla, and doing that while blocked keeps the cooldown from cooling.
        if is_throttle_blocked():
            write_log(f"(Throttle block) {throttle_remaining_hours():.1f} h left — no Ookla calls this run")
            write_server_log("SKIP run — throttle block active, no Ookla calls made")
            flush_outbox()
            close_run_line()
            sys.exit(0)
        preferred, fallbacks = get_server_candidates()

        if run_test_for_server(preferred['id']):
            record_server_used(preferred['id'], preferred['name'])
            clear_throttle()
        else:
            succeeded = False
            if is_throttle_blocked():
                write_server_log(f"SKIP fallbacks — throttle block active, not attempting {len(fallbacks)} fallback(s)")
            else:
                for fallback in fallbacks[:MAX_FALLBACKS]:
                    time.sleep(SERVER_PAUSE)
                    write_server_log(f"FALLBACK preferred={preferred['id']} ({preferred['name']}) trying_fallback={fallback['id']} ({fallback['name']})")
                    if run_test_for_server(fallback['id']):
                        # Advance rotation past the failed preferred server
                        record_server_used(preferred['id'], preferred['name'])
                        clear_throttle()
                        succeeded = True
                        break
                    if is_throttle_blocked():
                        break
            if not succeeded:
                write_log("(Error) All servers failed — preferred and the fallbacks tried")
                if is_throttle_blocked():
                    write_log("(Info) Caused by the Ookla rate limit — one email per episode, not per run")
                elif "ConfigurationError" in _last_stderr or "503" in _last_stderr:
                    write_log("(Info) Caused by a temporary Ookla outage (503) — email suppressed")
                else:
                    send_email(f"Speedtest error: {DEVICE_HOST}", "All servers failed — preferred and the fallbacks tried", RECIPIENTS)

    # Deliver anything an earlier run had to buffer. After the test, so it never
    # shares the line with a measurement or delays one.
    flush_outbox()

    # Reached only when the run ended cleanly; see close_run_line().
    close_run_line()
