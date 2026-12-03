# Multi-Currency Wallet Engine with Holds, Daily Limits & Expiring Idempotency

Build a deterministic, thread-safe, in-memory multi-currency wallet engine in `wallet.py`.

- **Runtime:** Python 3.11+, standard library only (no third-party packages).
- **Determinism:** No hidden clock access (`datetime.now()`, `time.time()`, etc.), no randomness, no printing. Every time-dependent operation receives an explicit timezone-aware `datetime`.
- **Monetary arithmetic:** Use `decimal.Decimal` exclusively for all balances, transfer amounts, exchange rates, holds, and daily limits. Never use binary floating-point (`float`) arithmetic for monetary calculations.
- **Concurrency:** All public operations must be atomic, thread-safe and linearizable, must never deadlock, and must allow operations on disjoint accounts to proceed in parallel (no single engine-wide lock held for a whole operation). Optimistic concurrency control is enforced via explicit account versions.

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
    daily_limit_day: date                           # local accounting day (daily_limit_tz) of created_at
    created_at: datetime                            # UTC
    expires_at: datetime                            # UTC
    status: HoldStatus
    resolved_at: datetime | None = None             # UTC timestamp when hold reaches a terminal state
    remaining_amount: Decimal = Decimal("0")        # remaining active reserved source_amount (0 once terminal)
    captured_amount: Decimal = Decimal("0")         # cumulative captured source_amount
    released_amount: Decimal = Decimal("0")         # cumulative released source_amount
    captured_target_amount: Decimal = Decimal("0")  # T(captured_amount): cumulative settlement credited
    captured_daily_limit_amount: Decimal = Decimal("0")   # V(captured_amount): daily limit consumed by captures
    remaining_daily_limit_amount: Decimal = Decimal("0")  # V(captured+remaining) - V(captured) (0 once terminal)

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
    request_fingerprint: tuple                      # opaque; see request equivalence rules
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
        daily_limit_tz: tzinfo = timezone.utc,      # datetime.timezone or zoneinfo.ZoneInfo
    ) -> None: ...

    @property
    def base_currency(self) -> Currency: ...
    @property
    def idempotency_ttl(self) -> timedelta: ...
    @property
    def daily_limit_tz(self) -> tzinfo: ...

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
  - Transfer, hold, partial capture, and partial release `amount`: `> 0` (so `0`, `-0`, `0E-5` and negatives are rejected).
  - **Magnitude bound:** All accepted monetary inputs and all computed monetary results (balances, converted amounts, cumulative daily usage) must be strictly `< 10^100` (`value == 0` or `value.adjusted() < 100`). Any input or computed result with magnitude `>= 10^100` raises `ValidationError` atomically; the engine must never leak `decimal.InvalidOperation`.
  - **Exact arithmetic:** All monetary arithmetic (including `balance - held`, additions, subtractions and FX conversions) is exact across all accepted magnitudes (up to 103+ significant digits). Never rely on Python's default 28-digit `Decimal` context, and never let context precision round an *input* (an input with 300 digits must be judged on its exact value).
  - **Precision check:** the exact mathematical value must not contain non-zero digits beyond the currency's scale (`CURRENCY_PRECISION[currency]`). Trailing zeros beyond scale (e.g., `Decimal("10.500")` for USD, `Decimal("10." + "0" * 300)`) and scientific-notation equivalents (e.g., `Decimal("1E+60")`) are accepted and normalized to canonical scale (`Decimal("10.50")`, etc.). Excess precision (e.g., `Decimal("10.505")` for USD, `Decimal("10.5")` for JPY, `Decimal("1.2345")` for KWD, `Decimal("1E-50")` for USD, `Decimal("10." + "0" * 260 + "1")`) raises `ValidationError`.
  - Stored and returned monetary values are always quantized to their currency's canonical scale (`0.00` for USD/EUR/GBP, `0` for JPY, `0.000` for KWD).
- **Exchange rates**: finite `Decimal > 0` satisfying `10^-100 <= rate < 10^100` (`-100 <= rate.adjusted() < 100`) and at most `100` significant digits (excluding trailing zeros). Reject `int`, `float`, `bool`, `str`, `None`, `<= 0`, `NaN`, `Infinity`, or out-of-range magnitudes/digits with `ValidationError`.
- **Engine configuration (`__init__`)**:
  - `base_currency`: supported `Currency` (default `Currency.USD`).
  - `idempotency_ttl`: `datetime.timedelta` strictly `> timedelta(0)` (default `timedelta(hours=24)`).
  - `daily_limit_tz`: a `datetime.timezone` (fixed offset) **or** a `zoneinfo.ZoneInfo` (IANA zone with DST) instance (default `timezone.utc`). Anything else (strings such as `"UTC"`, `None`, other `tzinfo` subclasses) raises `ValidationError`. The engine never consults the machine's local timezone.
- **Timestamps** (`timestamp`, `expires_at`, `as_of`): timezone-aware `datetime` (`isinstance(dt, datetime) and dt.tzinfo is not None and dt.utcoffset() is not None`). Naive `datetime`s and `date` objects raise `ValidationError`. All stored and returned timestamps are normalized to UTC (`dt.astimezone(timezone.utc)`).

---

## Multi-Currency & Exchange Rates

1. Every account holds balances across **all** supported currencies. Any currency omitted from `initial_balances` starts at canonical zero (`0.00`, `0`, `0.000`).
2. Exchange rates are **directed** (`source_currency -> target_currency`):
   - Setting `USD -> EUR` does **not** implicitly create `EUR -> USD`.
   - `set_exchange_rate(C, C, ...)` raises `ValidationError`.
   - `get_exchange_rate(C, C)` returns `ExchangeRateSnapshot(C, C, Decimal("1"), None)`.
   - Requesting an unconfigured cross-currency pair raises `ExchangeRateNotFoundError`.
3. **Conversion `conv(x, rate, target)`:** same currency: `x` (rate `Decimal("1")`). Cross currency: the exact product `x * rate` quantized to `CURRENCY_PRECISION[target]` with **`ROUND_HALF_EVEN`**.
4. **Zero-value boundary:**
   - A direct transfer leg, a hold creation, or a capture whose settlement amount is `<= 0` after rounding raises `ValidationError`.
   - If a sender has an active `daily_limit` (`is not None`, including `0.00`) and a positive outgoing foreign-currency transfer leg or hold values at `<= 0` in `base_currency`, raise `ValidationError` (so sub-unit transactions cannot bypass a limit). When `daily_limit is None`, a zero-rounded base valuation is accepted.
5. **Rate snapshots:** direct transfers use the rates current at execution and record them on each `LedgerEntry`. A hold snapshots, at creation, its settlement rate (`source -> target`) and its daily-limit rate (`source -> base_currency`; `1` when `source == base_currency`). Later rate changes never alter what a hold settles for or how its daily-limit capacity is valued.

---

## Accounts & Lifecycle

- **`create_account(account_id, initial_balances=None, *, daily_limit=None)`**: validate all inputs first (`ValidationError` / `UnsupportedCurrencyError`), then raise `AccountAlreadyExistsError` if `account_id` exists. New accounts start at `version=0`, `ACTIVE`, zero held balances, no ledger entries.
- **`get_account(account_id)`**: validate, `AccountNotFoundError` if missing, return an `AccountSnapshot`.
- **`set_account_status(account_id, status, expected_version)`**, checks in order:
  1. Validation (`ValidationError`): `account_id`, `expected_version`, `AccountStatus` member or exact uppercase string.
  2. Existence (`AccountNotFoundError`).
  3. Version (`VersionConflictError`), **before** any no-op check.
  4. Lifecycle: `CLOSED -> CLOSED` is a no-op; `CLOSED -> ACTIVE/FROZEN` raises `AccountStatusError`; `-> CLOSED` requires every balance and every held balance to be zero (`AccountStatusError` otherwise); requesting the current status is a no-op (no version bump); other transitions (`ACTIVE <-> FROZEN`, `ACTIVE/FROZEN -> CLOSED`) bump `version` by 1.
- **`set_daily_limit(account_id, daily_limit, expected_version)`**, checks in order: validation (`None` or finite `Decimal >= 0` within base precision and `< 10^100`), existence, version (before no-op), status (`CLOSED` -> `AccountStatusError`), then no-op if unchanged, otherwise update and bump `version` by 1.
- **`get_daily_usage(account_id, timestamp)`**: validates inputs, `AccountNotFoundError` if missing; returns the consumed usage (base-currency `Decimal`, canonical zero when none) of the **local accounting day** containing `timestamp` (see *Daily Limits*). Read-only: never triggers expiration.

---

## Time, Accounting Days and Expiration

### Local accounting day

- The accounting day of an instant is `instant.astimezone(engine.daily_limit_tz).date()`.
- With a `ZoneInfo`, days follow local civil time including DST: a spring-forward day lasts 23 hours, a fall-back day 25 hours, and both repetitions of an ambiguous local hour belong to the same local date. Local midnight `00:00:00` begins a new day; `23:59:59.999999` belongs to the previous day. Different offsets for the same instant map to the same day.

### Hold expiration (inclusive boundary)

A hold is **due** at instant `t` when `hold.expires_at <= t`. Due ACTIVE holds move to `EXPIRED` in two ways:

1. **Global sweep — `expire_holds(as_of)`**: validates `as_of`; expires every ACTIVE hold due at `as_of` in ascending creation order (`resolved_at = as_of_utc`); bumps each affected account's `version` **exactly once** per call; returns the expired `HoldSnapshot`s in creation order (`()` when nothing is due, with no version bumps).
2. **Lazy (on-demand) expiration** inside the four idempotent mutating operations. Each operation has a set of *participating accounts*:

   | Operation | Participating accounts |
   | --- | --- |
   | `execute_transfers` | every account named in any leg |
   | `create_hold` | `from_account` |
   | `capture_hold` | the hold's `from_account` and `to_account` |
   | `release_hold` | the hold's `from_account` |

   When such an operation is executed fresh (not replayed) at `timestamp`, every ACTIVE hold whose `from_account` participates and that is due at `timestamp` (other than the hold being captured or released) is expired **as part of that operation**, with `resolved_at = timestamp_utc`, before the balance and daily-limit checks of that operation are evaluated (so funds and capacity freed by the expiry are usable by it).
   - The expiration and the operation are **one atomic unit**: if the operation fails for any reason, the expirations it would have performed are not committed either.
   - Expiration folded into an operation does **not** add version bumps: each participating account is bumped exactly once by the committed operation. Account versions are compared against the state *before* lazy expiration.
   - Idempotent replays return the stored receipt and never expire anything.
   - Reads (`get_account`, `get_hold`, `get_holds`, `get_daily_usage`, `get_ledger`, `get_idempotency_record`) and `set_account_status` / `set_daily_limit` never expire holds.

Every expiration (global or lazy) releases the hold's remaining source amount from `held_balances` and refunds the hold's remaining daily-limit reservation (`remaining_daily_limit_amount`) to `hold.daily_limit_day`, never to any other day, then zeroes `remaining_amount` and `remaining_daily_limit_amount`. Already-captured amounts and their daily-limit consumption are untouched. A hold can be expired only once.

---

## Transfers (`execute_transfers`)

Each leg dict contains exactly `{"from", "to", "amount", "currency"}` or those keys plus `"target_currency"` (defaults to `"currency"`). Self-transfers raise `ValidationError`. Legs apply in order; credits from earlier legs are available to later legs; a sender that would go below zero at any leg aborts the batch even if a later leg would refill it.

Checks in this order (the first failing check determines the exception; every check of a stage covers the whole batch before the next stage):

1. **Validation** (`ValidationError` / `UnsupportedCurrencyError`): key, timestamp, non-empty `list`/`tuple` of legs (validated in order), `expected_versions` is a `dict` covering exactly the participating accounts with valid versions.
2. **Idempotency** at `timestamp` (see *Idempotency*).
3. **Existence** (`AccountNotFoundError`).
4. **Versions** (`VersionConflictError`).
5. **Status** (`AccountStatusError`): per leg in order, no `CLOSED` sender/receiver and no `FROZEN` sender (`FROZEN` accounts may receive).
6. **Rates** per leg in order: settlement conversion (`ExchangeRateNotFoundError`, zero-rounded settlement `ValidationError`), then the sender's base-currency valuation (required when the sender has a `daily_limit`: missing rate `ExchangeRateNotFoundError`, zero valuation `ValidationError`; when the sender has no limit and no `source -> base` rate exists, that leg is not valued).
7. **Available balances** (`InsufficientFundsError`) per leg in order, after lazy expiration, against `balance - held`. A credit that would reach `>= 10^100` raises `ValidationError`.
8. **Daily limits** (`DailyLimitExceededError`): base valuations accumulate per sender on the local day of `timestamp`, leg by leg; exceeding the limit aborts.

On success: balances change, one `LedgerEntry(entry_type=TRANSFER)` per leg is appended with contiguous numbers, base valuations are added to each sender's usage for that day (also when its `daily_limit is None`, if a valuation exists), each participating account's version is bumped once, the record is stored and a `BatchReceipt` (participants sorted by `account_id`, post-commit) is returned.

---

## Holds and Reservations

### State machine

- Created `ACTIVE` with `remaining_amount == source_amount`, all captured/released totals zero, `remaining_daily_limit_amount == daily_limit_amount`, `captured_daily_limit_amount == 0`.
- `ACTIVE -> ACTIVE`: partial capture or partial release (`0 < amount < remaining_amount`), allowed only when `created_at <= timestamp < expires_at`; `resolved_at` stays `None`.
- `ACTIVE -> CAPTURED` / `ACTIVE -> RELEASED`: a capture or release that brings `remaining_amount` to zero (`amount is None` or `amount == remaining_amount`); `resolved_at = timestamp_utc`.
- `ACTIVE -> EXPIRED`: see *Hold expiration*.
- `CAPTURED`, `RELEASED`, `EXPIRED` are terminal.

### Settlement value `T` (cumulative, exact remainder)

For a hold with source amount `S`, snapshotted target amount `target_amount = conv(S, rate)`, and a cumulative captured source amount `x`:

- `T(x) = target_amount` when `x == S`;
- otherwise `T(x) = conv(x, rate, target_currency)` (`x` itself for same-currency holds).

After every capture, `captured_target_amount == T(captured_amount)`; the ledger entry of a capture credits exactly `T(captured_after) - T(captured_before)`, which must be `> 0` (else `ValidationError`). Consequently the sum of all capture credits of a hold equals `T(total captured)`, never exceeds `target_amount`, and a hold captured in full credits exactly `target_amount` however it was split.

### Daily-limit valuation `V` and conservation

For a hold with source amount `S`, snapshotted `daily_limit_amount` and daily-limit rate `r`, and a source amount `x`:

- `V(x) = 0` when `x == 0` or `daily_limit_amount == 0`;
- `V(S) = daily_limit_amount`;
- otherwise `V(x) = max(conv(x, r, base_currency), one minor unit of base_currency)` (a positive spend under a hold that reserved capacity never values at zero).

At every moment the hold's net contribution to its from-account's usage on `daily_limit_day` is:

- `captured_daily_limit_amount = V(captured_amount)`, and
- `captured_daily_limit_amount + remaining_daily_limit_amount = V(captured_amount + remaining_amount)` while `ACTIVE`, and `= V(captured_amount)` once terminal.

`V` is monotone, so: a capture never changes usage (it only moves value from reserved to captured); a release refunds exactly the drop of `V(captured + remaining)`; expiration refunds `remaining_daily_limit_amount`; cumulative refunds can never exceed the original reservation; and partial releases can never manufacture capacity through rounding (releasing part of a hold refunds nothing while the still-capturable remainder values at the full reservation). All refunds go to `daily_limit_day`.

### Operations

- **`create_hold(idempotency_key, from_account, to_account, amount, currency, expected_version, timestamp, expires_at, *, target_currency=None)`**, in order:
  1. Validation: identifiers, `from_account != to_account`, currencies, `amount` (`> 0`, `currency` precision, magnitude), `expected_version`, both timestamps.
  2. Idempotency, with retry precedence: `timestamp < record.created_at` -> `ValidationError`; an active record with an equivalent request replays (`replayed=True`) **even if `timestamp >= expires_at`**; otherwise `expires_at <= timestamp` -> `ValidationError`; then an active record with a different request -> `IdempotencyConflictError`.
  3. Existence of `from_account` then `to_account`; `from_account` version; statuses (`from_account` must be `ACTIVE`, `to_account` must not be `CLOSED`); settlement conversion; daily-limit valuation (required when `from_account.daily_limit is not None`; when it is `None` and no `source -> base` rate exists, `daily_limit_amount` is canonical zero); lazy expiration; available balance (`InsufficientFundsError`); daily limit on the local day of `timestamp` (`DailyLimitExceededError`).
  4. Commit: next ID `"H-1"`, `"H-2"`, ...; `held += amount`; reserve `daily_limit_amount` on `daily_limit_day`; bump `from_account.version` once; store the record; return `HoldReceipt`.
- **`capture_hold(idempotency_key, hold_id, expected_versions, timestamp, *, amount=None)`**, in order:
  1. Validation: identifiers, `expected_versions` non-empty `dict` of valid versions, `timestamp`, and when given `amount` finite, `> 0`, `< 10^100`, with no non-zero digits beyond 3 decimal places.
  2. If the hold exists and `amount` is given: `amount` must fit `hold.source_currency` precision (`ValidationError`). This check precedes the idempotency lookup, so a malformed amount always raises `ValidationError` and can neither replay nor conflict.
  3. Idempotency.
  4. `HoldNotFoundError`; then `timestamp < created_at` or `set(expected_versions) != {from_account, to_account}` -> `ValidationError`.
  5. State: `EXPIRED` -> `HoldExpiredError`; `CAPTURED`/`RELEASED` -> `HoldStateError`; `timestamp >= expires_at` -> `HoldExpiredError`.
  6. `amount > remaining_amount` -> `ValidationError`; non-positive settlement increment -> `ValidationError`.
  7. Versions of both accounts; statuses (`from_account` must be `ACTIVE`, `to_account` must not be `CLOSED`); receiver balance must stay `< 10^100` (`ValidationError`).
  8. Commit (with lazy expiration): update hold totals per `T` and `V`; `held` and `balance` of `from_account` decrease by the captured amount; `to_account` is credited the settlement increment; append `LedgerEntry(HOLD_CAPTURE, hold_id=..., exchange_rate=snapshot rate)`; bump both versions once; store the record; return `CaptureReceipt`.
- **`release_hold(idempotency_key, hold_id, expected_version, timestamp, *, amount=None)`**: same validation and precision-before-idempotency rule as capture; then idempotency; `HoldNotFoundError`; `timestamp < created_at` -> `ValidationError`; state checks as for capture; `amount > remaining_amount` -> `ValidationError`; `from_account` version; `from_account` must not be `CLOSED` (`FROZEN` may release). Commit (with lazy expiration): reduce `held`, refund per `V` to `daily_limit_day`, update totals, bump `from_account.version` once, store the record, return `HoldReceipt`.
- **`get_hold(hold_id)`** / **`get_holds(account_id=None, status=None)`**: `get_hold` validates and raises `HoldNotFoundError` for unknown IDs. `get_holds` validates `account_id` (`AccountNotFoundError` if unknown; filters by `from_account` only) and `status` (`HoldStatus` member or exact uppercase string, else `ValidationError`), returning matches in creation order.

---

## Daily Limit Policy & Edge Cases

- Limits are denominated in `engine.base_currency`. Consumers: outgoing transfer legs and hold reservations (net of the hold rules above). Not consumers: incoming credits, captures, failed operations.
- Multiple operations on the same local day accumulate, including at the same timestamp.
- **Reversed / compensating transfers:** sending funds back is a new outgoing transfer of the other account; it does not restore the original sender's capacity.
- **Mid-day changes (`set_daily_limit`):** lowering below consumed usage does not reverse anything; further spending that day is blocked until usage falls (release/expiration) or a new local day starts. Raising or removing applies immediately. Valued spend is tracked even while `daily_limit is None`, so a limit set mid-day accounts for earlier same-day spend.

---

## Idempotency with Expiration & Inspection

- `execute_transfers`, `create_hold`, `capture_hold` and `release_hold` share one key namespace; reusing an active key for a different operation raises `IdempotencyConflictError`.
- Each committed operation stores an `IdempotencyRecord` with `created_at = timestamp_utc`, `expires_at = created_at + idempotency_ttl`, the original receipt, and an immutable `metadata` with exactly:
  - `execute_transfers`: `{"accounts": tuple[str, ...], "leg_count": int}` (sorted distinct participants).
  - `create_hold`: `{"hold_id": str, "from_account": str, "to_account": str}`.
  - `capture_hold`: `{"hold_id": str, "accounts": tuple[str, ...], "amount": Decimal}` (sorted pair; captured source amount).
  - `release_hold`: `{"hold_id": str, "from_account": str, "amount": Decimal}` (released source amount).
- **Boundary:** `timestamp < record.created_at` -> `ValidationError`; `created_at <= timestamp < expires_at` -> active (equivalent request replays the stored receipt with `replayed=True` without re-checking anything; a different valid request raises `IdempotencyConflictError`); `timestamp >= expires_at` -> expired (executes fresh; the record is replaced only if the new execution commits).
- **Request equivalence:** two requests are equivalent iff they are the same operation with the same validated arguments, where: `list` vs `tuple` and `dict` key order do not matter; `str` vs `Currency` do not matter; an omitted `target_currency` equals an explicit identical one; timestamps are compared as instants (`timestamp` itself is not part of the request, `expires_at` is); `expected_versions` compare as mappings; Decimal amounts compare by **exact numeric value** (`Decimal("10")`, `Decimal("10.00")`, `Decimal("1E+1")` and `Decimal("10." + "0" * 300)` are equivalent; every non-zero digit is significant, no matter how far right). `IdempotencyRecord.request_fingerprint` is an opaque, implementation-defined tuple.
- Failed operations never create, reserve or overwrite a record. Expired records stay readable via `get_idempotency_record` until overwritten.
- **`get_idempotency_record(key)`** validates the key and returns the record or `None`. **`get_ledger()`** returns all entries in ascending `number` order.

---

## Atomicity, Concurrency & Invariants

- **Atomicity:** a failed operation leaves zero mutations (balances, held balances, versions, statuses, limits, daily usage, holds and their totals, hold numbering, ledger and numbering, idempotency records, and any lazy expiration it would have performed). Readers never observe a partially applied operation.
- **Caller isolation:** inputs are never mutated; later mutation of caller objects never affects stored state or equivalence.
- **Concurrency:** every public method is thread-safe and linearizable. Required properties:
  - Concurrent operations can never overspend, over-reserve, exceed a daily limit, or violate any invariant below.
  - Optimistic concurrency: when several operations present the same `expected_version` for an account, at most one of them commits; the others raise `VersionConflictError`.
  - Concurrent duplicate requests with one idempotency key execute exactly once (one `replayed=False`, all others `replayed=True`).
  - No deadlock, whatever the mix of multi-account batches, captures, releases and sweeps.
  - The engine must not serialize all operations behind one engine-wide lock held for an operation's entire duration: operations whose participating accounts are disjoint must be able to run in parallel (short critical sections for shared registries are fine).
- **Invariants after every call:**
  1. `balances >= 0`, `held_balances >= 0`, `available_balances == balances - held_balances >= 0`.
  2. `held_balances[a][c]` equals the sum of `remaining_amount` over `ACTIVE` holds of `(a, c)`.
  3. For every hold, `captured_amount + released_amount + remaining_amount <= source_amount` (equal unless `EXPIRED`), `captured_target_amount == T(captured_amount) <= target_amount`, and the hold's contribution to `daily_limit_day` follows `V` as specified.
  4. Replaying `get_ledger()` from initial balances reproduces every balance and every `*_balance_after`.
  5. Per currency, total balance equals total initial balance plus FX inflows minus FX outflows.

---

## Error Table

| Exception                   | Raised For |
| --------------------------- | ---------- |
| `ValidationError`           | Invalid type/shape/precision, non-finite/non-positive amount, out-of-range magnitude (`>= 10^100`) or rate, `bool` as int, naive timestamp, self-transfer/self-hold, `expires_at <= timestamp`, capture/release exceeding `remaining_amount`, settlement or active daily-limit valuation rounding to zero, replay timestamp before `created_at`, invalid status, invalid engine configuration |
| `AccountAlreadyExistsError` | `create_account` with an existing `account_id` |
| `UnsupportedCurrencyError`  | Unsupported currency code string (subclass of `ValidationError`) |
| `IdempotencyConflictError`  | Active idempotency key reused with a different valid request or operation |
| `AccountNotFoundError`      | Unknown `account_id` |
| `VersionConflictError`      | Expected account version does not match |
| `AccountStatusError`        | Reopening `CLOSED`, closing with non-zero balance or active hold, `CLOSED` participant, `FROZEN` sender/hold creator/capture sender, modifying the limit of a `CLOSED` account |
| `ExchangeRateNotFoundError` | Missing directed rate for settlement or required daily-limit valuation |
| `InsufficientFundsError`    | Available balance (`balance - held`) would drop below zero |
| `DailyLimitExceededError`   | Outgoing transfer(s) or hold would exceed the limit for that local day |
| `HoldNotFoundError`         | Unknown `hold_id` |
| `HoldStateError`            | Capturing or releasing a `CAPTURED` or `RELEASED` hold |
| `HoldExpiredError`          | Capturing or releasing an `EXPIRED` hold or an `ACTIVE` hold at `timestamp >= expires_at` (subclass of `HoldStateError`) |

---

## Worked Examples

Every example is executable: `python -B scripts/run_examples.py` runs each block below against the implementation selected by `IMPL` and fails on the first unmet `assert`.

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

# 50.00 USD -> EUR at 0.925 = 46.25 EUR (exact)
h_rec = eng.create_hold("hold-1", "alice", "merchant", Decimal("50.00"), "USD", 0,
                        t0, t0 + timedelta(minutes=30), target_currency="EUR")
assert h_rec.hold.hold_id == "H-1"
assert h_rec.hold.target_amount == Decimal("46.25")
assert h_rec.account.available_balances[Currency.USD] == Decimal("50.00")
assert eng.get_daily_usage("alice", t0) == Decimal("50.00")

eng.set_exchange_rate("USD", "EUR", Decimal("1.20"), t0 + timedelta(minutes=10))
c_rec = eng.capture_hold("cap-1", "H-1", {"alice": 1, "merchant": 0}, t0 + timedelta(minutes=15))
assert c_rec.hold.status == HoldStatus.CAPTURED
assert c_rec.entry.entry_type == LedgerEntryType.HOLD_CAPTURE
assert c_rec.entry.exchange_rate == Decimal("0.925")
assert c_rec.entry.target_amount == Decimal("46.25")
assert eng.get_account("alice").balances[Currency.USD] == Decimal("50.00")
assert eng.get_account("merchant").balances[Currency.EUR] == Decimal("46.25")
assert eng.get_daily_usage("alice", t0) == Decimal("50.00")  # capture does not double-count
```

### Example 2: Cross-Day Hold, Lazy Expiration and Daily-Limit Isolation

```python
from datetime import datetime, timezone
from decimal import Decimal
from wallet import Currency, HoldStatus, WalletEngine

eng = WalletEngine()
eng.create_account("alice", {"USD": Decimal("300.00")}, daily_limit=Decimal("100.00"))
eng.create_account("bob")
day1 = datetime(2026, 6, 1, 23, 50, 0, tzinfo=timezone.utc)
exp = datetime(2026, 6, 1, 23, 55, 0, tzinfo=timezone.utc)
day2 = datetime(2026, 6, 2, 0, 5, 0, tzinfo=timezone.utc)

eng.create_hold("h-d1", "alice", "bob", Decimal("80.00"), "USD", 0, day1, exp)
# Alice's Day 2 transfer lazily expires her due Day 1 hold inside the same commit.
r = eng.execute_transfers(
    "tx-d2", [{"from": "alice", "to": "bob", "amount": Decimal("40.00"), "currency": "USD"}],
    {"alice": 1, "bob": 0}, day2,
)
hold = eng.get_hold("H-1")
assert hold.status == HoldStatus.EXPIRED and hold.resolved_at == day2
assert eng.get_account("alice").version == 2           # one bump for transfer + expiry
assert eng.get_daily_usage("alice", day1) == Decimal("0.00")   # refunded to Day 1 only
assert eng.get_daily_usage("alice", day2) == Decimal("40.00")
assert eng.get_account("alice").available_balances[Currency.USD] == Decimal("260.00")
assert eng.expire_holds(day2) == ()                     # nothing left to sweep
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

# 0.01 USD * 2.5 = 0.025 EUR -> ROUND_HALF_EVEN -> 0.02 EUR
legs = [{"from": "alice", "to": "bob", "amount": Decimal("0.01"), "currency": "USD", "target_currency": "EUR"}]
r1 = eng.execute_transfers("k1", legs, {"alice": 0, "bob": 0}, t0)
assert r1.replayed is False and r1.entries[0].target_amount == Decimal("0.02")

r2 = eng.execute_transfers("k1", legs, {"alice": 0, "bob": 0}, t0 + ttl - timedelta(microseconds=1))
assert r2.replayed is True and r2.timestamp == t0

try:  # at exactly t0 + ttl the key is expired: fresh execution against live versions
    eng.execute_transfers("k1", legs, {"alice": 0, "bob": 0}, t0 + ttl)
    raise AssertionError("expected VersionConflictError")
except VersionConflictError:
    pass
r3 = eng.execute_transfers("k1", legs, {"alice": 1, "bob": 1}, t0 + ttl)
assert r3.replayed is False
assert eng.get_account("bob").balances[Currency.EUR] == Decimal("0.04")
```

### Example 4: Partial Capture, Partial Release and Cross-Day Expiration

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

h = eng.create_hold("h1", "alice", "merchant", Decimal("100.00"), "EUR", 0, day1, exp, target_currency="USD")
assert h.hold.remaining_daily_limit_amount == Decimal("110.50")

eng.set_exchange_rate("EUR", "USD", Decimal("1.50"), day1 + timedelta(seconds=30))
c1 = eng.capture_hold("c1", "H-1", {"alice": 1, "merchant": 0}, day1 + timedelta(minutes=1), amount=Decimal("40.00"))
assert c1.hold.status == HoldStatus.ACTIVE and c1.hold.remaining_amount == Decimal("60.00")
assert c1.entry.target_amount == Decimal("44.20")                 # snapshot 1.105, not 1.50
assert c1.hold.captured_daily_limit_amount == Decimal("44.20")    # V(40.00)
assert c1.hold.remaining_daily_limit_amount == Decimal("66.30")   # V(100.00) - V(40.00)

r1 = eng.release_hold("r1", "H-1", 2, day1 + timedelta(minutes=2), amount=Decimal("20.00"))
assert r1.hold.remaining_amount == Decimal("40.00")
assert eng.get_daily_usage("alice", day1) == Decimal("88.40")     # V(40 captured + 40 remaining)

expired = eng.expire_holds(day2)
assert len(expired) == 1 and expired[0].status == HoldStatus.EXPIRED
assert expired[0].remaining_amount == Decimal("0.00")
assert eng.get_daily_usage("alice", day1) == Decimal("44.20")     # only V(captured) remains
assert eng.get_daily_usage("alice", day2) == Decimal("0.00")
assert eng.get_account("alice").balances[Currency.EUR] == Decimal("60.00")
assert eng.get_account("alice").held_balances[Currency.EUR] == Decimal("0.00")
```

### Example 5: Partial Releases Cannot Manufacture Daily-Limit Capacity

```python
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from wallet import DailyLimitExceededError, HoldStatus, WalletEngine

t0 = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
eng = WalletEngine(base_currency="USD")
eng.create_account("alice", {"JPY": Decimal("100")}, daily_limit=Decimal("0.01"))
eng.create_account("shop")
eng.set_exchange_rate("JPY", "USD", Decimal("0.006"), t0)

eng.create_hold("h", "alice", "shop", Decimal("2"), "JPY", 0, t0, t0 + timedelta(hours=1))  # V(2) = 0.01
r = eng.release_hold("r", "H-1", 1, t0, amount=Decimal("1"))
assert r.hold.remaining_daily_limit_amount == Decimal("0.01")   # V(1) = max(0.006 -> 0.01, 0.01)
assert eng.get_daily_usage("alice", t0) == Decimal("0.01")      # nothing refunded
try:
    eng.create_hold("h2", "alice", "shop", Decimal("2"), "JPY", 2, t0, t0 + timedelta(hours=1))
    raise AssertionError("expected DailyLimitExceededError")
except DailyLimitExceededError:
    pass
c = eng.capture_hold("c", "H-1", {"alice": 2, "shop": 0}, t0)
assert c.hold.status == HoldStatus.CAPTURED
assert eng.get_daily_usage("alice", t0) == Decimal("0.01")
```

### Example 6: Cumulative Settlement and Exact Fingerprints

```python
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from wallet import HoldStatus, ValidationError, WalletEngine

t0 = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
eng = WalletEngine()
eng.create_account("alice", {"USD": Decimal("3.00")})
eng.create_account("shop")
eng.set_exchange_rate("USD", "EUR", Decimal("1.005"), t0)
eng.create_hold("h", "alice", "shop", Decimal("3.00"), "USD", 0, t0, t0 + timedelta(hours=1),
                target_currency="EUR")                       # target 3.015 -> 3.02 EUR
c1 = eng.capture_hold("c1", "H-1", {"alice": 1, "shop": 0}, t0, amount=Decimal("1.00"))
c2 = eng.capture_hold("c2", "H-1", {"alice": 2, "shop": 1}, t0, amount=Decimal("1.00"))
c3 = eng.capture_hold("c3", "H-1", {"alice": 3, "shop": 2}, t0)
assert [c.entry.target_amount for c in (c1, c2, c3)] == [Decimal("1.00"), Decimal("1.01"), Decimal("1.01")]
assert c3.hold.status == HoldStatus.CAPTURED and c3.hold.captured_target_amount == Decimal("3.02")

assert eng.capture_hold("c1", "H-1", {"alice": 1, "shop": 0}, t0, amount=Decimal("1." + "0" * 300)).replayed
try:
    eng.capture_hold("c1", "H-1", {"alice": 1, "shop": 0}, t0, amount=Decimal("1." + "0" * 260 + "1"))
    raise AssertionError("expected ValidationError")
except ValidationError:
    pass
```

### Example 7: IANA Zone with DST (23-hour local day)

```python
import io, struct, zoneinfo
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from wallet import WalletEngine

def eastern():  # ZoneInfo("America/New_York") works too when a tz database is installed
    blk = b"TZif2" + b"\0" * 15 + struct.pack(">6l", 0, 0, 0, 0, 1, 4) + struct.pack(">lBB", -18000, 0, 0) + b"EST\0"
    return zoneinfo.ZoneInfo.from_file(io.BytesIO(blk + blk + b"\nEST5EDT,M3.2.0,M11.1.0\n"), key="Example/Eastern")

eng = WalletEngine(daily_limit_tz=eastern())
eng.create_account("alice", {"USD": Decimal("500.00")}, daily_limit=Decimal("100.00"))
eng.create_account("bob")
start = datetime(2026, 3, 8, 5, 0, tzinfo=timezone.utc)   # local 00:00 EST, 2026-03-08
end = datetime(2026, 3, 9, 4, 0, tzinfo=timezone.utc)     # local 00:00 EDT, 2026-03-09
assert end - start == timedelta(hours=23)
h = eng.create_hold("h", "alice", "bob", Decimal("90.00"), "USD", 0, end - timedelta(minutes=30), end)
assert h.hold.daily_limit_day == date(2026, 3, 8)
eng.execute_transfers("t", [{"from": "alice", "to": "bob", "amount": Decimal("100.00"), "currency": "USD"}],
                      {"alice": 1, "bob": 0}, end)          # lazily expires H-1 first
assert eng.get_daily_usage("alice", end - timedelta(microseconds=1)) == Decimal("0.00")
assert eng.get_daily_usage("alice", end) == Decimal("100.00")
```
