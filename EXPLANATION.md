# Wallet Engine V2: Explanation

## 1. Architecture

`WalletEngine` is an in-memory engine whose published state is **immutable**:

- `_Account` and `_Hold` are frozen records. Balances, held amounts and per-day usage are `MappingProxyType` views of dictionaries that are never mutated after publication.
- Every mutating operation reads the published records of the accounts it locked, builds replacement records in a private `_Draft`, runs every validation and every Decimal computation against that draft, and only then swaps the new records, ledger entries, holds and idempotency record into place inside one short critical section. The commit section contains assignments and object construction only, so it cannot fail halfway.
- Readers take the same short critical section to fetch references, so they observe either the whole pre-state or the whole post-state of any operation.

### Concurrency strategy

| Lock | Scope | Order |
| --- | --- | --- |
| idempotency-key lock | one per key, created on demand | taken first (at most one per operation) |
| account locks | one per account | taken next, in ascending `account_id` order |
| publish lock (`_meta`) | shared dictionaries, ledger, hold sequence, rates | innermost; never held while acquiring another lock |

- Operations on disjoint accounts run in parallel; operations sharing an account serialize on that account. There is no engine-wide lock held for an operation's duration.
- The fixed global order (key → sorted accounts → publish) makes deadlock impossible; locks are released by `ExitStack`/`with`, also on exceptions.
- Duplicate requests with one key serialize on the key lock; the second sees the first's record and replays.
- A hold's mutable state is only changed by operations holding its `from_account` lock (capture also holds `to_account`), so hold state cannot race. `expire_holds` locks every account that owns a due hold, then re-checks under those locks.
- Exchange rates are read once per operation (one consistent snapshot of the rate table).
- Known trade-off: key locks are retained for the engine's lifetime (as are idempotency records).

## 2. Financial invariants

1. `balances >= 0`, `held >= 0`, `available = balance - held >= 0`, computed exactly (precision 250).
2. `held[a][c]` = sum of `remaining_amount` over ACTIVE holds of `(a, c)`.
3. Per hold: `captured + released + remaining <= source_amount` (equal unless EXPIRED); `captured_target_amount = T(captured) <= target_amount`; daily-limit contribution `= V(captured + remaining)` while ACTIVE and `V(captured)` once terminal.
4. Ledger replay from initial balances reproduces every balance and every `*_balance_after`; numbers are contiguous.
5. Per-currency conservation: initial total + FX inflows − FX outflows = current total.
6. A failed operation (including any lazy expiration it would have performed) changes nothing.

## 3. The three remediated financial defects

### R1 — `capture_hold` atomicity and cumulative settlement

*Defect:* the old capture mutated `hold.captured_amount` and `hold.remaining_amount`, then computed `captured_target_amount + cap_tgt` through a helper that raised `ValidationError` when the cumulative target reached `10^100`. Per-capture rounding could push the cumulative target past the snapshotted `target_amount`, so a hold could be left half-updated while balances, held funds and ledger were unchanged.

*Fix:* (a) prepare-then-commit: every value (hold totals, balances, held amounts, daily-limit split, versions, ledger entry, receipt) is computed in the draft before anything is published; (b) **cumulative settlement**: `T(x) = target_amount` when `x == source_amount`, otherwise `ROUND_HALF_EVEN(x · rate)`. A capture credits `T(captured_after) − T(captured_before)`. `T` is monotone and `T(S) = target_amount`, so cumulative credits can never exceed the snapshot (the overflow is impossible by construction) and a hold captured in full in any split credits exactly `target_amount`. This changes partial-capture rounding from per-capture to cumulative; PROMPT.md documents it (Example 6).

*Regression:* `test_r1_cumulative_target_cannot_exceed_snapshot_or_corrupt_state` builds a hold whose target is exactly `10^100 − 1` with per-capture rounding that previously summed to `10^100`. On commit e99a881 the final capture raises `ValidationError` after partial mutation; now it settles the exact remainder. Further tests compare complete public state (accounts, holds, ledger, idempotency records, daily usage) before and after rejected captures following several partial captures, including the exact `10^100` receiver boundary.

### R2 — Partial-release daily-limit bypass

*Defect:* each partial release refunded `min(ROUND_HALF_EVEN(r · rate), remaining_reservation)` independently. With limit 0.01 USD, rate 1 JPY = 0.006 USD and a 2 JPY hold (reserving 0.01), releasing 1 JPY refunded 0.01 and the remaining 1 JPY could then be captured with zero consumption, so spending could exceed the limit without bound.

*Fix — conserved valuation:* a hold's contribution is always recomputed from cumulative totals as `V(captured + remaining)`, where `V(0) = 0`, `V(S) = daily_limit_amount`, and otherwise `V(x) = max(ROUND_HALF_EVEN(x · snapshotted rate), one minor unit)` (no minor unit when the hold reserved nothing). Why it is safe:

- `V` is monotone, so a release refunds `V(c + r_before) − V(c + r_after) >= 0`, and the sum of all refunds is `daily_limit_amount − final contribution <= daily_limit_amount`.
- While a hold is active its contribution covers the worst case (everything still capturable is captured), so nothing that can still be spent has been refunded.
- Captures change nothing (`captured + remaining` is unchanged); only the reported split moves to `captured_daily_limit_amount = V(captured)`.
- At a terminal state exactly `V(captured)` remains, the valuation of what was actually spent; the minor-unit floor means a positive spend under a reserving hold never values at zero (matching the existing zero-valuation rule for transfers and hold creation).
- All refunds go to `hold.daily_limit_day`, using the creation-time rate.

I considered keeping the full reservation until the hold is terminal (the conservative option). It is safe, but it over-blocks legitimate partial releases. The cumulative valuation is equally safe and refunds every unit of capacity that can no longer be spent. Example 4's documented numbers are unchanged under the new rule.

*Regression:* `test_r2_exact_audit_scenario_release_then_capture_cannot_exceed_limit` replays the audit values (fails on e99a881: usage 0.00 after the release). `test_r2_every_capture_release_ordering_conserves_reservation` exhaustively runs every ordering of unit captures and releases on 1–5 JPY holds at six rates, with expiry at every position (1,920 sequences). After each step it checks usage against an independent `Fraction`-based `V`, and that refunds are never negative and never exceed the reservation. Further tests cover repeated cycles, cross-day releases, post-creation rate changes, KWD precision and failed releases.

### R3 — Decimal fingerprint precision truncation

*Defect:* `value.normalize()` under a 250-digit context rounded inputs with more than 250 significant digits before precision validation, so `Decimal("10." + "0"*260 + "1")` fingerprinted like `10.00` and replayed a stored success instead of raising `ValidationError`.

*Fix:* `_canonical_decimal` derives an exact canonical tuple from `as_tuple()`. It strips trailing zero digits and adjusts the exponent with integer arithmetic, preserving the sign and every non-zero digit with no context rounding. Ordering: a static check rejects amounts with more than 3 significant fractional digits (no currency accepts them). When the hold exists, precision against `hold.source_currency` is validated **before** the idempotency lookup. A malformed amount therefore always raises `ValidationError`, never replays, never conflicts and never stores a record. Precision checks for all amounts now use the same exact digit count.

*Regression:* `test_r3_long_invalid_capture_amount_cannot_replay_valid_receipt` / `..._release_...` (fail on e99a881 because the request replays), plus equivalence tests (`10`, `10.0`, `1E+1`, `0.1E+2`, 300 trailing zeros, `10…0E-260`) and invalid-value tests (more than 250 significant digits, more than 250 fractional digits, negative, zero, `-0`, `0E-5`, `1E+100`, KWD-scale on USD). Each checks that complete public state is unchanged and no record was created.

## 4. Lazy expiration

A hold is due once `expires_at <= t`. Besides the global `expire_holds(as_of)` sweep, each fresh (non-replayed) `execute_transfers`, `create_hold`, `capture_hold` and `release_hold` expires the due holds of its participating accounts as part of its own draft, before its balance and limit checks. Semantics chosen and documented:

- The expiry is committed **only if** the operation commits, which keeps the "failed operation changes nothing" invariant without exception.
- No extra version bumps: each participant is bumped once by the operation, and versions are checked against the pre-expiry state, so a client's freshly read version stays valid.
- Replays never expire anything; reads never expire anything.
- Capturing/releasing a hold that is itself due raises `HoldExpiredError` and commits nothing.

## 5. Timezones and DST

`daily_limit_tz` accepts `datetime.timezone` or `zoneinfo.ZoneInfo`. The accounting day is `instant.astimezone(tz).date()`. The engine always maps UTC to local time and never local to UTC, so non-existent or ambiguous local times cannot arise. 23- and 25-hour days, both repetitions of the fall-back hour, and exact local midnights behave correctly. Hold refunds go to the hold's creation-day bucket. The DST tests build a real `ZoneInfo` from an embedded TZif blob with the US rule `EST5EDT,M3.2.0,M11.1.0`, so they run on machines without a tz database. They also run against `ZoneInfo("America/New_York")` when one is installed.

## 6. Independent randomized oracle

`tests/test_wallet_oracle.py` contains `ShadowWallet`, written from the specification:

- money as integers of minor units; rates as `Fraction`; explicit integer round-half-even (a different algorithm from the engine's Decimal quantize);
- its own accounts, statuses, versions, rates, holds (all totals, snapshots, `V`/`T` values), lazy and global expiry, per-local-day usage, idempotency records with TTL, ledger;
- before each call it **predicts** success (with exact results), replay, or the exact exception class including precedence; the engine call is then compared; unexpected exceptions fail the test (no blanket `except`).

After **every** operation the harness compares all account snapshots, all holds (every field), daily usage for every local day touched, every new ledger entry, and every idempotency record's operation, timestamps and metadata. It also checks structural invariants on the engine's own snapshots.

Run facts (seeds 42, 1337, 20261201, 20261203; zones UTC, UTC+05:30, a DST zone, UTC−08:00; all five currencies): **6,000 operations**, of which 5,710 were predicted and compared (2,312 successes, 107 replays, 3,291 exact-class errors) and 290 were configuration steps applied to both sides (rate changes, account creation, sweeps before any commit). Full state was compared after each of the 6,000.

Limitations: the oracle is sequential (concurrency is covered by `tests/test_wallet_concurrency.py`); magnitudes stay far below `10^100` (covered by focused tests); fingerprints are verified observationally (replay vs conflict). The legacy `PropertyAndRandomizedInvariantTests` in `test_wallet_v2.py` is kept as an additional invariant checker and is labelled as **not** an oracle.

## 7. Mutation testing

`scripts/build_mutants.py` regenerates each mutant from the final reference by one literal substitution that must match exactly once. `scripts/run_mutants.py` requires, per mutant: exactly one marked diff hunk; a clean import; the designated tests pass on the reference and fail on the mutant through assertions or domain errors (never import/attribute/type errors); and the full suite fails.

| Mutant | Intended defect | Designated detecting test(s) |
| --- | --- | --- |
| m1 | `_is_due` uses `<` instead of `<=` | `test_expiration_exact_boundaries_and_repeated_expiration`, `test_transfer_at_exact_expiry_lazily_expires_and_commits_once` |
| m2 | `ROUND_HALF_UP` instead of `ROUND_HALF_EVEN` in conversion | `test_cross_currency_transfer_and_bankers_rounding_midpoints` |
| m3 | capture settles at the live rate, not the snapshot | `test_scenario_1_hold_captures_at_snapshotted_rate_after_rate_change` |
| m4 | expiry refunds usage to the expiry timestamp's date, not `daily_limit_day` | `test_scenario_4_expired_hold_processed_after_daily_boundary_does_not_corrupt_new_day`, `test_lazy_cross_day_expiry_refunds_original_day_only` |
| m5 | idempotency TTL boundary `<=` instead of `<` | `test_idempotency_record_contents_and_exact_expiration_boundary` |
| m6 | transfers check total balance, so held funds are spendable | `test_transfer_cannot_spend_held_funds` |
| m7 | capture adds its daily-limit value to usage again | `test_capture_hold_does_not_double_count_daily_limit` |
| m8 | transfers publish each leg's balances before later legs are validated | `test_failed_later_leg_rolls_back_earlier_legs_completely` |

Result: **8/8 killed** for their intended defects (see RUN.md for the command and the recorded output).

## 8. Validation results (2026-12-03, Python 3.11.9)

- 125 tests (43 original + 47 V2 + 14 regression + 8 concurrency + 12 time/DST + 1 oracle), passing in three consecutive `-W error` runs.
- Starter: 0 of 125 tests pass; every failure comes from `NotImplementedError` or missing configuration validation, with no import or setup errors.
- 7/7 worked examples in PROMPT.md pass via `scripts/run_examples.py`.
- The principal regression tests for R1, R2 and R3 fail on commit e99a881 and pass on the remediated reference.
