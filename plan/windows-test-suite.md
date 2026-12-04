# Task: The full Python suite green on Windows with every service provisioned

**Outcome:** on the Windows 11 maintainer box, `uv run pytest` with `TINA4_REQUIRE_SERVICES=1` and
the lab services (tina4-documentation `lab/`, `lab-env.ps1` / `lab-env.sh`) runs to the end with zero
failures, zero un-excused skips and no hang. Branch `fix/windows-test-suite` off `origin/v3`
(fa06e1b3). Follows `plan/windows-test-portability.md` (#332), which made the suite pass on Windows
WITHOUT services.

## Scope
- [x] Baseline full run at origin/v3 (fa06e1b3), no services: STOPPED at ~7% on the home-write incident (below)
- [x] The suite never writes into the real user home (session HOME + USERPROFILE sandbox)
- [x] Platform-skipped modules that can run on Windows made to run: browser-open gate, port takeover
- [ ] Full run, no services, with the sandbox; classify every failure and skip by cause
- [ ] Fix the Windows-only causes (framework bugs in the framework, at parity)
- [ ] Full run with the lab services and `TINA4_REQUIRE_SERVICES=1`
- [ ] Classify and fix what the service run exposes
- [ ] PR into v3 (DCO sign-off), Linux CI green

## Parity
| # | Framework bug (Windows) | Python | PHP | Ruby | Node |
|---|---|---|---|---|---|
| 1 | Port-takeover holder lookup matched `:<port>` anywhere in a `netstat -ano` row: port 5123 was "held" by a listener on 51230-51239 or by a connection whose FOREIGN end was 5123, so a free port was refused as held by a non-Tina4 process | fixed: `netstat_holders()` matches the local address's port exactly | same bug: `Tina4/PortTakeover.php:222` (relayed to W-php) | same bug: `lib/tina4/port_takeover.rb:144` (relayed to W-ruby) | same bug: `packages/core/src/portTakeover.ts:153` (relayed to W-node) |

## Harness causes fixed (test side)
| Cause | Fix | Files |
|---|---|---|
| The AI installer writes `Path.home()/.claude/skills` by design; test_ai.py had no home isolation, and group E's per-test `HOME` is ignored on Windows (`Path.home()` reads `USERPROFILE`). MEASURED 2026-12-04: a full run rewrote the developer's real `~/.claude/skills` | conftest gives the session and every child a throwaway `HOME` + `USERPROFILE` at import; group E sets `USERPROFILE` too | conftest, test_parity_group_e, test_suite_home_isolation (new) |
| `install_selected("all")` runs `pip install --upgrade tina4-ai` with the first pip on PATH (the system Python's, on a dev box) | that test runs with a PATH that holds no pip, and asserts the no-pip branch | test_ai |
| Browser-open gate skipped on Windows as `[needs:posix]`: the marker opener was a `#!/bin/sh` script | the opener is a Python script run by this interpreter; `BROWSER` carries forward-slash paths (webbrowser shlex-splits it in POSIX mode, which eats backslashes) | test_browser_open_gate |
| Port takeover skipped on Windows as `[needs:os=posix]` ("the lab + dev are POSIX") although the framework has a Windows path | portable spawn/kill helpers; wait on the child's READY line instead of connect probes (a never-accepting listener's backlog of 5 fills and Windows then refuses every probe); the child reports its own PID (a uv venv's `python.exe` is a launcher, so `proc.pid` is not the port holder) | test_port_takeover_contract |

## Tests (no mocks; each proven red by mutation, on Windows)
| Test | Mutation that turns it red |
|---|---|
| test_suite_home_isolation (3, new) | SESSION_HOME = the real home: 3/3 red; drop the USERPROFILE line (HOME only, the original bug): 3/3 red |
| test_ai::test_install_context_selection | (side-effect guard; the no-pip branch is asserted) |
| test_browser_open_gate (7, now run on Windows) | `_should_open_browser` always True: 5 red; always False: 1 red |
| test_port_takeover_contract (5, now run on Windows) | identity gate removed (`tina4_holders = holders`): 2 red |
| test_a_listener_on_a_longer_port_number_does_not_hold_the_port (new) | the old substring match: red (`refused_foreign`) |

## Bugs
- [x] (1) Windows netstat prefix/foreign-end match in port takeover (Python); PHP/Ruby/Node relayed to their workers
- [x] Suite wrote into the real user home on Windows (test harness)
- [x] Suite ran `pip install tina4-ai` against the system Python (test harness)
- Symlink tests (`[needs:symlink-privilege]`) need Windows Developer Mode, which is OFF on this box (measured: `mklink` "You do not have sufficient privilege"). Turning it on is a system setting for the user to decide.

## Commits

## Status: In Progress
