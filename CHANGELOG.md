# Changelog

## v3.1.1

Changes since v3.0.0:

- Results are kept during an outage and delivered later with their original time
- Backs off when Ookla refuses tests, see "How often to test" in the setup guide
- Name lookups are measured separately from packet loss
- Packet loss is left empty when Ookla does not report it, instead of 0
- Installation fixed on Raspberry Pi OS and Debian
- Server certificates are verified for InfluxDB and Gmail
- The dashboard is open to the local machine only, unless you set `DASHBOARD_HOST`
- Many fixes to error handling

## v3.0.0

First public release.
