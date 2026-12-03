# Multi-Currency Wallet Engine with Holds, Daily Limits & Expiring Idempotency

Build a deterministic, thread-safe, in-memory multi-currency wallet engine in `wallet.py`.

- **Runtime:** Python 3.11+, standard library only (no third-party packages).
- **Determinism:** No hidden clock access (`datetime.now()`, `time.time()`, etc.), no randomness, no printing. Every time-dependent operation receives an explicit timezone-aware `datetime`.
- **Monetary arithmetic:** Use `decimal.Decimal` exclusively for all balances, transfer amounts, exchange rates, holds, and daily limits. Never use binary floating-point (`float`) arithmetic for monetary calculations.
- **Concurrency:** All public operations must be atomic and thread-safe (serializable across threads), in addition to enforcing optimistic concurrency control via explicit account versions.

---

## Public API

Everything below must be importable from `wallet.py`.

### Exceptions

All exceptions inherit from `WalletError(Exception)` (not `RuntimeError`):

```python
WalletError(Exception)
ValidationError(WalletError)
AccountAlreadyExistsError(ValidationError)
UnsupportedCurrencyError(ValidationError)
AccountNotFoundError(WalletError)
VersionConflictError(WalletError)
IdempotencyConflictError(WalletError)
AccountStatusError(WalletError)
ExchangeRateNotFoundError(WalletError)
InsufficientFundsError(WalletError)
DailyLimitExceededError(WalletError)
HoldNotFoundError(WalletError)
HoldStateError(WalletError)
HoldExpiredError(HoldStateError)
```

### Enums and Currency Precision

```python
class Currency(str, Enum):
    USD = "USD"  # 2 decimal places (0.01)
    EUR = "EUR"  # 2 decimal places (0.01)
    GBP = "GBP"  # 2 decimal places (0.01)
    JPY = "JPY"  # 0 decimal places (1)
    KWD = "KWD"  # 3 decimal places (0.001)

CURRENCY_PRECISION: Mapping[Currency, int]  # immutable mapping: USD=2, EUR=2, GBP=2, JPY=0, KWD=3

class AccountStatus(str, Enum):
    ACTIVE = "ACTIVE"
    FROZEN = "FROZEN"
    CLOSED = "CLOSED"

class HoldStatus(str, Enum):
    ACTIVE = "ACTIVE"
    CAPTURED = "CAPTURED"
    RELEASED = "RELEASED"
    EXPIRED = "EXPIRED"

class LedgerEntryType(str, Enum):
    TRANSFER = "TRANSFER"
    HOLD_CAPTURE = "HOLD_CAPTURE"
```

### Immutable Value Types

All return values must be deeply immutable (`@dataclass(frozen=True)`, `tuple`, and `MappingProxyType`).

```python
@dataclass(frozen=True)
class AccountSnapshot:
    account_id: str
    balances: Mapping[Currency, Decimal]            # total ledger balance per currency
    held_balances: Mapping[Currency, Decimal]       # sum of ACTIVE holds per currency
    available_balances: Mapping[Currency, Decimal]  # balances[c] - held_balances[c]
    daily_limit: Decimal | None                     # in engine base_currency, or None if unlimited
    version: int
    status: AccountStatus

@dataclass(frozen=True)
class ExchangeRateSnapshot:
    source_currency: Currency
    target_currency: Currency
    rate: Decimal
    updated_at: datetime | None                     # UTC; None for implicit identity rate (C -> C)

@dataclass(frozen=True)
class TransferLeg:
    from_account: str
    to_account: str
    amount: Decimal
    currency: Currency
    target_currency: Currency

@dataclass(frozen=True)
class LedgerEntry:
    number: int                                     # 1-based contiguous global sequence
    entry_type: LedgerEntryType                     # TRANSFER or HOLD_CAPTURE
    timestamp: datetime                             # UTC
    from_account: str
    to_account: str
    source_currency: Currency
    target_currency: Currency
    source_amount: Decimal
    target_amount: Decimal
    exchange_rate: Decimal                          # Decimal("1") for same-currency
    from_balance_after: Decimal                     # sender ledger balance in source_currency after entry
    to_balance_after: Decimal                       # receiver ledger balance in target_currency after entry
    hold_id: str | None = None                      # set for HOLD_CAPTURE, None for TRANSFER

@dataclass(frozen=True)
class BatchReceipt:
    idempotency_key: str
    replayed: bool
    timestamp: datetime                             # UTC
    entries: tuple[LedgerEntry, ...]
    accounts: tuple[AccountSnapshot, ...]           # participants after commit, sorted by account_id

@dataclass(frozen=True)
class HoldSnapshot:
    hold_id: str                                    # deterministic sequential IDs: "H-1", "H-2", ...
    from_account: str
    to_account: str
    source_currency: Currency
    target_currency: Currency
    source_amount: Decimal                          # original authorized amount (source_currency)
    target_amount: Decimal                          # original snapshotted full target amount
    exchange_rate: Decimal
    daily_limit_amount: Decimal                     # original base_currency equivalent snapshotted at creation
    daily_limit_currency: Currency                  # engine base_currency
    daily_limit_day: date                           # calendar day in engine daily_limit_tz at creation
    created_at: datetime                            # UTC
    expires_at: datetime                            # UTC
    status: HoldStatus
    resolved_at: datetime | None = None             # UTC timestamp when hold reaches a terminal state
    remaining_amount: Decimal = Decimal("0")        # remaining active reserved source_amount (0 once terminal)
    captured_amount: Decimal = Decimal("0")         # cumulative captured source_amount
    released_amount: Decimal = Decimal("0")         # cumulative released source_amount
    captured_target_amount: Decimal = Decimal("0")  # cumulative target_amount credited across captures
    captured_daily_limit_amount: Decimal = Decimal("0")   # cumulative base_currency daily limit permanently consumed
    remaining_daily_limit_amount: Decimal = Decimal("0")  # remaining base_currency daily limit reserved (0 once terminal)

@dataclass(frozen=True)
class HoldReceipt:
    idempotency_key: str
    replayed: bool
    timestamp: datetime                             # UTC
    hold: HoldSnapshot
    account: AccountSnapshot                        # from_account snapshot after commit

@dataclass(frozen=True)
class CaptureReceipt:
    idempotency_key: str
    replayed: bool
    timestamp: datetime                             # UTC
    hold: HoldSnapshot
    entry: LedgerEntry
    accounts: tuple[AccountSnapshot, ...]           # (from_account, to_account) sorted by account_id

@dataclass(frozen=True)
class IdempotencyRecord:
    idempotency_key: str
    operation: str                                  # "execute_transfers" | "create_hold" | "capture_hold" | "release_hold"
    request_fingerprint: tuple
    created_at: datetime                            # UTC
    expires_at: datetime                            # UTC (created_at + idempotency_ttl)
    result: BatchReceipt | HoldReceipt | CaptureReceipt
    metadata: Mapping[str, object]                  # immutable MappingProxyType with per-operation schema below
```

### Engine Class

```python
class WalletEngine:
    def __init__(
        self,
        *,
        base_currency: Currency | str = Currency.USD,
        idempotency_ttl: timedelta = timedelta(hours=24),
        daily_limit_tz: timezone = timezone.utc,
    ) -> None: ...

    @property
    def base_currency(self) -> Currency: ...
    @property
    def idempotency_ttl(self) -> timedelta: ...
    @property
    def daily_limit_tz(self) -> timezone: ...

    # Accounts
    def create_account(
        self,
        account_id: str,
        initial_balances: Mapping[Currency | str, Decimal] | None = None,
        *,
        daily_limit: Decimal | None = None,
    ) -> AccountSnapshot: ...
    def get_account(self, account_id: str) -> AccountSnapshot: ...
    def set_account_status(
        self, account_id: str, status: AccountStatus | str, expected_version: int
    ) -> AccountSnapshot: ...
    def set_daily_limit(
        self, account_id: str, daily_limit: Decimal | None, expected_version: int
    ) -> AccountSnapshot: ...
    def get_daily_usage(self, account_id: str, timestamp: datetime) -> Decimal: ...

    # Exchange rates
    def set_exchange_rate(
        self,
        source_currency: Currency | str,
        target_currency: Currency | str,
        rate: Decimal,
        timestamp: datetime,
    ) -> ExchangeRateSnapshot: ...
    def get_exchange_rate(
        self,
        source_currency: Currency | str,
        target_currency: Currency | str,
    ) -> ExchangeRateSnapshot: ...

    # Transfers
    def execute_transfers(
        self,
        idempotency_key: str,
        transfers: list[dict] | tuple[dict, ...],
        expected_versions: dict[str, int],
        timestamp: datetime,
    ) -> BatchReceipt: ...

    # Holds
    def create_hold(
        self,
        idempotency_key: str,
        from_account: str,
        to_account: str,
        amount: Decimal,
        currency: Currency | str,
        expected_version: int,
        timestamp: datetime,
        expires_at: datetime,
        *,
        target_currency: Currency | str | None = None,
    ) -> HoldReceipt: ...
    def capture_hold(
        self,
        idempotency_key: str,
        hold_id: str,
        expected_versions: dict[str, int],
        timestamp: datetime,
        *,
        amount: Decimal | None = None,
    ) -> CaptureReceipt: ...
    def release_hold(
        self,
        idempotency_key: str,
        hold_id: str,
        expected_version: int,
        timestamp: datetime,
        *,
        amount: Decimal | None = None,
    ) -> HoldReceipt: ...
    def expire_holds(self, as_of: datetime) -> tuple[HoldSnapshot, ...]: ...
    def get_hold(self, hold_id: str) -> HoldSnapshot: ...
    def get_holds(
        self,
        account_id: str | None = None,
        status: HoldStatus | str | None = None,
    ) -> tuple[HoldSnapshot, ...]: ...

    # Ledger & Idempotency
    def get_ledger(self) -> tuple[LedgerEntry, ...]: ...
    def get_idempotency_record(self, idempotency_key: str) -> IdempotencyRecord | None: ...
```

---

## Validation Rules

- **Identifiers** (`account_id`, `idempotency_key`, `hold_id`, leg `"from"`/`"to"`): non-empty `str` with no leading or trailing whitespace (`v == v.strip()`). Internal spaces are allowed. No case folding or normalization.
- **Versions** (`expected_version`, values in `expected_versions`): strict `int >= 0`. Reject `bool`, `float`, `Decimal`, `str`, `None`.
- **Currencies**: a `Currency` member or an exact uppercase string matching a supported currency (`"USD"`, `"EUR"`, `"GBP"`, `"JPY"`, `"KWD"`). Non-string values raise `ValidationError`; unsupported strings (including lowercase `"usd"`) raise `UnsupportedCurrencyError` (a subclass of `ValidationError`).
- **Monetary amounts** (`initial_balances` values, transfer/hold/capture/release `amount`, `daily_limit`): strict finite `Decimal` (reject `int`, `float`, `bool`, `str`, `None`, `NaN`, `sNaN`, `Infinity`, `-Infinity`).
  - `initial_balances` values and `daily_limit`: `>= 0`.
  - Transfer, hold, partial capture, and partial release `amount`: `> 0`.
  - **Magnitude bound:** All accepted monetary inputs and all computed monetary results (balances, converted amounts, cumulative daily usage) must be strictly `< 10^100` (`value == 0` or `value.adjusted() < 100`). Any input or computed result with magnitude `>= 10^100` raises `ValidationError` atomically; the engine must never leak `decimal.InvalidOperation`.
  - **Exact arithmetic precision:** All monetary arithmetic (including available-balance calculations `balance - held`, additions, subtractions, and FX conversions) must preserve exact precision across all accepted magnitudes (`< 10^100`, up to 103+ significant digits)—never rely on Python's default 28-digit `Decimal` context.
  - **Precision check:** the exact mathematical value must not contain non-zero digits beyond the currency's scale (`CURRENCY_PRECISION[currency]`). Trailing zeros beyond scale (e.g., `Decimal("10.500")` for USD) and scientific-notation equivalents (e.g., `Decimal("1E+60")`) are accepted and normalized to canonical scale (`Decimal("10.50")`, etc.). Excess precision (e.g., `Decimal("10.505")` for USD, `Decimal("10.5")` for JPY, `Decimal("1.2345")` for KWD, `Decimal("1E-50")` for USD) raises `ValidationError`.
  - Stored and returned monetary values are always quantized to their currency's canonical scale (`0.00` for USD/EUR/GBP, `0` for JPY, `0.000` for KWD).
- **Exchange rates**: finite `Decimal > 0` satisfying `10^-100 <= rate < 10^100` (`-100 <= rate.adjusted() < 100`) and at most `100` significant digits (excluding trailing zeros). Reject `int`, `float`, `bool`, `str`, `None`, `<= 0`, `NaN`, `Infinity`, or out-of-range magnitudes/digits with `ValidationError`.
- **Engine configuration (`__init__`)**:
  - `base_currency`: supported `Currency` (default `Currency.USD`).
  - `idempotency_ttl`: `datetime.timedelta` strictly `> timedelta(0)` (default `timedelta(hours=24)`).
  - `daily_limit_tz`: `datetime.timezone` instance (default `timezone.utc`).
- **Timestamps** (`timestamp`, `expires_at`, `as_of`): timezone-aware `datetime` (`isinstance(dt, datetime) and dt.tzinfo is not None and dt.utcoffset() is not None`). Naive `datetime`s and `date` objects raise `ValidationError`. All stored and returned timestamps are normalized to UTC (`dt.astimezone(timezone.utc)`).

---

## Multi-Currency & Exchange Rates

1. Every account holds balances across **all** supported currencies. Any currency omitted from `initial_balances` starts at canonical zero (`0.00`, `0`, `0.000`).
2. Exchange rates are **directed** (`source_currency -> target_currency`):
   - Setting `USD -> EUR` does **not** implicitly create `EUR -> USD`.
   - `set_exchange_rate(C, C, ...)` raises `ValidationError`.
   - `get_exchange_rate(C, C)` returns `ExchangeRateSnapshot(C, C, Decimal("1"), None)`.
   - Requesting an unconfigured cross-currency pair raises `ExchangeRateNotFoundError`.
3. **Conversion calculation and rounding:**
   - Same currency (`source_currency == target_currency`): `exchange_rate = Decimal("1")`, `target_amount = source_amount`.
   - Cross currency (`source_currency != target_currency`):
     - Compute exact product `raw = source_amount * exchange_rate` in `Decimal` arithmetic.
     - Quantize `raw` to `CURRENCY_PRECISION[target_currency]` using **`ROUND_HALF_EVEN`** (Banker's Rounding).
     - **Zero-value conversion boundary:**
     - If `target_amount <= 0` after rounding (for direct transfers, hold creation, or partial capture), raise `ValidationError` and abort atomically.
     - If a sender has an active `daily_limit` (including `0.00`) and a positive outgoing foreign-currency transfer or hold converts to `<= 0` in `engine.base_currency` after `ROUND_HALF_EVEN`, raise `ValidationError` and abort atomically (preventing repeated sub-unit transactions from bypassing a daily limit). When `daily_limit is None`, a zero-rounded base-currency valuation is not rejected.
4. **Rate snapshot semantics:**
   - Direct transfers (`execute_transfers`) use the directed exchange rates active at execution time and record the exact `exchange_rate`, `source_amount`, and `target_amount` on each `LedgerEntry`. Later rate changes never affect committed ledger entries or replayed receipts.
   - Holds (`create_hold`) snapshot both:
     - the settlement `exchange_rate` and full `target_amount` (`source_currency -> target_currency`), and
     - the `daily_limit_amount` and `daily_limit_rate` in `base_currency` (`source_currency -> base_currency`).
       Later rate changes never alter what a hold settles for on full or partial `capture_hold`, nor what daily-limit amount is reclassified or refunded on partial/full `release_hold` or `expire_holds`.

---

## Accounts & Lifecycle

- **`create_account(account_id, initial_balances=None, *, daily_limit=None)`**:
  - Validate all inputs first (`ValidationError` / `UnsupportedCurrencyError`), then raise `AccountAlreadyExistsError` if `account_id` already exists.
  - Starts at `version=0`, `status=AccountStatus.ACTIVE`, zero held balances, and no ledger entries.
- **`get_account(account_id)`**: Validate `account_id`, raise `AccountNotFoundError` if missing, return immutable `AccountSnapshot`.
- **`set_account_status(account_id, status, expected_version)`** checks in strict order:
  1. Validation (`ValidationError`): valid `account_id`, `expected_version >= 0`, valid `AccountStatus` member or exact uppercase string.
  2. Existence (`AccountNotFoundError`).
  3. Version (`VersionConflictError`): runs **before** same-status no-op check.
  4. Lifecycle:
     - `CLOSED -> CLOSED`: no-op (no version bump).
     - `CLOSED -> ACTIVE` or `CLOSED -> FROZEN`: `AccountStatusError`.
     - `ACTIVE`/`FROZEN -> CLOSED`: requires **all** currency balances equal to zero **and** zero active holds; otherwise `AccountStatusError`.
     - Requesting the current status: no-op (no version bump).
     - Valid transitions (`ACTIVE <-> FROZEN`, `ACTIVE/FROZEN -> CLOSED`) update status and bump `version` by 1.
- **`set_daily_limit(account_id, daily_limit, expected_version)`** checks in strict order:
  1. Validation (`ValidationError`): valid `account_id`, `expected_version >= 0`, `daily_limit` is `None` or finite `Decimal >= 0` within `base_currency` precision and `< 10^100`.
  2. Existence (`AccountNotFoundError`).
  3. Version (`VersionConflictError`): runs before no-op check.
  4. Status (`AccountStatusError`): cannot modify a `CLOSED` account (`ACTIVE` and `FROZEN` are allowed).
  5. No-op if `daily_limit` equals the current value (no version bump); otherwise updates `daily_limit` and bumps `version` by 1.
- **`get_daily_usage(account_id, timestamp)`**:
  - Validates `account_id` and timezone-aware `timestamp` (`ValidationError`).
  - Raises `AccountNotFoundError` if `account_id` does not exist.
  - Converts `timestamp` to `engine.daily_limit_tz` to determine the calendar day and returns the account's consumed outgoing usage for that day as a `Decimal` quantized to `engine.base_currency` precision (canonical zero, e.g., `Decimal("0.00")`, if no usage exists for that day).

---

## Transfers (`execute_transfers`)

Each leg dict must contain strictly `{"from", "to", "amount", "currency"}` or `{"from", "to", "amount", "currency", "target_currency"}`. Omitting `"target_currency"` defaults it to `"currency"`. Self-transfers (`from == to`) are rejected (`ValidationError`).

Phases execute strictly in order; every phase checks the entire batch before the next begins:

1. **Validate (`ValidationError` / `UnsupportedCurrencyError`):** `idempotency_key`, timezone-aware `timestamp`, non-empty `list`/`tuple` `transfers`, valid legs, `expected_versions` `dict` covering the exact participant set with `int >= 0` values.
2. **Idempotency lookup** (evaluated at `timestamp`):
   - Canonical fingerprint = `("execute_transfers", tuple_of_normalized_TransferLegs, tuple(sorted(expected_versions.items())))`.
   - Active key (`timestamp < record.expires_at`) with matching fingerprint: return stored receipt with `replayed=True` immediately (without rechecking accounts, versions, statuses, rates, balances, or limits).
   - Active key with different fingerprint: `IdempotencyConflictError`.
   - `timestamp < record.created_at`: `ValidationError`.
   - Expired key (`timestamp >= record.expires_at`): proceed as a fresh execution.
3. **Existence (`AccountNotFoundError`):** All participating accounts must exist.
4. **Versions (`VersionConflictError`):** Every participant's current `version` must equal `expected_versions[aid]`.
5. **Status (`AccountStatusError`):** No `CLOSED` sender or receiver; no `FROZEN` sender (`FROZEN` accounts may receive).
6. **Exchange rates & conversions (`ExchangeRateNotFoundError` / `ValidationError`):**
   - Resolve `source_currency -> target_currency` for each leg; reject zero-rounded conversions.
   - Resolve `source_currency -> base_currency` for each sender's daily-limit valuation (required when sender has a `daily_limit`; if `daily_limit is None` and no rate exists, base valuation is omitted for that leg).
7. **Simulate:**
   - **7a. Available balances (`InsufficientFundsError`):** Starting from each participant's `available_balances` (`balance - held`), apply legs in order. Any sender going `< 0` aborts the entire batch (even if a later leg would refill it). Credits from earlier legs in the same batch are immediately available to later legs.
   - **7b. Daily spending limits (`DailyLimitExceededError`):** Accumulate each sender's outgoing `base_currency` spend for the calendar day of `timestamp` (in `daily_limit_tz`) across all legs in the batch. Exceeding `daily_limit` aborts the entire batch.
8. **Single atomic commit:** Update live balances, append 1-based contiguous `LedgerEntry` records (`entry_type=TRANSFER`), increment daily usage, bump each distinct participating account's `version` exactly once, build `BatchReceipt` with sorted post-commit snapshots, store `IdempotencyRecord`, and return the receipt.

---

## Holds and Reservations

### State Machine

- Initial state: `ACTIVE` (`remaining_amount == source_amount`, `captured_amount == 0`, `released_amount == 0`, `remaining_daily_limit_amount == daily_limit_amount`, `captured_daily_limit_amount == 0`)
- Valid transitions:
  - `ACTIVE -> ACTIVE` via **partial** `capture_hold(..., amount=c)` or **partial** `release_hold(..., amount=r)` where `0 < amount < remaining_amount` (requires `created_at <= timestamp < expires_at`; `resolved_at` remains `None`)
  - `ACTIVE -> CAPTURED` via full `capture_hold` (`amount is None` or `amount == remaining_amount`, requires `created_at <= timestamp < expires_at`; `remaining_amount` and `remaining_daily_limit_amount` become `0`, `resolved_at = timestamp_utc`)
  - `ACTIVE -> RELEASED` via full `release_hold` (`amount is None` or `amount == remaining_amount`, requires `created_at <= timestamp < expires_at`; `remaining_amount` and `remaining_daily_limit_amount` become `0`, `resolved_at = timestamp_utc`)
  - `ACTIVE -> EXPIRED` via `expire_holds(as_of)` for all `ACTIVE` holds with `expires_at <= as_of` (expires remaining uncaptured/unreleased portion only; `remaining_amount` and `remaining_daily_limit_amount` become `0`, `resolved_at = as_of_utc`)
- Terminal states: `CAPTURED`, `RELEASED`, `EXPIRED` (no further transitions allowed).

### Operations

- **`create_hold(idempotency_key, from_account, to_account, amount, currency, expected_version, timestamp, expires_at, *, target_currency=None)`**:
  - Validates static inputs (`idempotency_key`, `from_account`, `to_account`, `from_account != to_account`, currencies, finite positive `amount` within `currency` precision and `< 10^100`, `expected_version >= 0`, timezone-aware `timestamp` and `expires_at`).
  - Fingerprint = `("create_hold", from_account, to_account, normalized_amount, source_currency, target_currency, expected_version, expires_at_utc)`.
  - **Idempotency & expiration validation order:**
    - If `idempotency_key` already has a record and `timestamp < record.created_at`: raise `ValidationError`.
    - If `idempotency_key` has an active record (`record.created_at <= timestamp < record.expires_at`) with a **matching** fingerprint: replay the stored `HoldReceipt` (`replayed=True`) immediately—even if `timestamp >= expires_at` (supporting safe client retries when `hold_ttl < idempotency_ttl`).
    - Otherwise, require `expires_at > timestamp` (`ValidationError`).
    - If `idempotency_key` has an active record with a **different** fingerprint: raise `IdempotencyConflictError`.
  - Checks existence (`AccountNotFoundError`), `from_account` version (`VersionConflictError`), statuses (`from_account` must be `ACTIVE`, `to_account` must not be `CLOSED`), settlement FX rate (`source_currency -> target_currency`, rejecting missing rate with `ExchangeRateNotFoundError` and zero-rounded target with `ValidationError`), daily-limit FX valuation (`source_currency -> base_currency`: required when `from_account.daily_limit is not None`, rejecting missing rate with `ExchangeRateNotFoundError` and zero-rounded base valuation with `ValidationError`; when `from_account.daily_limit is None` and no `source_currency -> base_currency` rate exists, no error is raised and `daily_limit_amount` defaults to canonical zero in `base_currency`), available balance (`InsufficientFundsError`), and daily limit (`DailyLimitExceededError`).
  - Atomically allocates next hold ID (`"H-1"`, `"H-2"`, ...), increases `from_account.held[source_currency]` by `amount`, reserves `daily_limit_amount` on `daily_limit_day`, bumps `from_account.version` by 1, stores `IdempotencyRecord`, and returns `HoldReceipt`.
- **`capture_hold(idempotency_key, hold_id, expected_versions, timestamp, *, amount=None)`**:
  - Validates inputs (`idempotency_key`, `hold_id`, `expected_versions` is a non-empty `dict` of valid IDs and `int >= 0`, timezone-aware `timestamp`, and if `amount is not None`: finite `Decimal > 0` with `< 10^100`).
  - Canonical fingerprint = `("capture_hold", hold_id, tuple(sorted(expected_versions.items())), None if amount is None else amount.normalize())`.
  - Checks idempotency at `timestamp`.
  - Resolves `hold_id` (`HoldNotFoundError`), verifies `timestamp >= hold.created_at` and `set(expected_versions) == {from_account, to_account}` (`ValidationError`), and if `amount is not None`, validates `amount` against `hold.source_currency` precision (`ValidationError`).
  - Checks hold state & expiration: `EXPIRED` or `timestamp >= hold.expires_at` raises `HoldExpiredError`; `CAPTURED` or `RELEASED` raises `HoldStateError`.
  - Determines capture source amount `cap_src = hold.remaining_amount if amount is None else validated_amount`; if `cap_src > hold.remaining_amount`, raises `ValidationError`.
  - Computes settlement `cap_tgt` using the hold's snapshotted `exchange_rate`: `cap_src` for same-currency, `hold.target_amount` for a single full unsplit capture (`cap_src == hold.source_amount`), otherwise `ROUND_HALF_EVEN(cap_src * hold.exchange_rate)` in `hold.target_currency` (rejecting `cap_tgt <= 0` with `ValidationError`).
  - Checks versions of both `from_account` and `to_account` (`VersionConflictError`) and statuses (`from_account` must be `ACTIVE`, `to_account` must not be `CLOSED` -> `AccountStatusError`), and verifies receiver balance stays `< 10^100` (`ValidationError`).
  - **Daily-limit accounting (no double-counting):** Reclassifies `cap_dl` from `hold.remaining_daily_limit_amount` to `hold.captured_daily_limit_amount` without adding to `from_account`'s daily usage:
    - If `hold.remaining_daily_limit_amount == 0`: `cap_dl = 0`.
    - If finalizing (`cap_src == hold.remaining_amount`): `cap_dl = hold.remaining_daily_limit_amount` (exact remainder).
    - Otherwise (partial capture): `cap_dl = min(ROUND_HALF_EVEN(cap_src * daily_limit_rate), hold.remaining_daily_limit_amount)`.
  - Atomically updates hold totals (`captured_amount`, `remaining_amount`, `captured_target_amount`, `captured_daily_limit_amount`, `remaining_daily_limit_amount`), transitions hold to `CAPTURED` (`resolved_at = timestamp_utc`) if `remaining_amount == 0` (otherwise stays `ACTIVE`), reduces `from_account.held` and `from_account.balances` by `cap_src`, credits `to_account.balances` by `cap_tgt`, appends `LedgerEntry(entry_type=HOLD_CAPTURE, hold_id=hold_id, source_amount=cap_src, target_amount=cap_tgt, exchange_rate=hold.exchange_rate)`, bumps both accounts' versions by 1, stores `IdempotencyRecord`, and returns `CaptureReceipt`.
- **`release_hold(idempotency_key, hold_id, expected_version, timestamp, *, amount=None)`**:
  - Validates inputs (`idempotency_key`, `hold_id`, `expected_version >= 0`, timezone-aware `timestamp`, and if `amount is not None`: finite `Decimal > 0` with `< 10^100`).
  - Canonical fingerprint = `("release_hold", hold_id, expected_version, None if amount is None else amount.normalize())`.
  - Checks idempotency at `timestamp`.
  - Resolves hold (`HoldNotFoundError`), verifies `timestamp >= hold.created_at` and `amount` precision against `hold.source_currency` (`ValidationError`), checks hold state (`EXPIRED` or `timestamp >= hold.expires_at` -> `HoldExpiredError`; non-`ACTIVE` -> `HoldStateError`).
  - Determines release source amount `rel_src = hold.remaining_amount if amount is None else validated_amount`; if `rel_src > hold.remaining_amount`, raises `ValidationError`.
  - Verifies `from_account` version (`VersionConflictError`) and ensures `from_account` is not `CLOSED` (`FROZEN` accounts **may** have holds released).
  - Computes daily-limit refund `refund_dl` to `hold.daily_limit_day`: `0` if `remaining_daily_limit_amount == 0`, exact `remaining_daily_limit_amount` when finalizing (`rel_src == hold.remaining_amount`), or `min(ROUND_HALF_EVEN(rel_src * daily_limit_rate), remaining_daily_limit_amount)` for a partial release.
  - Atomically updates `released_amount`, `remaining_amount`, `remaining_daily_limit_amount`, transitions hold to `RELEASED` (`resolved_at = timestamp_utc`) if `remaining_amount == 0` (otherwise stays `ACTIVE`), reduces `from_account.held` by `rel_src`, refunds `refund_dl` to `hold.daily_limit_day`, bumps `from_account.version` by 1, stores `IdempotencyRecord`, and returns `HoldReceipt`.
- **`expire_holds(as_of)`**:
  - Validates timezone-aware `as_of` (`ValidationError`).
  - Transitions all `ACTIVE` holds with `hold.expires_at <= as_of_utc` to `EXPIRED` (`resolved_at = as_of_utc`), in ascending hold creation order.
  - For each expired hold: reduces `from_account.held` by `hold.remaining_amount` (never touching already-captured amounts), refunds `hold.remaining_daily_limit_amount` to `hold.daily_limit_day` (never affecting any other day and preserving `captured_daily_limit_amount` for prior partial captures), and zeroes `remaining_amount` and `remaining_daily_limit_amount`.
  - Bumps each distinct affected account's `version` **exactly once**, even if multiple holds expired on the same account.
  - Returns `tuple[HoldSnapshot, ...]` of holds expired in this call. Repeated calls at the same or later timestamp without newly due holds return `()` with zero version bumps.
- **`get_hold(hold_id)`**:
  - Validates `hold_id` (`ValidationError`), raises `HoldNotFoundError` if unknown, and returns an immutable `HoldSnapshot` reflecting the hold's current state and partial capture/release totals.
- **`get_holds(account_id=None, status=None)`**:
  - If `account_id is not None`: validates `account_id` (`ValidationError`) and raises `AccountNotFoundError` if the account does not exist; filters holds strictly by `hold.from_account == account_id` (not `to_account`).
  - If `status is not None`: validates `status` as a `HoldStatus` member or exact uppercase string (`"ACTIVE"`, `"CAPTURED"`, `"RELEASED"`, `"EXPIRED"`); invalid types or strings raise `ValidationError`.
  - Returns an immutable `tuple[HoldSnapshot, ...]` of matching holds sorted in ascending creation order (`"H-1"`, `"H-2"`, ...), or `()` if no holds match.

---

## Daily Limit Policy & Edge Cases

- **Currency & zero-rounding policy:** Daily limits are denominated in `engine.base_currency` (default `USD`). Outgoing foreign-currency amounts are converted to `base_currency` using `ROUND_HALF_EVEN`. When an account has an active `daily_limit` (`is not None`, including `0.00`), any positive outgoing transfer leg or hold whose `base_currency` valuation rounds to `0` is rejected with `ValidationError` so small foreign transactions cannot bypass the limit. When `daily_limit is None`, zero-rounded valuations are permitted.
- **Timezone & Midnight Boundary:** Calendar day is `timestamp.astimezone(engine.daily_limit_tz).date()`. Midnight `00:00:00` in `daily_limit_tz` begins a new day; `23:59:59.999999` belongs to the previous day. Timestamps with different offsets representing the same instant map to the same `daily_limit_tz` day.
- **What consumes the limit:** Outgoing `execute_transfers` legs and `create_hold` calls. Multiple transactions at the exact same timestamp accumulate.
- **What does not consume the limit:** Incoming credits, `capture_hold` (full or partial; capacity was already reserved at `create_hold`), failed operations.
- **Released and expired holds (including partial holds):** Refund their proportional or remaining uncaptured `remaining_daily_limit_amount` back to `hold.daily_limit_day` (with exact-remainder reconciliation when the hold finishes). Any `captured_daily_limit_amount` from earlier partial captures remains permanently counted on `hold.daily_limit_day`. Expiring or releasing a Day 1 hold on Day 2 never alters Day 2's usage.
- **Reversed / compensating transfers:** Committed transfers are immutable. Sending funds back from B to A is a separate outgoing transfer from B (consuming B's limit) and an incoming credit to A (does **not** restore A's daily spending limit).
- **Mid-day limit changes (`set_daily_limit`):**
  - Lowering a limit below already-consumed usage does not reverse committed transfers or active holds; further spending on that day is blocked until usage falls below the new limit (via hold release/expiration) or the next day starts.
  - Raising or removing (`None`) a limit takes effect immediately.
  - Outgoing spend in `base_currency` (or any currency with a configured `-> base_currency` rate) is always tracked per day even when `daily_limit` is `None`, so setting a limit mid-day immediately accounts for prior same-day spend.

---

## Idempotency with Expiration & Inspection

- All four mutating financial operations (`execute_transfers`, `create_hold`, `capture_hold`, `release_hold`) share a single idempotency key namespace. Reusing an active key across different operation types raises `IdempotencyConflictError`.
- Each committed operation stores an `IdempotencyRecord` with `created_at = timestamp_utc`, `expires_at = created_at + engine.idempotency_ttl`, and an immutable `metadata` (`MappingProxyType`) matching this exact per-operation schema:
  - `execute_transfers`: `{"accounts": tuple[str, ...], "leg_count": int}` where `"accounts"` is the sorted tuple of distinct participating account IDs.
  - `create_hold`: `{"hold_id": str, "from_account": str, "to_account": str}`.
  - `capture_hold`: `{"hold_id": str, "accounts": tuple[str, ...], "amount": Decimal}` where `"accounts"` is `tuple(sorted((from_account, to_account)))` and `"amount"` is the captured `source_currency` amount.
  - `release_hold`: `{"hold_id": str, "from_account": str, "amount": Decimal}` where `"amount"` is the released `source_currency` amount.
- **Boundary rule:**
  - `timestamp < record.created_at` -> `ValidationError`.
  - `record.created_at <= timestamp < record.expires_at` -> **active** (exact match replays stored historical receipt with `replayed=True`; different valid payload raises `IdempotencyConflictError`).
  - `timestamp >= record.expires_at` -> **expired** (no replay and no conflict; the request executes fresh against current state, replacing the stored record only if it commits).
- **Failed operations:** Never create, reserve, or overwrite an idempotency record.
- **Canonical fingerprinting:** Independent of `list` vs `tuple`, `dict` key ordering, `str` vs `Currency` enum, trailing zeros in `Decimal`, omitted vs explicit same `target_currency`, and equivalent timezone offsets for the same instant.
- **`get_idempotency_record(idempotency_key)`**:
  - Validates `idempotency_key` (non-empty `str` with no leading/trailing whitespace, no trimming or normalization; invalid keys raise `ValidationError`).
  - Returns the stored immutable `IdempotencyRecord`, or `None` if no operation has committed with that key.
  - Expired records remain retained and visible via `get_idempotency_record` until overwritten by a subsequent committed operation using the same key.
- **`get_ledger()`**:
  - Returns all committed `LedgerEntry` records (`TRANSFER` and `HOLD_CAPTURE`) in ascending 1-based `number` order as an immutable `tuple[LedgerEntry, ...]`.

---

## Atomicity, Concurrency & Invariants

- **Atomicity:** Every failed operation leaves zero mutations (no balances, held balances, versions, statuses, daily limits, daily usage, holds, hold numbers, ledger entries, ledger numbers, or idempotency records modified).
- **Caller isolation:** Inputs are never mutated; mutating caller objects after a call never affects stored state or fingerprints.
- **Thread safety:** Concurrent calls from multiple threads are strictly serialized. Duplicate concurrent idempotency requests execute the financial operation strictly once (one `replayed=False`, all others `replayed=True`).
- **Accounting invariants after every call:**
  1. `balances[a][c] >= 0`, `held_balances[a][c] >= 0`, `available_balances[a][c] == balances[a][c] - held_balances[a][c] >= 0`.
  2. `held_balances[a][c]` equals the sum of `remaining_amount` across all `ACTIVE` holds on `(a, c)`.
  3. For every hold, `captured_amount + released_amount + remaining_amount <= source_amount` (equal while `ACTIVE`, `CAPTURED`, or `RELEASED`; difference equals expired portion if `EXPIRED`), and the hold's net contribution to `daily_usage[from_account][daily_limit_day]` equals `captured_daily_limit_amount + remaining_daily_limit_amount`.
  4. Replaying `get_ledger()` in ascending `number` order from initial balances reproduces every account's current balances and every entry's `from_balance_after` / `to_balance_after`.
  5. For every currency `c`, total current balance equals total initial balance plus cross-currency inflows into `c` minus cross-currency outflows from `c`.

---

## Error Table

| Exception                   | Raised For                                                                                                                                                                                                                                       |
| --------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `ValidationError`           | Invalid type/shape/precision, non-finite/negative amount, out-of-range magnitude (`>= 10^100`) or rate, `bool` as int, naive timestamp, self-transfer/self-hold, `expires_at <= timestamp`, partial capture/release exceeding `remaining_amount`, conversion or active daily-limit valuation rounding to zero, replay timestamp before `created_at`, invalid status or engine config |
| `AccountAlreadyExistsError` | `create_account` with an existing `account_id`                                                                                                                                                                                                   |
| `UnsupportedCurrencyError`  | Unsupported currency code string (subclass of `ValidationError`)                                                                                                                                                                                 |
| `IdempotencyConflictError`  | Active idempotency key reused with a different valid payload or operation                                                                                                                                                                        |
| `AccountNotFoundError`      | Unknown `account_id`                                                                                                                                                                                                                             |
| `VersionConflictError`      | Expected account version does not match current version                                                                                                                                                                                          |
| `AccountStatusError`        | Reopening `CLOSED`, closing with non-zero balance or active hold, `CLOSED` participant, `FROZEN` sender/hold creator/capture sender, modifying limit on `CLOSED` account                                                                         |
| `ExchangeRateNotFoundError` | Missing directed exchange rate for transfer, hold, or daily-limit base conversion                                                                                                                                                                |
| `InsufficientFundsError`    | Available balance (`balance - held`) would drop below zero                                                                                                                                                                                       |
| `DailyLimitExceededError`   | Outgoing transfer(s) or hold would exceed `daily_limit` for that calendar day                                                                                                                                                                    |
| `HoldNotFoundError`         | Unknown `hold_id`                                                                                                                                                                                                                                |
| `HoldStateError`            | Capturing or releasing a `CAPTURED` or `RELEASED` hold                                                                                                                                                                                           |
| `HoldExpiredError`          | Capturing or releasing an `EXPIRED` hold or an `ACTIVE` hold at `timestamp >= expires_at` (subclass of `HoldStateError`)                                                                                                                         |

---

## Worked Examples

### Example 1: Cross-Currency Hold with Rate Snapshot and Mid-Hold Rate Change

```python
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from wallet import Currency, HoldStatus, LedgerEntryType, WalletEngine

t0 = datetime(2026, 6, 1, 10, 0, 0, tzinfo=timezone.utc)
eng = WalletEngine(base_currency="USD")
eng.create_account("alice", {"USD": Decimal("100.00")}, daily_limit=Decimal("80.00"))
eng.create_account("merchant")
eng.set_exchange_rate("USD", "EUR", Decimal("0.925"), t0)

# Create hold: 50.00 USD -> EUR at 0.925 = 46.25 EUR (exact)
h_rec = eng.create_hold(
    "hold-1", "alice", "merchant", Decimal("50.00"), "USD", 0,
    t0, t0 + timedelta(minutes=30), target_currency="EUR",
)
# h_rec.hold.hold_id == "H-1"
# h_rec.hold.target_amount == Decimal("46.25")
# h_rec.account.available_balances[Currency.USD] == Decimal("50.00")
# eng.get_daily_usage("alice", t0) == Decimal("50.00")

# Rate changes before capture
eng.set_exchange_rate("USD", "EUR", Decimal("1.20"), t0 + timedelta(minutes=10))

# Capture settles at snapshotted 0.925 (46.25 EUR), without double-counting daily limit
c_rec = eng.capture_hold("cap-1", "H-1", {"alice": 1, "merchant": 0}, t0 + timedelta(minutes=15))
# c_rec.hold.status == HoldStatus.CAPTURED
# c_rec.entry.entry_type == LedgerEntryType.HOLD_CAPTURE
# c_rec.entry.exchange_rate == Decimal("0.925")
# c_rec.entry.target_amount == Decimal("46.25")
# eng.get_account("alice").balances[Currency.USD] == Decimal("50.00")
# eng.get_account("merchant").balances[Currency.EUR] == Decimal("46.25")
# eng.get_daily_usage("alice", t0) == Decimal("50.00")
```

### Example 2: Cross-Day Hold Expiration and Daily Limit Isolation

```python
from datetime import datetime, timezone
from decimal import Decimal
from wallet import Currency, WalletEngine

eng = WalletEngine()
eng.create_account("alice", {"USD": Decimal("300.00")}, daily_limit=Decimal("100.00"))
eng.create_account("bob")

day1 = datetime(2026, 6, 1, 23, 50, 0, tzinfo=timezone.utc)
exp  = datetime(2026, 6, 1, 23, 55, 0, tzinfo=timezone.utc)
day2 = datetime(2026, 6, 2, 0, 5, 0, tzinfo=timezone.utc)

# Day 1: reserve 80.00 USD
eng.create_hold("h-d1", "alice", "bob", Decimal("80.00"), "USD", 0, day1, exp)
# Day 2: spend 40.00 USD before expire_holds runs
eng.execute_transfers(
    "tx-d2",
    [{"from": "alice", "to": "bob", "amount": Decimal("40.00"), "currency": "USD"}],
    {"alice": 1, "bob": 0},
    day2,
)
# Expire Day 1's hold on Day 2: refunds Day 1 (80 -> 0.00), leaves Day 2 at 40.00
expired = eng.expire_holds(day2)
# len(expired) == 1 and expired[0].hold_id == "H-1"
# eng.get_daily_usage("alice", day1) == Decimal("0.00")
# eng.get_daily_usage("alice", day2) == Decimal("40.00")
# eng.get_account("alice").available_balances[Currency.USD] == Decimal("260.00")
```

### Example 3: Idempotency Expiration Boundary and Banker's Rounding

```python
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from wallet import Currency, VersionConflictError, WalletEngine

t0 = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
ttl = timedelta(seconds=60)
eng = WalletEngine(idempotency_ttl=ttl)
eng.create_account("alice", {"USD": Decimal("10.00")})
eng.create_account("bob")
eng.set_exchange_rate("USD", "EUR", Decimal("2.5"), t0)

# 0.01 USD * 2.5 = 0.025 EUR -> ROUND_HALF_EVEN rounds to 0.02 EUR
legs = [{"from": "alice", "to": "bob", "amount": Decimal("0.01"), "currency": "USD", "target_currency": "EUR"}]
r1 = eng.execute_transfers("k1", legs, {"alice": 0, "bob": 0}, t0)
# r1.replayed is False, r1.entries[0].target_amount == Decimal("0.02")

# 1 microsecond before TTL expiry: replays cached receipt
r2 = eng.execute_transfers("k1", legs, {"alice": 0, "bob": 0}, t0 + ttl - timedelta(microseconds=1))
# r2.replayed is True, r2.timestamp == t0

# At exact TTL expiry (t0 + 60s): key is expired -> executes fresh against live versions
# Re-sending old versions {"alice": 0, "bob": 0} raises VersionConflictError.
# Sending current versions {"alice": 1, "bob": 1} executes a new transfer and refreshes key "k1".
r3 = eng.execute_transfers("k1", legs, {"alice": 1, "bob": 1}, t0 + ttl)
# r3.replayed is False, eng.get_account("bob").balances[Currency.EUR] == Decimal("0.04")
```

### Example 4: Partial Cross-Currency Capture, Partial Release, and Cross-Day Expiration

```python
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from wallet import Currency, HoldStatus, WalletEngine

eng = WalletEngine(base_currency="USD")
eng.create_account("alice", {"EUR": Decimal("100.00")}, daily_limit=Decimal("200.00"))
eng.create_account("merchant")
day1 = datetime(2026, 6, 1, 23, 50, 0, tzinfo=timezone.utc)
exp = datetime(2026, 6, 1, 23, 55, 0, tzinfo=timezone.utc)
day2 = datetime(2026, 6, 2, 0, 5, 0, tzinfo=timezone.utc)
eng.set_exchange_rate("EUR", "USD", Decimal("1.105"), day1)

# Reserve 100.00 EUR -> USD at 1.105 (110.50 USD target & daily limit on Day 1)
h = eng.create_hold("h1", "alice", "merchant", Decimal("100.00"), "EUR", 0, day1, exp, target_currency="USD")
# h.hold.remaining_amount == Decimal("100.00")
# h.hold.remaining_daily_limit_amount == Decimal("110.50")

# Rate moves to 1.50; partial capture of 40.00 EUR still settles at snapshotted 1.105 (44.20 USD)
eng.set_exchange_rate("EUR", "USD", Decimal("1.50"), day1 + timedelta(seconds=30))
c1 = eng.capture_hold("c1", "H-1", {"alice": 1, "merchant": 0}, day1 + timedelta(minutes=1), amount=Decimal("40.00"))
# c1.hold.status == HoldStatus.ACTIVE
# c1.hold.remaining_amount == Decimal("60.00")
# c1.hold.captured_amount == Decimal("40.00")
# c1.hold.captured_daily_limit_amount == Decimal("44.20")
# c1.hold.remaining_daily_limit_amount == Decimal("66.30")
# c1.entry.target_amount == Decimal("44.20")

# Partial release of 20.00 EUR refunds 22.10 USD to Day 1 (usage: 110.50 -> 88.40 USD)
r1 = eng.release_hold("r1", "H-1", 2, day1 + timedelta(minutes=2), amount=Decimal("20.00"))
# r1.hold.status == HoldStatus.ACTIVE
# r1.hold.remaining_amount == Decimal("40.00")
# eng.get_daily_usage("alice", day1) == Decimal("88.40")

# Expire remaining 40.00 EUR on Day 2: refunds remaining 44.20 USD to Day 1, keeps 44.20 USD captured
expired = eng.expire_holds(day2)
# len(expired) == 1 and expired[0].status == HoldStatus.EXPIRED
# expired[0].remaining_amount == Decimal("0.00")
# eng.get_daily_usage("alice", day1) == Decimal("44.20")
# eng.get_daily_usage("alice", day2) == Decimal("0.00")
# eng.get_account("alice").balances[Currency.EUR] == Decimal("60.00")
# eng.get_account("alice").held_balances[Currency.EUR] == Decimal("0.00")
```
