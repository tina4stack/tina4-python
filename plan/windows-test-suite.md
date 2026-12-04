# Task: The full Python suite green on Windows with every service provisioned

**Outcome:** on the Windows 11 maintainer box, `uv run pytest` with `TINA4_REQUIRE_SERVICES=1` and
the lab services (tina4-documentation `lab/`, `lab-env.ps1` / `lab-env.sh python`) runs to the end
with zero failures, zero un-excused skips and no hang. Branch `fix/windows-test-suite` off `origin/v3`
(fa06e1b3). Follows `plan/windows-test-portability.md` (#332), which made the suite pass on Windows
WITHOUT services.

## Scope
- [x] Baseline full run at origin/v3 (fa06e1b3), no services: STOPPED at ~7% on the home-write incident (below)
- [x] The suite never writes into the real user home (session HOME + USERPROFILE sandbox)
- [x] Platform-skipped modules that can run on Windows made to run: browser-open gate, port takeover
- [x] Lab run classification (runs 3/4, partial): ODBC driver absent, hard-coded service ports, Arango connect retries
- [x] Fix the causes found so far (framework bugs in the framework, at parity; test reads on canonical names)
- [x] W-php's six parity candidates checked in Python on Windows (2 applied, 4 measured/read N/A)
- [ ] Full run at HEAD with the lab services and `TINA4_REQUIRE_SERVICES=1`: 0 failed
- [ ] PR into v3 (DCO sign-off), Linux CI green

## Parity
| # | Framework bug | Python | PHP | Ruby | Node |
|---|---|---|---|---|---|
| 1 | Port-takeover Windows holder lookup matched `:<port>` anywhere in a `netstat -ano` row: port 5123 was "held" by a listener on 51230-51239 or by a connection whose FOREIGN end was 5123 | fixed: `netstat_holders()` matches the local address's port exactly | same bug `Tina4/PortTakeover.php:222` (relayed) | same bug `lib/tina4/port_takeover.rb:144` (relayed) | same bug `packages/core/src/portTakeover.ts:153` (relayed) |
| 2 | Boot probe bound 127.0.0.1 + SO_REUSEADDR whatever host the server binds: a stale Tina4 server on TINA4_HOST went unseen and the real bind died (10048 / EADDRINUSE); on Windows every 0.0.0.0 server missed its takeover (a specific bind succeeds beside a wildcard listener). Also listened, accepting then dropping early clients | fixed: `_find_available_port(port, host)` probes via `_bindable` (server's host + options, bind only) | W-php fixed its bind-only probe + SO_EXCLUSIVEADDRUSE | relayed | relayed |
| 3 | Arango adapter ignored TINA4_GRAPH_CONNECT_TIMEOUT (python-arango: 3 urllib3 retries, 1/2/4s backoff, x3 resolver tries: ~18s refused, 50s+ black hole) and leaked the resolver's raw ConnectionAbortedError | fixed: one bounded attempt, ConnectionError -> GraphConnectTimeout | n/a (own HTTP client) | n/a | n/a |
| - | W-php candidates measured N/A in Python: dev secret replace (Python appends in place; persisted with the file held open), takeover kill (`os.kill` = TerminateProcess; reclaim test passes on Windows), `2>/dev/null` / `cd` shell strings (Dockerfile templates only), `.exe`-only which (batch_spawn uses PATHEXT) | | | | |

## Harness causes fixed (test side)
| Cause | Fix | Files |
|---|---|---|
| The AI installer writes `Path.home()/.claude/skills` by design; test_ai.py had no home isolation, and group E's per-test `HOME` is ignored on Windows (`Path.home()` reads `USERPROFILE`). MEASURED 2026-12-04: a run rewrote the developer's real `~/.claude/skills` | conftest gives the session and every child a throwaway `HOME` + `USERPROFILE` at import; group E sets `USERPROFILE` too | conftest, test_parity_group_e, test_suite_home_isolation (new) |
| `install_selected("all")` runs `pip install --upgrade tina4-ai` with the first pip on PATH | that test runs with no pip on PATH and asserts the no-pip branch | test_ai |
| Browser-open gate skipped on Windows (`#!/bin/sh` opener) | Python opener run by this interpreter; forward-slash paths in `BROWSER` (webbrowser shlex-splits it) | test_browser_open_gate |
| Port takeover skipped on Windows ("the lab + dev are POSIX") | portable spawn/kill; READY-line readiness (a never-accepting listener's backlog of 5 fills, then Windows refuses every probe); the child reports its own PID (a uv venv `python.exe` is a launcher) | test_port_takeover_contract |
| Hard-coded CI ports (6379, 6380, 6381, 11211, 27017, 1883, MinIO 9100 = another project's server on this box) | read the canonical names: TINA4_TEST_REDIS/VALKEY/MEMCACHED/MONGO/REDIS_AUTH/MQTT_URL and the new TINA4_TEST_S3_URL (fixture line + CI env), tagged skip reasons | test_cache_backends, test_db_query_cache, test_mqtt, test_mqtt_session, test_realtime_files, test_env_contract.json, test.yml |
| ODBC DSN names `{PostgreSQL Unicode(x64)}`, not installed on this box (only SQL Server drivers): 59 IM002 failures | conftest skips the live ODBC cases `[needs:odbc-driver]` (listing installed drivers) when the DSN's driver is absent; never under CI | conftest |

## Tests (no mocks; each proven red by mutation or red-before-fix, on Windows)
| Test | Red proof |
|---|---|
| test_suite_home_isolation (3, new) | SESSION_HOME = real home: 3/3 red; drop USERPROFILE (HOME only, the original bug): 3/3 red |
| test_browser_open_gate (7, now run on Windows) | `_should_open_browser` always True: 5 red; always False: 1 red |
| test_port_takeover_contract (5, now run on Windows) | identity gate removed: 2 red |
| test_a_listener_on_a_longer_port_number_does_not_hold_the_port (new) | old substring match: red (`refused_foreign`) |
| test_boot_reclaims_a_stale_tina4_server_on_the_address_it_binds (new) | old probe: red (server died, WinError 10048); also red on Linux by construction |
| test_arango_connect_honours_the_bound[black-hole, refusing-listener] (new) | old adapter: 2 red (64s, raw ConnectionAbortedError) |

## Bugs
- [x] (1) netstat prefix/foreign-end match (Python); PHP/Ruby/Node relayed
- [x] (2) boot probe on the wrong host/options + listening probe (Python); relayed
- [x] (3) Arango connect ignores its bound; raw ConnectionAbortedError
- [x] Suite wrote into the real user home on Windows (test harness)
- [x] Suite ran `pip install tina4-ai` against the first pip on PATH (test harness)
- Remaining `[needs:...]` on this box, listed in the report: `[needs:odbc-driver]` (psqlODBC x64 not installed: a host install for the user to decide), `[needs:ultipa]` (not provisioned), `[needs:symlink-privilege]` (Developer Mode off: a system setting for the user), `[needs:os=posix]` (fork, SIGHUP, single-child SIGINT, pty, ru_maxrss, the four-slash SQLite path), `[needs:os=linux]` (procfs memory).

## Commits
- 0fda28e8  fix: the suite never writes the real user home; port takeover matches the exact port on Windows
- 20a8690c  fix: boot probe binds the server's own host; Arango connect honours its bound; tests read canonical service names
- daa006c3  test: live ODBC cases skip [needs:odbc-driver] where the DSN's driver is not installed; MQTT and query-cache tests read canonical names

## Status: In Progress (full lab run at HEAD running)
