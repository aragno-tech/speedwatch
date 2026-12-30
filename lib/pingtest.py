import re
import socket
import subprocess
import sys
import os
import time
import urllib3

from speedwatch_lib import deliver, flush_outbox, write_log, DEVICE_HOST, DEVICE_ADDRESS, STORAGE, _speedtest_running

# .env is loaded by speedwatch_lib on import, making os.getenv() available here
PING_COUNT = int(os.getenv("PING_COUNT", "10"))


def run_ping(url):
    # stderr is merged into stdout so the cause of a failed ping (name
    # resolution, "network unreachable") ends up in the log.
    proc = subprocess.run(
        ['/usr/bin/ping', '-c', str(PING_COUNT), url],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        # Ping sends one packet a second and then waits up to ten seconds. Far
        # beyond that it is stuck. The caller logs it and records no point, since
        # a stuck program says nothing about the line.
        timeout=PING_COUNT * 2 + 60
    )
    return proc.stdout.decode('utf-8', errors='replace')


def is_ip_address(target):
    """True for a literal address, which needs no name resolution."""
    for family in (socket.AF_INET, socket.AF_INET6):
        try:
            socket.inet_pton(family, target)
            return True
        except OSError:
            continue
    return False


def measure_resolution(target):
    """Measure name resolution for one target.

    Returns (resolved, ms) where resolved is True/False, or (None, None) when
    the target is a literal address and resolution does not apply.

    Treating resolution as something measured rather than as a precondition
    means a resolver problem shows up as data instead of as missing data.
    """
    if is_ip_address(target):
        return None, None
    start = time.monotonic()
    try:
        socket.getaddrinfo(target, None)
        return True, (time.monotonic() - start) * 1000.0
    except OSError:
        return False, (time.monotonic() - start) * 1000.0


# Messages iputils ping prints when it cannot resolve the target. ping exits
# before sending a single packet, so this is not packet loss.
_RESOLUTION_ERRORS = (
    "Temporary failure in name resolution",
    "Name or service not known",
    "No address associated with hostname",
    "unknown host",
)


def is_resolution_error(response):
    """True when ping never sent a packet because the name did not resolve."""
    return any(m in response for m in _RESOLUTION_ERRORS)


def parse_ping_output(response):
    # Returns None for values ping did not report instead of raising
    # AttributeError. At 100 % loss the summary line exists but not the rtt
    # line; on a failed name lookup neither does.
    # Read the number directly in front of "% packet loss". The earlier pattern
    # took everything between "received," and "%", which on a line such as
    # "0 received, +7 errors, 100% packet loss" gave "+7 errors, 100", and the
    # float conversion then failed and the measurement was lost. ICMP errors
    # come with network trouble, so it lost exactly the outage measurements.
    packet_loss = re.search(r'([0-9.]+)% packet loss', response, re.MULTILINE)
    ping_stats = re.search(r'mdev =\s(.*?)/(.*?)/(.*?)/(.*?)\s', response, re.MULTILINE)
    return {
        'packet_loss': packet_loss.group(1) if packet_loss else None,
        'ping_min': ping_stats.group(1) if ping_stats else None,
        'ping_avg': ping_stats.group(2) if ping_stats else None,
        'ping_max': ping_stats.group(3) if ping_stats else None,
        'ping_mdev': ping_stats.group(4) if ping_stats else None
    }


if __name__ == "__main__":
    urllib3.disable_warnings()
    urls = sys.argv[1:]

    # Ping and dns points go to InfluxDB only. Without it every point would pile
    # up in the outbox.
    if STORAGE not in ('influxdb', 'both'):
        sys.exit("pingtest.py needs STORAGE=influxdb or both in .env")

    # Deliver anything an earlier run had to buffer, before measuring. Skipped
    # automatically while a speedtest is in flight.
    flush_outbox()

    for url in urls:
        try:
            # Resolution is measured first, as its own series, and never gates
            # the ping: a target given as a literal address still works when
            # the resolver is down.
            dns_ok, dns_ms = measure_resolution(url)
            if dns_ok is not None:
                dns_tags = {"host": DEVICE_HOST, "address": DEVICE_ADDRESS, "url": url}
                dns_fields = {"resolved": 1.0 if dns_ok else 0.0}
                if dns_ok:
                    # Only the time to a successful answer goes in the series.
                    # Time to a failure is a timeout, and mixing the two would
                    # make the average meaningless.
                    dns_fields["resolve_ms"] = round(dns_ms, 1)
                else:
                    write_log(f"(DNS) {url} could not be resolved, gave up after {dns_ms:.0f} ms")
                deliver("dns", dns_tags, dns_fields)
            # Was a speedtest saturating the link while this ping ran? Checked
            # before and after, since a ping takes about ten seconds and a
            # speedtest can start in the middle of it.
            under_test = _speedtest_running()
            response = run_ping(url)
            under_test = under_test or _speedtest_running()
            data = parse_ping_output(response)
            # load separates idle loss from loss under this box's own speedtest.
            # Every point carries it, so idle can be selected with load='idle'
            # rather than by a missing tag. Points written by older versions
            # have no load tag.
            tags = {"host": DEVICE_HOST, "address": DEVICE_ADDRESS, "url": url,
                    "load": "speedtest" if under_test else "idle"}

            # A ping without replies has no rtt line. The point is written
            # anyway, with 100 % loss, so an outage is data and not a gap.
            if data['packet_loss'] is None:
                lines = response.strip().splitlines()
                cause = lines[-1] if lines else '(no output)'
                if is_resolution_error(response):
                    # No packet was sent, so recording 100 % loss would be a
                    # false statement about the line. The failure is already
                    # data in the dns series as resolved=0. Older versions
                    # wrote such failures as ploss=100.
                    write_log(f"(Ping) {url} could not be resolved, no ping sent, no loss recorded. From ping: {cause}")
                    continue
                # Anything else with no statistics, such as "Network is
                # unreachable", is a real outage and stays 100 % loss.
                ploss = 100.0
                write_log(f"(Ping) No reply from {url} - recording 100 % loss. From ping: {cause}")
            else:
                ploss = float(data['packet_loss'])

            # Latency fields are left out when missing rather than set to 0,
            # which would pull the averages the wrong way.
            fields = {"ploss": ploss}
            if data['ping_avg'] is not None:
                fields.update({
                    "min": float(data['ping_min']),
                    "avg": float(data['ping_avg']),
                    "max": float(data['ping_max']),
                    "jitter": float(data['ping_mdev'])
                })
            deliver("ping", tags, fields)
        except Exception as e:
            write_log(f"(Ping error) Failed to ping {url}: {e}")
            continue
