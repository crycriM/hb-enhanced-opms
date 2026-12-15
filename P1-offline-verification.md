# P1 `post_only_required`: offline Hummingbot verification

Task `task_d7dcde09fda6`, dispatch `ctx_eddc8ae93fcc`. No production edits, exchange endpoints, push or deployment.

**Verdict:** the change is test-first, both quote legs propagate the flag, and the stub suite is green.
There is one Medium lifecycle defect on the explicit-`False` path. The reviewed Keeper cannot reach it.

## SHAs

| Repo | Code commit | Direct parent (tests only) | Worktree after runs |
|---|---|---|---|
| hb-enhanced-opms | `68111b91592126cee3366990e5154840fed4c167` | `bd82af810020960ba4c046dec113a121a74f52a9` | clean (before this report) |
| mm-core | `684cb0c7b5656e3252f589626f24d27639ea88c7` | `4bd2b04` | clean |
| perp-bot | `58db811f970a2950ad474b957e9c20dcf8fa2523` | `b3bd5d0` | clean |

`dlmm_bot` was not in the reviewed set. The full suite imported it from the main checkout (`71f5a63`).

## Findings, ranked

### 1. Medium (latent): a rejected quote leg is still "expected" live

The guard sits in `_quote_create_actions` (`perp_mm_controller.py:1032`). `expected` is built from
`_executable_quote_specs` (`:817`, `:830`, `:1089`), which still includes the rejected leg.

Probe results with `post_only_required=False` on both legs, driving `determine_executor_actions`:

- At t=15 s the quote liveness circuit opens.
- With 0.5 held, it emits a reduce-only passive-aggressive flatten (15 s limit, then crosses).
- With a two-account basket configured, the other account's next `PortfolioStopBook.update` returns
  `('emergency', 0.0)`. This happens even when the rejecting leg is flat.

With one leg `False`, the healthy leg is cancelled and recreated every other cycle and the circuit never trips.
This case needs a mutated `OrderSpec`: `QuoteSpec` has one flag for both legs.

- **Reach:** the Keeper at `58db811` hard-codes `True` and `QuoteSpec` defaults to `True`.
  `InProcessClient.send_intent` accepts `False`, so any other producer reaches it.
- **Why tests miss it:** the new tests call `_quote_create_actions` directly.
- **Suggested fix (not applied):** also filter `post_only_required` in `_executable_quote_specs`, and log there.
  Keep the existing guard as the last line of defence. Add a multi-cycle test.
  Applied in memory only, the filter gave no trip, no flatten, no basket emergency and no churn.
  The log move and the new test are not exercised.

### 2. Low: `mm-core` must land first

`pyproject.toml` lists `mm_core` unpinned. The `hummingbot` env's default install imports the main checkouts,
and main `mm-core` is `a0b00a7`, without the field.

- This HEAD against `a0b00a7`: 12 of 25 bridge tests fail.
- In production, `intent_to_order_specs` would raise `AttributeError` from `determine_executor_actions`
  (`:332`, outside `control_task`'s `try`), so a quoting cycle emits no actions.
- By inspection, perp-bot `58db811` on the old `mm-core` raises `TypeError` in the Keeper's `QuoteSpec(...)` call.

Land and install in the order mm-core, perp-bot, opms.

### 3. Low (pre-existing): `tests_real/` is red

I ran it offline, although it is outside the stub assignment: 19 failed, 85 passed.
The failing set is identical on `1bde76c` (pre-P1) with the same dependencies, so P1 adds no new failure there.
The failures include the real-class `LIMIT_MAKER` quoting tests, so there is **no real-class evidence for P1**.
The cause is **undiagnosed**: a further diagnostic command was denied as out of scope.

## Reviewed and correct

- **Both legs:** `perp_mm_bridge.py:192` and `:199` copy the flag.
- **Explicit `False`:** no create action, one `ERROR` log per leg (subject to finding 1).
- **Valid `True`:** still `BufferedMakerExecutorConfig` with `LIMIT_MAKER`. The diff does not touch price,
  amount, `position_action` or leverage.
- **Routing:** de-risk and emergency paths do not use `OrderSpec` and are unchanged.
- **Venue mapping (source reading only):** local HB `2bfaccc4` maps `LIMIT_MAKER` to `tif: Alo`
  (`hyperliquid_perpetual_derivative.py:631-632`). That checkout has local modifications in other files.

## Not verified

- **Real-Hummingbot parity gate** (decision-log diff against native `dex_executor`): UNVERIFIED.
- **Live gate** (venue ALO behaviour, acks, rejects, fills): UNVERIFIED.
- mm-core's and perp-bot's own test suites: not run.

## Commands

Every run had no network and a read-only filesystem, apart from the scratch directory.

```bash
S=/tmp/claude-1000/s/764142137163/scratchpad
W=/home/christian/orca/workspaces
PY=/home/christian/miniforge3/envs/hummingbot/bin/python     # Python 3.13.15
# $S/run.sh, in essence:
bwrap --unshare-net --die-with-parent --ro-bind / / --dev /dev --proc /proc --tmpfs /tmp --bind $S $S \
  --unsetenv HYPERLIQUID_PRIVATE_KEY --setenv PYTHONDONTWRITEBYTECODE 1 \
  --setenv PYTHONPATH "$SRC:$MM:$PB:$S/plug" "$@"
# SRC, MM, PB default to the three reviewed worktrees' src/; plug/ only prints import paths.

cd $W/hb-enhanced-opms/lighter-exec-fixes
# targeted -> 61 passed
$S/run.sh $PY -m pytest -p no:cacheprovider -p provenance -q tests/test_perp_mm_bridge.py \
  tests/test_perp_mm_controller_routing.py tests/test_perp_mm_provisional_gate.py \
  tests/test_equity_gates.py tests/test_audit_c10_hb_reconcile.py
# full stub suite -> 250 passed
$S/run.sh $PY -m pytest -p no:cacheprovider -p provenance -q tests
# red check: git archive bd82af8 src tests pyproject.toml | tar -x -C $S/red
#   SRC=$S/red/src, run tests/test_perp_mm_bridge.py from $S/red -> 5 failed, 20 passed
# old mm-core: MM=/home/christian/Python/github/amm-solution/mm-core/src, same file -> 12 failed, 13 passed
# tests_real (HEAD, and a 1bde76c archive) -> 19 failed, 85 passed each
$S/run.sh $PY -m pytest -p no:cacheprovider -p provenance -q tests_real \
  --ignore=tests_real/test_hyperliquid_mainnet_connector.py
# finding 1, and the in-memory fix
$S/run.sh $PY $S/probe_post_only_liveness.py
$S/run.sh $PY $S/probe_with_fix.py $S/probe_post_only_liveness.py
```

The probe scripts are in the session scratch directory and can be cleared by a reboot.
