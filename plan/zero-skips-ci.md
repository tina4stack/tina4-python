# Task: zero skips in CI

**Outcome:** every CI leg reports 0 skipped, every test runs in some job, and a leg
that skips (or runs nothing) fails.

## Scope
- [x] Read the skip list from CI (PR #442, job 162557435920): 283 skipped across the 4
      split groups + 4 in the zero-dependency leg; graph job 11 skipped
- [x] Firebird (~85 skips): `firebird` marker (tests/conftest.py), main job deselects,
      firebird job runs `-m firebird` (256 cases, was ~23)
- [x] Credential-redaction host-less cases (192 skips, `[needs:free-port=N]`): `default_ports`
      marker, run in the new `isolated` job (no service containers)
- [x] OIDC (1 skip): `oidc` marker, Keycloak 26.0 + lab realm in the `isolated` job
- [x] psutil (1 skip): psutil added to the `test` extra (lock + licence inventory)
- [x] non-Linux memory case (1 skip): `non_linux` marker, new `non-linux` job (Windows + macOS)
- [x] graph connect-timeout + Arango bound (3 skips): dead gates (an engine URL standing in for
      "driver installed"); now `graph_live`, run in the graph job
- [x] Ultipa (11 skips in the graph job): `ultipa_lab`, deselected in CI (licence forbids hosted CI)
- [x] zero-dep leg `[driver]` (4 skips): `--deselect`, run in the main job
- [x] `scripts/assert_no_skips.py` on every leg: fails on skipped / failed / error / no summary

## Tests
- [x] firebird selection, real Firebird 5.0.2 in WSL: 256 passed, 0 skipped
- [x] isolated selection, real Keycloak in WSL: OIDC case PASSED; redaction cases pass
      (WSL has 5432 busy, so its postgres host-less cases skip there; CI asserts every
      default port is free first)
- [x] graph connect-timeout + Arango bound: 3 passed (WSL)
- [x] CI on PR #446 at 4c062cdb (run 52616769430): test 4 split groups 2753/2753/2753/2751 passed, 0 skipped;
      mongo 8 65 + 20, zero-dep 159 + 9, firebird 244, isolated 325, graph 35, non-linux 1 + 1; all 0 skipped

## Bugs
- [x] test_db_concurrency lock-holder race: the slow request could start before the holder
      held the row lock (fixed with an Event)
- [x] test_execute_returns_rows "on_postgres" case returned early on 5 of 6 engines (could not
      fail); parametrised to postgres only

## Commits
- c612c0c3  ci: run every test somewhere and fail any leg that skips
- 4c062cdb  ci: keep the host-less Firebird redaction cases out of the firebird job

## Status: Complete (PR #446, awaiting review)
