# Wallet Engine V2: Explanation

## Design

`WalletEngine` keeps everything in memory behind one re-entrant lock (`threading.RLock`):

1. **Accounts:** per-currency balances and held totals, an optional `daily_limit` (in `base_currency`), per-day usage, a `version` for optimistic concurrency (starts at `0`), and a status.
2. **Exchange rates:** directed pairs like `USD -> EUR`, stored as exact `Decimal`s with a UTC timestamp. Reciprocals are never auto-inverted, because reciprocals do not terminate and real bid/ask rates are asymmetric.
3. **Holds:** sequential IDs (`H-1`, `H-2`, ...) with snapshots of the settlement rate, full `target_amount`, `daily_limit_rate`, `daily_limit_amount`, and per-hold partial tracking (`remaining_amount`, `captured_amount`, `released_amount`, `captured_target_amount`, `captured_daily_limit_amount`, `remaining_daily_limit_amount`).
4. **Ledger:** append-only, 1-based, contiguous. Covers both `TRANSFER` and `HOLD_CAPTURE` (including multiple partial captures for the same `hold_id`).
5. **Idempotency store:** shared by `execute_transfers`, `create_hold`, `capture_hold` and `release_hold`. Keeps a canonical fingerprint, created/expiry times, the original receipt, and an immutable `MappingProxyType` metadata dictionary with a documented per-operation schema.
6. **Immutability:** every return type is a frozen dataclass using tuples and `MappingProxyType`, so callers cannot mutate internal state.

## Invariants (checked across 6,000 randomized steps)

1. Balances are never negative (`balances[a][c] >= 0`).
2. `0 <= held <= balance`, and `available = balance - held >= 0` computed with full working precision.
3. `held` equals the sum of `remaining_amount` over all `ACTIVE` holds on `(a, c)`.
4. For every `ACTIVE` hold, `captured_amount + released_amount + remaining_amount == source_amount`. For every terminal hold (`CAPTURED`, `RELEASED`, `EXPIRED`), `remaining_amount == 0` and `remaining_daily_limit_amount == 0`.
5. Replaying the ledger from initial balances reproduces every account balance and every `*_balance_after`.
6. Money is conserved per currency (`initial_total + fx_inflows - fx_outflows`).
7. Daily usage on day `d` equals outgoing `TRANSFER` base-currency equivalents on day `d` plus `sum(captured_daily_limit_amount + remaining_daily_limit_amount)` over all holds created on day `d`. Fully released and fully expired holds contribute `0`; partially captured holds that are later released or expired retain exactly their `captured_daily_limit_amount`.
8. Ledger numbers are `1..N` with no gaps, even after failed calls or replays.
9. No `float` anywhere.

## Precision, Magnitude Bounds, and Available Balance

- Five currencies covering three precision classes: `USD`, `EUR`, `GBP` (2), `JPY` (0), `KWD` (3).
- Inputs must be finite `Decimal`s. `int`, `float`, `bool`, `str`, `NaN`, `sNaN`, `Infinity`, and `-Infinity` are rejected.
- **Explicit magnitude bounds:** All accepted monetary inputs and computed monetary results must satisfy `value == 0` or `value.adjusted() < 100` (strictly `< 10^100`). Exchange rates must satisfy `10^-100 <= rate < 10^100` with at most `100` significant digits (excluding trailing zeros). Values outside these bounds—or arithmetic/conversion results exceeding `< 10^100`—raise `ValidationError` atomically and never leak `decimal.InvalidOperation`.
- **Precision-controlled arithmetic (`_CALC_PREC = 250`):** Every addition, subtraction, quantization, conversion, and `_Account.available_balance` calculation executes inside a `localcontext()` with `ctx.prec = 250`, preserving exact precision across the entire supported magnitude range (including values well above Python's default 28-digit context, such as 30-digit or `1E+60` balances).
- **Scale checking:** `_check_decimal_amount` inspects `as_tuple()` digits and exponent directly so scientific-notation values like `Decimal("1E+60")` and long trailing zeros like `Decimal("10.5" + "0"*120)` are handled cleanly, while excess precision (e.g., `Decimal("1.005")` for USD, `Decimal("10.5")` for JPY, `Decimal("1E-50")` for USD) is rejected with `ValidationError`.
- **Rounding & zero-value boundaries:**
  - Conversions round with `ROUND_HALF_EVEN`. If a settlement `target_amount` rounds to `0`, the operation fails atomically with `ValidationError`.
  - When a sender has an active `daily_limit` (including `0.00`), any positive outgoing foreign-currency transfer or hold whose `source_currency -> base_currency` valuation rounds to `0` under `ROUND_HALF_EVEN` is rejected atomically with `ValidationError`, preventing repeated sub-cent transactions from bypassing daily limits. When `daily_limit is None`, zero-rounded base-currency valuations are permitted.

## Exchange Rates, Holds, and Partial Capture / Partial Release

- Direct transfers snapshot the rate on each ledger entry.
- `create_hold` snapshots both the settlement rate/full `target_amount` (`source -> target`) and the daily-limit rate/`daily_limit_amount` (`source -> base_currency`). When `daily_limit is None` and no `source -> base_currency` rate exists, `create_hold` succeeds with `daily_limit_amount = 0`.
- **Partial capture (`capture_hold(..., amount=c)`) and partial release (`release_hold(..., amount=r)`):**
  - Omitting `amount` (`None`) operates on the full `remaining_amount`.
  - Partial operations with `0 < amount < remaining_amount` keep the hold `ACTIVE` (`resolved_at = None`), update cumulative `captured_amount`/`released_amount` and `remaining_amount`, settle partial captures at the snapshotted `exchange_rate` (rejecting zero-rounded partial target amounts), and proportionally reclassify or refund `remaining_daily_limit_amount` using the snapshotted `daily_limit_rate` clamped at `remaining_daily_limit_amount`.
  - Finalizing a hold (`amount == remaining_amount` or `amount is None`) settles or refunds the exact `remaining_daily_limit_amount` so rounding drift can never accumulate or leave negative usage, and transitions the hold to `CAPTURED` or `RELEASED`.
- **`expire_holds(as_of)`** expires all `ACTIVE` holds with `expires_at <= as_of`, reducing `held` by `remaining_amount` (never touching already-captured funds) and refunding `remaining_daily_limit_amount` to `hold.daily_limit_day` (preserving `captured_daily_limit_amount`). Each affected account's `version` is bumped once per call.
- `capture_hold` and `release_hold` raise `HoldExpiredError` if `timestamp >= expires_at` with zero state mutation, even if `expire_holds` has not run yet.

## Daily Limits

- Usage is bucketed per calendar day in `engine.daily_limit_tz` (default UTC).
- Transfers and hold creation consume the limit on their own timestamp's day. Full or partial `capture_hold` never double-counts daily usage.
- Release or expiry refunds only the uncaptured portion to `hold.daily_limit_day`, so processing a Day 1 hold on Day 2 never corrupts Day 2.
- Incoming credits and compensating transfers do not reduce outgoing usage.

## Idempotency, Retry Precedence, and Metadata Contract

- Each fingerprint is an immutable tuple of the operation name plus canonicalized inputs (enums, canonical decimals, UTC datetimes, sorted `(account_id, expected_version)` pairs, and `None` or normalized `Decimal` for optional partial `amount`).
- Active key (`created_at <= timestamp < expires_at`): replays the original receipt (`replayed=True`), or raises `IdempotencyConflictError` if the valid inputs differ.
- **`create_hold` retry precedence:** If `hold_ttl < idempotency_ttl`, a matching retry arriving at `expires_at <= timestamp < record.expires_at` replays the stored receipt instead of failing with `ValidationError`. Non-replay calls still require `expires_at > timestamp` before checking `IdempotencyConflictError`.
- Expired key (`timestamp >= expires_at`): executed fresh against current state and replaced only on commit. Failed operations never create or overwrite records. Expired records remain readable via `get_idempotency_record` until overwritten.
- **Public `IdempotencyRecord.metadata` schema** (immutable `MappingProxyType`):
  - `execute_transfers`: `{"accounts": tuple[str, ...], "leg_count": int}`
  - `create_hold`: `{"hold_id": str, "from_account": str, "to_account": str}`
  - `capture_hold`: `{"hold_id": str, "accounts": tuple[str, ...], "amount": Decimal}`
  - `release_hold`: `{"hold_id": str, "from_account": str, "amount": Decimal}`

## Atomicity and Concurrency

- Every public method acquires `self._lock` (`RLock`), strictly serializing concurrent duplicates, competing balance/daily-limit operations, and `capture_hold` vs. `expire_holds`/`release_hold`.
- `execute_transfers` simulates available balances, balance upper bounds, and daily limits on scratch copies before a single atomic commit. Any failure leaves zero side effects.

## Validation & Mutation Testing

- **Test suite:** 90 tests total (43 preserved core tests in `tests/test_wallet.py` + 47 V2 tests in `tests/test_wallet_v2.py`, including 6,000 deterministic randomized steps across 4 seeds), passing 3/3 consecutive runs with `-W error`. All 90 tests fail on `starter/wallet.py`.
- **Mutation testing:** Eight independent mutants re-synchronized directly from `solution/wallet.py` (LF line endings), all run against the 90 tests with `-W error` via `python -B scripts/run_mutants.py`. All 8/8 are killed for their intended defects:

| Mutant | Defect | Caught by |
| ------ | ------ | --------- |
| m1 | `expire_holds` uses `<` instead of `<=` | `test_expiration_exact_boundaries_and_repeated_expiration`, `test_multiple_holds_expiring_same_account_bumps_version_once`, `test_query_validation_and_unlimited_create_hold_without_base_rate` |
| m2 | `ROUND_HALF_UP` instead of `ROUND_HALF_EVEN` in `_convert_amount` | `test_cross_currency_transfer_and_bankers_rounding_midpoints`, `test_conversion_rounding_to_zero_rejected_atomically`, `test_daily_limit_zero_rounding_bypass_blocked_for_transfers_and_holds` |
| m3 | `capture_hold` recomputes settlement with live rate instead of snapshot | `test_scenario_1_hold_captures_at_snapshotted_rate_after_rate_change`, `test_partial_capture_partial_release_and_cross_day_expiration` |
| m4 | `expire_holds` refunds daily limit to `as_of`'s day instead of `hold.daily_limit_day` | `test_scenario_4_expired_hold_processed_after_daily_boundary_does_not_corrupt_new_day`, `test_partial_capture_partial_release_and_cross_day_expiration`, `test_deterministic_random_sequences_preserve_all_invariants` |
| m5 | Idempotency TTL boundary uses `<=` instead of `<` | `test_idempotency_record_contents_and_exact_expiration_boundary`, `test_scenario_5_idempotent_capture_repeated_before_and_after_ttl`, `test_scenario_6_idempotency_key_expires_while_hold_still_active`, `test_create_hold_idempotent_retry_after_hold_expiration_and_canonical_equivalence`, `test_release_hold_replay_conflict_and_metadata_across_operations` |
| m6 | Transfer simulation starts from total balance, ignoring active holds | `test_transfer_cannot_spend_held_funds`, `test_large_precision_holds_and_multi_leg_atomic_rollback`, `test_deterministic_random_sequences_preserve_all_invariants` |
| m7 | `capture_hold` double-counts daily limit consumption | `test_capture_hold_does_not_double_count_daily_limit`, `test_scenario_1_hold_captures_at_snapshotted_rate_after_rate_change`, `test_partial_capture_partial_release_and_cross_day_expiration`, `test_multiple_partial_captures_exact_remainder_reconciliation_and_close_with_hold`, `test_deterministic_random_sequences_preserve_all_invariants` |
| m8 | Skips Phase 7a scratch balance simulation, mutating live balances before later legs are checked | `test_failed_later_leg_rolls_back_earlier_legs_completely`, `test_v2_phase_precedence_and_configuration_validation`, `test_large_precision_holds_and_multi_leg_atomic_rollback`, `test_scientific_notation_large_exponents_and_magnitude_bounds`, `test_deterministic_random_sequences_preserve_all_invariants` |
