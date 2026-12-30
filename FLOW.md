# Speedwatch Flow — no-args invocation

```
python3 speedwatch.py
        │
        ▼
 open_run_line()
        │
        ▼
 is_throttle_blocked()?  YES ──► log, flush_outbox(), exit without calling Ookla
        │ NO
        │
        ▼
 get_server_candidates()
   ├─ speedtest -L (cached 24 h) ─────► list of {id, name} servers
   ├─ read var/last_server_id
   └─ if MONITOR_SERVER_IDS set:
       └─ rotate through those IDs; fallbacks = remaining -L servers
      else:
       └─ preferred = first SERVER_COUNT servers from -L; fallbacks = rest
        │
        ▼
 run_test_for_server(preferred_id)
        │
        ├─► is_throttle_blocked()?  ◄── reads var/throttle_block
        │       │
        │     YES └──► write_log(throttle block)
        │               write_server_log(SKIP reason=throttle_block)
        │                   │
        │                   ▼
        │               return False ──────────────────────────────┐
        │                                                           │
        │      NO                                                   │
        │       │                                                   │
        ▼       ▼                                                   │
   run_speedtest(server_id)                                         │
   └─ /usr/bin/speedtest -f json -s <id>                           │
      stopped after 180 s                                           │
        │                                                           │
        ├─► "Limit reached" in stderr/stdout?                       │
        │       YES └──► set_throttle_block() (1 h, doubles to 24) │
        │                write_log + send_email                     │
        │                write_server_log(SKIP reason=rate_limit)   │
        │                return False ──────────────────────────────┤
        │       NO                                                   │
        ├─► stdout empty?                                            │
        │       YES └──► write_log                                  │
        │                write_server_log(SKIP reason=no_output)    │
        │                return False ──────────────────────────────┤
        │       NO                                                   │
        ▼                                                           │
 parse_speedtest_json(stdout)                                       │
        │                                                           │
        ▼                                                           │
 write_result(tags, fields)                                        │
   ├─ STORAGE=influxdb → deliver(); var/outbox.db if it fails      │
   ├─ STORAGE=sqlite   → storage_sqlite.write_record()             │
   └─ STORAGE=both     → both of the above                         │
        │                                                           │
        ▼                                                           │
 write_log(result line)                                            │
        │                                                           │
        ▼                                                           │
   return True                          return False ◄─────────────┘
        │                                   │
        ▼                                   ▼
 record_server_used()            is_throttle_blocked()?
   ├─ write var/last_server_id     │
   ├─ read var/known_servers      YES └──► write_server_log(SKIP fallbacks)
   └─ if new server:               │           no fallbacks attempted
       write_log + send_email      │
                                   NO
                                   │
                                   └─► try up to 3 fallbacks, 90 s apart
                                         write_server_log(FALLBACK preferred→fallback)
                                         run_test_for_server(fallback_id)
                                               (same flow as above)
                                               │
                                      ┌────────┴────────┐
                                    any             all fail
                                   succeed               │
                                      │           write_log + send_email
                                      ▼
                            record_server_used(preferred_id)
        │
        ▼
 flush_outbox()  (send points an earlier run had to buffer)
        │
        ▼
 close_run_line()
```
