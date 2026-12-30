# Speedwatch: Setup Guide

This guide covers both setup modes. Start with whichever fits your situation.

- **Single-home (SQLite)** — one device, no cloud accounts, local dashboard
- **Multi-location (InfluxDB + Grafana)** — multiple devices, shared cloud dashboard

---

## Single-home setup (SQLite)

### 1. Install the speedtest CLI

The Ookla speedtest CLI must be installed before running setup:

```bash
curl -s https://packagecloud.io/install/repositories/ookla/speedtest-cli/script.deb.sh | sudo bash
sudo apt install speedtest
```

Verify it works:

```bash
speedtest --version
```

### 2. Download speedwatch and run setup

```bash
git clone https://github.com/aragno-tech/speedwatch
cd speedwatch
bash setup.sh
```

The script will:
- Install Python dependencies
- Ask for a device name, location label, and Ookla server IDs
- Write your `.env` file
- Verify the database works
- Optionally add cron entries for automatic tests and dashboard autostart

That's it for the guided path. The rest of this section covers what the script does manually, if you prefer to configure it yourself.

---

### Manual setup (optional)

#### Configure `.env`

```bash
cp .env.example .env
chmod 600 .env
```

Edit `.env` — minimum required keys for SQLite mode:

```
STORAGE=sqlite
DEVICE_HOST=my-pi          # label shown in dashboard
DEVICE_ADDRESS=home        # location label
MONITOR_SERVER_IDS=8018,12919,31861   # comma-separated Ookla server IDs
```

Leave all `INFLUXDB_*` keys blank — they are not used in SQLite mode.

#### Run a test

```bash
python3 speedwatch.py --test-write   # verify DB write works
python3 speedwatch.py                # run one speed test
```

Results are written to `var/speeds.db`.

#### View the dashboard

```bash
python3 dashboard.py
```

Open `http://localhost:8080` in a browser on the same machine.

The dashboard has no login, so by default only the machine it runs on can open it.
If the Pi has no screen, either use an SSH tunnel from your computer:

```bash
ssh -L 8080:localhost:8080 user@your-pi
```

or set `DASHBOARD_HOST=0.0.0.0` in `.env`. Then everyone on your network can open
`http://your-pi:8080`.

To start the dashboard automatically on reboot, add to crontab:

```
@reboot cd /path/to/speedwatch && python3 dashboard.py >> dashboard.log 2>&1
```

#### Schedule speed tests

```bash
crontab -e
```

Add (runs every 30 minutes):

```
*/30 * * * * cd /path/to/speedwatch && python3 speedwatch.py >> cron.log 2>&1
```

---

## Multi-location setup (InfluxDB + Grafana)

The recommended order is to **collect all your credentials first** (Parts 1 and 2), then
configure the Pi in one sitting (Part 3), and finally connect Grafana (Part 4).
This avoids switching back and forth mid-setup.

---

## Part 1 — InfluxDB Cloud (free Serverless account)

### 1.1 Create account

1. Go to **influxdata.com/influxdb-signup** and fill in the sign-up form
   - **Company name:** your name or anything (required but not significant)
   - **Organisation:** use `speedwatch` (this names your InfluxDB organisation/project)
2. Sign up with email or Google/GitHub
3. On the next page, click **Keep** to stay on the free tier
4. Complete email verification if required

### 1.2 Create a bucket

A bucket is where your time-series data is stored.

1. After login you land in the **Resource Center**
2. Expand **Manage Databases & Security** and click **GO TO BUCKETS**
3. Click **CREATE BUCKET**
4. Name it `speedwatch` — this will be your `INFLUXDB_BUCKET` value
5. Click **Create**
6. On the Buckets page, note down the **bucket ID** shown next to the bucket name
   (it looks like a hex string, e.g. `a1b2c3d4e5f6a1b2`) — you will need this when
   connecting Grafana in Part 4

### 1.3 Create an API token

1. Go to **Load Data → API Tokens**
2. Click **+ Generate API Token → All Access Token**
   > **Note:** This guide was written with an All Access token. A custom token with read and
   > write access to your bucket only is safer to keep on a Pi, but we have not verified that
   > it works with the v1 compatibility API. Try it first if you like: step 3.4 shows whether
   > writing works.
3. Copy the token immediately — it won't be shown again
4. This is your `INFLUXDB_TOKEN` value

### 1.4 Find your InfluxDB URL

1. While logged in to InfluxDB Cloud, look at your browser's address bar
2. The URL will be formatted as `https://<region>.aws.cloud2.influxdata.com`
3. The **host** part (without `https://`) is your `INFLUXDB_URL` value, e.g.:
   `eu-central-1-1.aws.cloud2.influxdata.com`

> **Note:** InfluxDB Cloud Serverless automatically supports the v1 compatibility
> API that this project uses. No extra configuration is needed.
>
> You may notice a bucket called `speedwatch/autogen` appear in the UI after the
> first write. This is a normal v1→v2 compatibility mapping (DBRP) and can be ignored —
> your data is stored in the `speedwatch` bucket.

### Credentials checklist

Before moving on, make sure you have noted down:

- [ ] `INFLUXDB_URL` — host only, no `https://`
- [ ] `INFLUXDB_TOKEN` — all-access token
- [ ] `INFLUXDB_BUCKET` — `speedwatch` (or whatever you named it)
- [ ] Bucket ID — the hex ID from the Buckets page (needed for Grafana in Part 4)

---

## Part 2 — Grafana Cloud (free account)

### 2.1 Create account

1. Go to **grafana.com** and click **Create free account**
2. Sign up with email or GitHub/Google
3. You get a hosted Grafana instance at `https://yourname.grafana.net`

No further configuration is needed here yet — you will connect InfluxDB as a data
source in Part 4, after the Pi is set up and sending data.

---

## Part 3 — Set up the Pi

### 3.1 Install the speedtest CLI

```bash
curl -s https://packagecloud.io/install/repositories/ookla/speedtest-cli/script.deb.sh | sudo bash
sudo apt install speedtest
speedtest --version
```

### 3.2 Download speedwatch and install dependencies

```bash
git clone https://github.com/aragno-tech/speedwatch
cd speedwatch
sudo apt install python3-dotenv python3-influxdb python3-requests python3-urllib3
```

> On systems without these packages: `pip3 install -r requirements.txt`, in a virtual
> environment if pip refuses. Then use that environment's `python3` in cron too.

### 3.3 Configure `.env`

```bash
cp .env.example .env
chmod 600 .env
```

Edit `.env` with the credentials from your checklist:

```
STORAGE=influxdb
INFLUXDB_URL=eu-central-1-1.aws.cloud2.influxdata.com   # host only, no https://
INFLUXDB_TOKEN=your_all_access_token_here
INFLUXDB_BUCKET=speedwatch
DEVICE_HOST=pi-home        # label for this device
DEVICE_ADDRESS=home        # location label
MONITOR_SERVER_IDS=8018,12919,31861
```

### 3.4 Verify the connection

```bash
python3 speedwatch.py --test-write
# Expected: influxdb write OK
# On a wrong token, URL or bucket: influxdb write FAILED, with the reason
```

Then in InfluxDB Cloud, go to **Data Explorer**, select your bucket and the
`Ookla` measurement — you should see a data point appear.

### 3.5 Schedule speed tests

```bash
crontab -e
```

Add (runs every 30 minutes):

```
*/30 * * * * cd /path/to/speedwatch && python3 speedwatch.py >> cron.log 2>&1
```

---

## Part 4 — Connect Grafana to InfluxDB

### 4.1 Add InfluxDB as a data source

1. In Grafana, go to **Connections → Data sources**
2. Click **+ Add new data source**
3. Search for and select **InfluxDB**
4. Configure:

| Field | Value |
|-------|-------|
| Query language | **InfluxQL** |
| URL | `https://eu-central-1-1.aws.cloud2.influxdata.com` (full URL with `https://`) |
| Database | `speedwatch` (your bucket name) |
| User | your bucket ID (the hex ID from Part 1 step 1.2) |
| Password | your all-access API token |
| HTTP Method | GET |

5. Click **Save & Test** — you should see a green "datasource is working" message

> The bucket ID (not the bucket name) goes in the User field. Find it on the InfluxDB
> Buckets page. The API token goes in Password.

### 4.2 Create a dashboard

1. Click **+** in the sidebar → **New dashboard**
2. Click **+ Add visualization**
3. Select your InfluxDB data source

For each panel, switch to **Code** mode in the query editor and enter one of these queries:

**Download speed**
```sql
SELECT "download" FROM "Ookla" WHERE $timeFilter GROUP BY "server"::tag
```

**Upload speed**
```sql
SELECT "upload" FROM "Ookla" WHERE $timeFilter GROUP BY "server"::tag
```

**Ping and jitter**
```sql
SELECT "ping", "jitter" FROM "Ookla" WHERE $timeFilter GROUP BY "server"::tag
```

**Packet loss**
```sql
SELECT "ploss" FROM "Ookla" WHERE $timeFilter GROUP BY "server"::tag
```

Select **Time series** visualization for each panel, give it a title, and save.

---

## Finding Ookla server IDs

Both modes use `MONITOR_SERVER_IDS` to define a pool of preferred servers.

```bash
speedtest -L
```

Pick stable servers geographically close to you and add their IDs as a comma-separated list:

```
MONITOR_SERVER_IDS=8018,12919,31861
```

---

## How often to test: the Ookla rate limit

Since the end of October 2026, Ookla has refused tests that worked before, with
this message:

```
Limit reached: Too many requests received. You may run the Speedtest CLI on a
single computer for personal, non-commercial use only.
```

We have found no published number or announcement from Ookla. What we know is
from experience:

- One Pi testing every 15 minutes was refused from October 30, 2026, after
  running that way without trouble. Other projects reported the same from that
  day ([speedtest-tracker discussion](https://github.com/alexjustesen/speedtest-tracker/discussions/2909)).
- The same Pi has since tested every 30 minutes, with the server list fetched
  once a day. It was refused once in the two months after that, when several
  servers were tried right after each other.
- It may count per internet connection rather than per device. That is a guess in the
  same discussion, based on one user with several instances. With more than one device
  or tool behind the same connection, test less often.

If you are refused, test once an hour or less:

```
0 * * * * cd /path/to/speedwatch && python3 speedwatch.py >> cron.log 2>&1
```

When Ookla refuses a test, speedwatch stops calling Ookla for one hour. The pause
doubles if the next test is refused too, up to 24 hours, and ends when a test
succeeds. When a server fails for another reason, at most three others are tried, with
90 seconds between them. You get one email per episode. The pause is stored in
`var/throttle_block`, and skipped runs are logged in `log/server_skip.log`. The
pause leaves a gap in the speed results. Ping and name lookup are not affected.

---

## Data Reference

The speedwatch script writes to InfluxDB with this structure:

| Element | Value |
|---------|-------|
| Measurement | `Ookla` |
| Tag: host | hostname of the Pi |
| Tag: address | location label (from `.env`) |
| Tag: server | e.g. `NextGenTel AS - Oslo (id: 8018)` |
| Field: download | Mbps (float) |
| Field: upload | Mbps (float) |
| Field: ping | milliseconds (float) |
| Field: jitter | milliseconds (float) |
| Field: ploss | percent (float); left out if Ookla did not report it |
| Field: ip_version | 4 or 6, the IP version the test ran over; left out if unclear |

`lib/pingtest.py` writes two more measurements. Example cron line:

```
* * * * * cd /path/to/speedwatch && python3 lib/pingtest.py 8.8.8.8 example.com 2>> pingtest.err.log
```

| Measurement | Tags | Fields |
|---------|-------|-------|
| `ping` | host, address, url, load (`idle` or `speedtest`) | ploss, min, avg, max, jitter |
| `dns` | host, address, url | resolved (1 or 0), resolve_ms |

A failed name lookup is stored as `resolved=0` and not as packet loss, since no
ping was sent. The lookup time is what the system needed to answer. If the system
caches names, as systemd-resolved does, it can be the time of a cached answer.

Points that cannot be delivered wait in `var/outbox.db`. The next run of `speedwatch.py`
or `pingtest.py` sends them with the time they were measured. A point InfluxDB rejects, for
example because it is older than the retention period, is set aside so it does not block the
others. It stays in the same file with `rejected_at` and the reason in `last_error`, and the
log gets a warning.
