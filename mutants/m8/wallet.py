from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from contextlib import ExitStack as _ExitStack, contextmanager as _contextmanager
from dataclasses import dataclass, replace as _replace
from datetime import date, datetime, timedelta, timezone, tzinfo
from decimal import Decimal, ROUND_HALF_EVEN as _ROUND_HALF_EVEN, localcontext as _localcontext
from enum import Enum
import threading as _threading
from types import MappingProxyType
from zoneinfo import ZoneInfo

__all__ = [
    "AccountAlreadyExistsError",
    "AccountNotFoundError",
    "AccountSnapshot",
    "AccountStatus",
    "AccountStatusError",
    "BatchReceipt",
    "CURRENCY_PRECISION",
    "CaptureReceipt",
    "Currency",
    "DailyLimitExceededError",
    "ExchangeRateNotFoundError",
    "ExchangeRateSnapshot",
    "HoldExpiredError",
    "HoldNotFoundError",
    "HoldReceipt",
    "HoldSnapshot",
    "HoldStateError",
    "HoldStatus",
    "IdempotencyConflictError",
    "IdempotencyRecord",
    "InsufficientFundsError",
    "LedgerEntry",
    "LedgerEntryType",
    "TransferLeg",
    "UnsupportedCurrencyError",
    "ValidationError",
    "VersionConflictError",
    "WalletEngine",
    "WalletError",
]


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class WalletError(Exception):
    """Base for every error the engine raises deliberately."""


class ValidationError(WalletError):
    """Raised when an input has an invalid type, value, precision, or structure."""


class AccountAlreadyExistsError(ValidationError):
    """Raised when creating an account with an identifier that already exists."""


class UnsupportedCurrencyError(ValidationError):
    """Raised when an operation references an unsupported currency code."""


class AccountNotFoundError(WalletError):
    """Raised when an operation references an unknown account identifier."""


class VersionConflictError(WalletError):
    """Raised when an expected account version does not match the current version."""


class IdempotencyConflictError(WalletError):
    """Raised when an active idempotency key is reused with a different valid request."""


class AccountStatusError(WalletError):
    """Raised when an account status forbids a transition, transfer, or hold action."""


class ExchangeRateNotFoundError(WalletError):
    """Raised when a required directed exchange rate has not been configured."""


class InsufficientFundsError(WalletError):
    """Raised when an operation would reduce an account's available balance below zero."""


class DailyLimitExceededError(WalletError):
    """Raised when an outgoing transfer or hold would exceed an account's daily limit."""


class HoldNotFoundError(WalletError):
    """Raised when an operation references an unknown hold identifier."""


class HoldStateError(WalletError):
    """Raised when a hold's state forbids the requested transition."""


class HoldExpiredError(HoldStateError):
    """Raised when capturing or releasing a hold that is expired at the given timestamp."""


# ---------------------------------------------------------------------------
# Enums & currency configuration
# ---------------------------------------------------------------------------


class Currency(str, Enum):
    USD = "USD"
    EUR = "EUR"
    GBP = "GBP"
    JPY = "JPY"
    KWD = "KWD"


CURRENCY_PRECISION: Mapping[Currency, int] = MappingProxyType(
    {
        Currency.USD: 2,
        Currency.EUR: 2,
        Currency.GBP: 2,
        Currency.JPY: 0,
        Currency.KWD: 3,
    }
)

_CURRENCY_QUANTS: dict[Currency, Decimal] = {
    ccy: Decimal(10) ** -prec for ccy, prec in CURRENCY_PRECISION.items()
}

_CURRENCY_ZEROS: dict[Currency, Decimal] = {
    ccy: Decimal(0).quantize(_CURRENCY_QUANTS[ccy]) for ccy in Currency
}


class AccountStatus(str, Enum):
    ACTIVE = "ACTIVE"
    FROZEN = "FROZEN"  # may receive; may not send, create holds, or capture holds
    CLOSED = "CLOSED"  # may neither send nor receive; irreversible


class HoldStatus(str, Enum):
    ACTIVE = "ACTIVE"
    CAPTURED = "CAPTURED"
    RELEASED = "RELEASED"
    EXPIRED = "EXPIRED"


class LedgerEntryType(str, Enum):
    TRANSFER = "TRANSFER"
    HOLD_CAPTURE = "HOLD_CAPTURE"


# ---------------------------------------------------------------------------
# Public immutable value types
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AccountSnapshot:
    account_id: str
    balances: Mapping[Currency, Decimal]
    held_balances: Mapping[Currency, Decimal]
    available_balances: Mapping[Currency, Decimal]
    daily_limit: Decimal | None
    version: int
    status: AccountStatus


@dataclass(frozen=True)
class ExchangeRateSnapshot:
    source_currency: Currency
    target_currency: Currency
    rate: Decimal
    updated_at: datetime | None


@dataclass(frozen=True)
class TransferLeg:
    from_account: str
    to_account: str
    amount: Decimal
    currency: Currency
    target_currency: Currency


@dataclass(frozen=True)
class LedgerEntry:
    number: int
    entry_type: LedgerEntryType
    timestamp: datetime
    from_account: str
    to_account: str
    source_currency: Currency
    target_currency: Currency
    source_amount: Decimal
    target_amount: Decimal
    exchange_rate: Decimal
    from_balance_after: Decimal
    to_balance_after: Decimal
    hold_id: str | None = None


@dataclass(frozen=True)
class BatchReceipt:
    idempotency_key: str
    replayed: bool
    timestamp: datetime
    entries: tuple[LedgerEntry, ...]
    accounts: tuple[AccountSnapshot, ...]


@dataclass(frozen=True)
class HoldSnapshot:
    hold_id: str
    from_account: str
    to_account: str
    source_currency: Currency
    target_currency: Currency
    source_amount: Decimal
    target_amount: Decimal
    exchange_rate: Decimal
    daily_limit_amount: Decimal
    daily_limit_currency: Currency
    daily_limit_day: date
    created_at: datetime
    expires_at: datetime
    status: HoldStatus
    resolved_at: datetime | None = None
    remaining_amount: Decimal = Decimal("0")
    captured_amount: Decimal = Decimal("0")
    released_amount: Decimal = Decimal("0")
    captured_target_amount: Decimal = Decimal("0")
    captured_daily_limit_amount: Decimal = Decimal("0")
    remaining_daily_limit_amount: Decimal = Decimal("0")


@dataclass(frozen=True)
class HoldReceipt:
    idempotency_key: str
    replayed: bool
    timestamp: datetime
    hold: HoldSnapshot
    account: AccountSnapshot


@dataclass(frozen=True)
class CaptureReceipt:
    idempotency_key: str
    replayed: bool
    timestamp: datetime
    hold: HoldSnapshot
    entry: LedgerEntry
    accounts: tuple[AccountSnapshot, ...]


@dataclass(frozen=True)
class IdempotencyRecord:
    idempotency_key: str
    operation: str
    request_fingerprint: tuple
    created_at: datetime
    expires_at: datetime
    result: BatchReceipt | HoldReceipt | CaptureReceipt
    metadata: Mapping[str, object]


# ---------------------------------------------------------------------------
# Internal immutable state records
# ---------------------------------------------------------------------------
#
# Published state is never mutated in place. Every committed operation builds
# replacement objects in a private draft and then swaps them into the engine's
# dictionaries inside one short critical section. Readers therefore always see
# either the complete pre-operation state or the complete post-operation state.


@dataclass(frozen=True)
class _Account:
    balances: Mapping[Currency, Decimal]
    held: Mapping[Currency, Decimal]
    daily_limit: Decimal | None
    daily_usage: Mapping[date, Decimal]
    version: int
    status: AccountStatus


@dataclass(frozen=True)
class _Hold:
    sequence: int
    hold_id: str
    from_account: str
    to_account: str
    source_currency: Currency
    target_currency: Currency
    source_amount: Decimal
    target_amount: Decimal
    exchange_rate: Decimal
    daily_limit_amount: Decimal
    daily_limit_currency: Currency
    daily_limit_day: date
    daily_limit_rate: Decimal | None
    created_at: datetime
    expires_at: datetime
    remaining_amount: Decimal
    captured_amount: Decimal
    released_amount: Decimal
    captured_target_amount: Decimal
    captured_daily_limit_amount: Decimal
    remaining_daily_limit_amount: Decimal
    status: HoldStatus = HoldStatus.ACTIVE
    resolved_at: datetime | None = None


# ---------------------------------------------------------------------------
# Validation & exact Decimal helpers
# ---------------------------------------------------------------------------

# Strict magnitude bounds ensuring exact Decimal arithmetic without overflow
# or unbounded memory/CPU usage:
# - Monetary amounts/balances/results: strictly < 10**100 (adjusted() < 100)
# - Exchange rates: 10**-100 <= rate < 10**100, at most 100 significant digits
_MAX_AMOUNT_EXPONENT = 100
_MAX_RATE_EXPONENT = 100
_MAX_RATE_DIGITS = 100
_CALC_PREC = 250
_MAX_SCALE = max(CURRENCY_PRECISION.values())


def _check_id(value: object, field: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValidationError(
            f"{field}: expected a non-empty string without surrounding whitespace"
        )
    return value


def _check_int(value: object, field: str, minimum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValidationError(f"{field}: expected an integer >= {minimum}")
    return value


def _check_currency(value: object, field: str) -> Currency:
    if not isinstance(value, str):
        raise ValidationError(f"{field}: expected a currency code string or Currency enum")
    try:
        return Currency(value)
    except ValueError:
        raise UnsupportedCurrencyError(f"{field}: unsupported currency {value!r}") from None


def _check_timestamp(value: object, field: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValidationError(f"{field}: expected a timezone-aware datetime")
    return value.astimezone(timezone.utc)


def _canonical_decimal(value: Decimal) -> tuple[int, tuple[int, ...], int]:
    """Exact, context-free canonical form of a finite Decimal.

    Trailing zeros are stripped from the coefficient digit tuple and the exponent
    is adjusted with integer arithmetic, so numerically equal values map to the same
    tuple while every non-zero digit is preserved (no rounding, no context precision).
    Zero (of either sign and any exponent) maps to (0, (0,), 0).
    """
    sign, digits, exponent = value.as_tuple()
    assert isinstance(exponent, int)
    end = len(digits)
    while end > 0 and digits[end - 1] == 0:
        end -= 1
    if end == 0:
        return (0, (0,), 0)
    start = 0
    while digits[start] == 0:
        start += 1
    return (sign, tuple(digits[start:end]), exponent + (len(digits) - end))


def _fractional_digits(value: Decimal) -> int:
    """Number of significant (non-zero-terminated) fractional digits, computed exactly."""
    _sign, digits, exponent = _canonical_decimal(value)
    return max(0, -exponent)


def _check_positive_decimal_shape(value: object, field: str) -> Decimal:
    """Validate a finite positive Decimal within the magnitude bound and the widest
    supported currency scale (no supported currency accepts more fractional digits)."""
    if not isinstance(value, Decimal) or not value.is_finite():
        raise ValidationError(f"{field}: expected a finite Decimal")
    if value <= 0:
        raise ValidationError(f"{field}: expected a Decimal > 0")
    if value.adjusted() >= _MAX_AMOUNT_EXPONENT:
        raise ValidationError(
            f"{field}: magnitude exceeds maximum supported value (< 10^{_MAX_AMOUNT_EXPONENT})"
        )
    if _fractional_digits(value) > _MAX_SCALE:
        raise ValidationError(
            f"{field}: exceeds the precision of every supported currency"
        )
    return value


def _check_decimal_amount(
    value: object,
    currency: Currency,
    field: str,
    *,
    allow_zero: bool = False,
) -> Decimal:
    if not isinstance(value, Decimal) or not value.is_finite():
        raise ValidationError(f"{field}: expected a finite Decimal")
    if allow_zero:
        if value < 0:
            raise ValidationError(f"{field}: expected a Decimal >= 0")
    else:
        if value <= 0:
            raise ValidationError(f"{field}: expected a Decimal > 0")
    quant = _CURRENCY_QUANTS[currency]
    prec = CURRENCY_PRECISION[currency]
    if value == 0:
        return _CURRENCY_ZEROS[currency]
    if value.adjusted() >= _MAX_AMOUNT_EXPONENT:
        raise ValidationError(
            f"{field}: magnitude exceeds maximum supported value (< 10^{_MAX_AMOUNT_EXPONENT})"
        )
    if _fractional_digits(value) > prec:
        raise ValidationError(
            f"{field}: exceeds precision of {prec} decimal places for {currency.value}"
        )
    sign, digits, exponent = _canonical_decimal(value)
    with _localcontext() as ctx:
        ctx.prec = _CALC_PREC
        return Decimal((sign, digits, exponent)).quantize(quant, rounding=_ROUND_HALF_EVEN)


def _check_rate(value: object, field: str) -> Decimal:
    if not isinstance(value, Decimal) or not value.is_finite() or value <= 0:
        raise ValidationError(f"{field}: expected a finite positive Decimal")
    adj = value.adjusted()
    if adj >= _MAX_RATE_EXPONENT or adj < -_MAX_RATE_EXPONENT:
        raise ValidationError(
            f"{field}: exchange rate magnitude must satisfy "
            f"10^-{_MAX_RATE_EXPONENT} <= rate < 10^{_MAX_RATE_EXPONENT}"
        )
    if len(_canonical_decimal(value)[1]) > _MAX_RATE_DIGITS:
        raise ValidationError(
            f"{field}: exchange rate exceeds maximum of {_MAX_RATE_DIGITS} significant digits"
        )
    return value


def _convert_amount(amount: Decimal, rate: Decimal, target_currency: Currency) -> Decimal:
    quant = _CURRENCY_QUANTS[target_currency]
    prec = CURRENCY_PRECISION[target_currency]
    with _localcontext() as ctx:
        ctx.prec = _CALC_PREC
        raw = amount * rate.normalize()
        if raw == 0:
            return _CURRENCY_ZEROS[target_currency]
        if raw.adjusted() >= _MAX_AMOUNT_EXPONENT:
            raise ValidationError(
                f"converted amount exceeds maximum supported value (< 10^{_MAX_AMOUNT_EXPONENT})"
            )
        if raw.adjusted() < -(prec + 1):
            return _CURRENCY_ZEROS[target_currency]
        result = raw.quantize(quant, rounding=_ROUND_HALF_EVEN)
        if result != 0 and result.adjusted() >= _MAX_AMOUNT_EXPONENT:
            raise ValidationError(
                f"converted amount exceeds maximum supported value (< 10^{_MAX_AMOUNT_EXPONENT})"
            )
        return result


def _decimal_add(a: Decimal, b: Decimal, currency: Currency) -> Decimal:
    with _localcontext() as ctx:
        ctx.prec = _CALC_PREC
        res = (a + b).quantize(_CURRENCY_QUANTS[currency], rounding=_ROUND_HALF_EVEN)
        if res != 0 and res.adjusted() >= _MAX_AMOUNT_EXPONENT:
            raise ValidationError(
                f"monetary result exceeds maximum supported value (< 10^{_MAX_AMOUNT_EXPONENT})"
            )
        return res


def _decimal_sub(a: Decimal, b: Decimal, currency: Currency) -> Decimal:
    with _localcontext() as ctx:
        ctx.prec = _CALC_PREC
        return (a - b).quantize(_CURRENCY_QUANTS[currency], rounding=_ROUND_HALF_EVEN)


# ---------------------------------------------------------------------------
# Hold accounting (pure functions over immutable _Hold records)
# ---------------------------------------------------------------------------


def _is_due(hold: _Hold, as_of: datetime) -> bool:
    """A hold is expired at as_of once as_of reaches expires_at (inclusive boundary)."""
    return hold.expires_at <= as_of


def _hold_settlement_value(hold: _Hold, source_amount: Decimal) -> Decimal:
    """Cumulative settlement T(x) for a cumulative captured source amount x.

    T(source_amount) is exactly the snapshotted target_amount; otherwise
    T(x) = ROUND_HALF_EVEN(x * snapshotted rate). T is monotone non-decreasing,
    so cumulative credits can never exceed the hold's snapshotted target_amount.
    """
    if source_amount == hold.source_amount:
        return hold.target_amount
    if hold.source_currency is hold.target_currency:
        return source_amount
    return _convert_amount(source_amount, hold.exchange_rate, hold.target_currency)


def _hold_limit_value(hold: _Hold, source_amount: Decimal) -> Decimal:
    """Daily-limit valuation V(x) of a cumulative source amount x of a hold.

    V(0) = 0 and V(source_amount) = daily_limit_amount. For 0 < x < source_amount,
    V(x) = ROUND_HALF_EVEN(x * snapshotted daily_limit_rate), floored at one minor unit
    of the base currency when the hold reserved positive capacity (a positive spend
    under a reserving hold never values at zero). V is monotone non-decreasing.
    """
    base = hold.daily_limit_currency
    if hold.daily_limit_amount == 0 or source_amount == 0:
        return _CURRENCY_ZEROS[base]
    if source_amount == hold.source_amount:
        return hold.daily_limit_amount
    assert hold.daily_limit_rate is not None
    value = _convert_amount(source_amount, hold.daily_limit_rate, base)
    if value == 0:
        return _CURRENCY_QUANTS[base]
    return value


def _add_usage(usage: dict[date, Decimal], day: date, amount: Decimal, base: Currency) -> None:
    if amount == 0:
        return
    usage[day] = _decimal_add(usage.get(day, _CURRENCY_ZEROS[base]), amount, base)


def _refund_usage(usage: dict[date, Decimal], day: date, amount: Decimal, base: Currency) -> None:
    if amount == 0:
        return
    updated = _decimal_sub(usage.get(day, _CURRENCY_ZEROS[base]), amount, base)
    if updated == 0:
        usage.pop(day, None)
    else:
        usage[day] = updated


class _Draft:
    """Private, unpublished working copy of the accounts and holds an operation touches."""

    def __init__(self, states: Mapping[str, _Account], base: Currency) -> None:
        self.states = dict(states)
        self.base = base
        self.bal = {aid: dict(s.balances) for aid, s in states.items()}
        self.held = {aid: dict(s.held) for aid, s in states.items()}
        self.usage = {aid: dict(s.daily_usage) for aid, s in states.items()}
        self.holds: dict[str, _Hold] = {}

    def expire(self, hold: _Hold, as_of: datetime) -> _Hold:
        """Expire the remaining portion of an ACTIVE hold inside the draft."""
        src_zero = _CURRENCY_ZEROS[hold.source_currency]
        aid = hold.from_account
        self.held[aid][hold.source_currency] = _decimal_sub(
            self.held[aid][hold.source_currency], hold.remaining_amount, hold.source_currency
        )
        _refund_usage(
            self.usage[aid], hold.daily_limit_day, hold.remaining_daily_limit_amount, self.base
        )
        expired = _replace(
            hold,
            status=HoldStatus.EXPIRED,
            resolved_at=as_of,
            remaining_amount=src_zero,
            remaining_daily_limit_amount=_CURRENCY_ZEROS[self.base],
        )
        self.holds[hold.hold_id] = expired
        return expired

    def build(self, bump: set[str] | frozenset[str]) -> dict[str, _Account]:
        return {
            aid: _Account(
                balances=MappingProxyType(self.bal[aid]),
                held=MappingProxyType(self.held[aid]),
                daily_limit=s.daily_limit,
                daily_usage=MappingProxyType(self.usage[aid]),
                version=s.version + (1 if aid in bump else 0),
                status=s.status,
            )
            for aid, s in self.states.items()
        }


def _account_snapshot(account_id: str, acct: _Account) -> AccountSnapshot:
    balances = {ccy: acct.balances[ccy] for ccy in Currency}
    held = {ccy: acct.held[ccy] for ccy in Currency}
    available = {ccy: _decimal_sub(balances[ccy], held[ccy], ccy) for ccy in Currency}
    return AccountSnapshot(
        account_id=account_id,
        balances=MappingProxyType(balances),
        held_balances=MappingProxyType(held),
        available_balances=MappingProxyType(available),
        daily_limit=acct.daily_limit,
        version=acct.version,
        status=acct.status,
    )


def _hold_snapshot(hold: _Hold) -> HoldSnapshot:
    return HoldSnapshot(
        hold_id=hold.hold_id,
        from_account=hold.from_account,
        to_account=hold.to_account,
        source_currency=hold.source_currency,
        target_currency=hold.target_currency,
        source_amount=hold.source_amount,
        target_amount=hold.target_amount,
        exchange_rate=hold.exchange_rate,
        daily_limit_amount=hold.daily_limit_amount,
        daily_limit_currency=hold.daily_limit_currency,
        daily_limit_day=hold.daily_limit_day,
        created_at=hold.created_at,
        expires_at=hold.expires_at,
        status=hold.status,
        resolved_at=hold.resolved_at,
        remaining_amount=hold.remaining_amount,
        captured_amount=hold.captured_amount,
        released_amount=hold.released_amount,
        captured_target_amount=hold.captured_target_amount,
        captured_daily_limit_amount=hold.captured_daily_limit_amount,
        remaining_daily_limit_amount=hold.remaining_daily_limit_amount,
    )


# ---------------------------------------------------------------------------
# WalletEngine
# ---------------------------------------------------------------------------


class WalletEngine:
    """Thread-safe, deterministic, multi-currency in-memory wallet engine.

    Synchronization:
      * one lock per idempotency key (taken first; at most one per operation),
      * one lock per account (taken next, always in ascending account_id order),
      * a short, non-blocking-inside "publish" lock (innermost; never held while
        acquiring any other lock) guarding the shared dictionaries and the ledger.
    Operations on disjoint accounts run concurrently; operations sharing an account
    serialize on that account's lock. The fixed acquisition order prevents deadlock.
    """

    def __init__(
        self,
        *,
        base_currency: Currency | str = Currency.USD,
        idempotency_ttl: timedelta = timedelta(hours=24),
        daily_limit_tz: tzinfo = timezone.utc,
    ) -> None:
        self._base_currency = _check_currency(base_currency, "base_currency")
        if not isinstance(idempotency_ttl, timedelta) or idempotency_ttl <= timedelta(0):
            raise ValidationError("idempotency_ttl: expected a positive timedelta")
        if not isinstance(daily_limit_tz, (timezone, ZoneInfo)):
            raise ValidationError(
                "daily_limit_tz: expected a datetime.timezone or zoneinfo.ZoneInfo instance"
            )
        self._idempotency_ttl = idempotency_ttl
        self._daily_limit_tz = daily_limit_tz

        self._meta = _threading.Lock()
        self._account_locks: dict[str, _threading.Lock] = {}
        self._key_locks: dict[str, _threading.Lock] = {}
        self._accounts: dict[str, _Account] = {}
        self._rates: dict[tuple[Currency, Currency], tuple[Decimal, datetime]] = {}
        self._holds: dict[str, _Hold] = {}
        self._active_holds: dict[str, dict[str, None]] = {}  # from_account -> ordered ids
        self._hold_seq: int = 0
        self._ledger: list[LedgerEntry] = []
        self._requests: dict[str, IdempotencyRecord] = {}

    @property
    def base_currency(self) -> Currency:
        return self._base_currency

    @property
    def idempotency_ttl(self) -> timedelta:
        return self._idempotency_ttl

    @property
    def daily_limit_tz(self) -> tzinfo:
        return self._daily_limit_tz

    # ------------------------------------------------------------------
    # Accounts
    # ------------------------------------------------------------------

    def create_account(
        self,
        account_id: str,
        initial_balances: Mapping[Currency | str, Decimal] | None = None,
        *,
        daily_limit: Decimal | None = None,
    ) -> AccountSnapshot:
        """Create a new ACTIVE multi-currency account at version 0."""
        _check_id(account_id, "account_id")
        balances = {ccy: _CURRENCY_ZEROS[ccy] for ccy in Currency}
        if initial_balances is not None:
            if not isinstance(initial_balances, Mapping):
                raise ValidationError("initial_balances: expected a mapping of currency to Decimal")
            for raw_ccy, raw_amt in initial_balances.items():
                ccy = _check_currency(raw_ccy, "initial_balances currency")
                balances[ccy] = _check_decimal_amount(
                    raw_amt, ccy, f"initial_balances[{ccy.value}]", allow_zero=True
                )
        validated_limit: Decimal | None = None
        if daily_limit is not None:
            validated_limit = _check_decimal_amount(
                daily_limit, self._base_currency, "daily_limit", allow_zero=True
            )
        state = _Account(
            balances=MappingProxyType(balances),
            held=MappingProxyType({ccy: _CURRENCY_ZEROS[ccy] for ccy in Currency}),
            daily_limit=validated_limit,
            daily_usage=MappingProxyType({}),
            version=0,
            status=AccountStatus.ACTIVE,
        )
        with self._meta:
            if account_id in self._accounts:
                raise AccountAlreadyExistsError(f"account {account_id!r} already exists")
            self._accounts[account_id] = state
            self._account_locks[account_id] = _threading.Lock()
            self._active_holds[account_id] = {}
        return _account_snapshot(account_id, state)

    def get_account(self, account_id: str) -> AccountSnapshot:
        """Return an immutable snapshot of the specified account."""
        _check_id(account_id, "account_id")
        with self._meta:
            state = self._accounts.get(account_id)
        if state is None:
            raise AccountNotFoundError(f"unknown account {account_id!r}")
        return _account_snapshot(account_id, state)

    def set_account_status(
        self,
        account_id: str,
        status: AccountStatus | str,
        expected_version: int,
    ) -> AccountSnapshot:
        """Update an account's status with optimistic version checking."""
        _check_id(account_id, "account_id")
        _check_int(expected_version, "expected_version", 0)
        if not isinstance(status, str):
            raise ValidationError(f"unknown account status {status!r}")
        try:
            target_status = AccountStatus(status)
        except ValueError:
            raise ValidationError(f"unknown account status {status!r}") from None

        with self._account_locks_for((account_id,)):
            acct = self._state(account_id)
            self._check_version(acct, expected_version)
            if acct.status is AccountStatus.CLOSED:
                if target_status is AccountStatus.CLOSED:
                    return _account_snapshot(account_id, acct)
                raise AccountStatusError("a closed account cannot be reopened")
            if target_status is AccountStatus.CLOSED:
                if any(b != 0 for b in acct.balances.values()) or any(
                    h != 0 for h in acct.held.values()
                ):
                    raise AccountStatusError(
                        "only an account with zero balances and no active holds can be closed"
                    )
            if target_status is acct.status:
                return _account_snapshot(account_id, acct)
            new_state = _replace(acct, status=target_status, version=acct.version + 1)
            with self._meta:
                self._accounts[account_id] = new_state
            return _account_snapshot(account_id, new_state)

    def set_daily_limit(
        self,
        account_id: str,
        daily_limit: Decimal | None,
        expected_version: int,
    ) -> AccountSnapshot:
        """Configure or remove an account's daily outgoing limit (in base currency)."""
        _check_id(account_id, "account_id")
        _check_int(expected_version, "expected_version", 0)
        validated_limit: Decimal | None = None
        if daily_limit is not None:
            validated_limit = _check_decimal_amount(
                daily_limit, self._base_currency, "daily_limit", allow_zero=True
            )

        with self._account_locks_for((account_id,)):
            acct = self._state(account_id)
            self._check_version(acct, expected_version)
            if acct.status is AccountStatus.CLOSED:
                raise AccountStatusError("cannot modify daily limit of a closed account")
            if acct.daily_limit == validated_limit:
                return _account_snapshot(account_id, acct)
            new_state = _replace(acct, daily_limit=validated_limit, version=acct.version + 1)
            with self._meta:
                self._accounts[account_id] = new_state
            return _account_snapshot(account_id, new_state)

    def get_daily_usage(self, account_id: str, timestamp: datetime) -> Decimal:
        """Return an account's consumed daily limit (in base currency) for the day of timestamp."""
        _check_id(account_id, "account_id")
        ts_utc = _check_timestamp(timestamp, "timestamp")
        acct = self._state(account_id)
        return acct.daily_usage.get(
            self._calendar_day(ts_utc), _CURRENCY_ZEROS[self._base_currency]
        )

    # ------------------------------------------------------------------
    # Exchange rates
    # ------------------------------------------------------------------

    def set_exchange_rate(
        self,
        source_currency: Currency | str,
        target_currency: Currency | str,
        rate: Decimal,
        timestamp: datetime,
    ) -> ExchangeRateSnapshot:
        """Set the directed exchange rate from source_currency to target_currency."""
        src = _check_currency(source_currency, "source_currency")
        tgt = _check_currency(target_currency, "target_currency")
        if src is tgt:
            raise ValidationError("cannot set an exchange rate from a currency to itself")
        validated_rate = _check_rate(rate, "rate")
        ts_utc = _check_timestamp(timestamp, "timestamp")
        with self._meta:
            self._rates[(src, tgt)] = (validated_rate, ts_utc)
        return ExchangeRateSnapshot(src, tgt, validated_rate, ts_utc)

    def get_exchange_rate(
        self,
        source_currency: Currency | str,
        target_currency: Currency | str,
    ) -> ExchangeRateSnapshot:
        """Return the current directed exchange rate snapshot."""
        src = _check_currency(source_currency, "source_currency")
        tgt = _check_currency(target_currency, "target_currency")
        if src is tgt:
            return ExchangeRateSnapshot(src, tgt, Decimal("1"), None)
        with self._meta:
            pair = self._rates.get((src, tgt))
        if pair is None:
            raise ExchangeRateNotFoundError(
                f"no exchange rate configured for {src.value}->{tgt.value}"
            )
        rate, updated_at = pair
        return ExchangeRateSnapshot(src, tgt, rate, updated_at)

    # ------------------------------------------------------------------
    # Transfers
    # ------------------------------------------------------------------

    def execute_transfers(
        self,
        idempotency_key: str,
        transfers: list[dict] | tuple[dict, ...],
        expected_versions: dict[str, int],
        timestamp: datetime,
    ) -> BatchReceipt:
        """Atomically and idempotently execute an ordered batch of multi-currency transfers."""
        legs, expected, ts_utc = self._validate_transfer_request(
            idempotency_key, transfers, expected_versions, timestamp
        )
        fingerprint = ("execute_transfers", legs, tuple(sorted(expected.items())))
        base = self._base_currency
        base_zero = _CURRENCY_ZEROS[base]

        with self._key_lock(idempotency_key):
            replayed = self._check_idempotency(idempotency_key, fingerprint, ts_utc)
            if replayed is not None:
                return replayed  # type: ignore[return-value]

            with self._account_locks_for(expected):
                states = {aid: self._state(aid) for aid in sorted(expected)}
                for aid, acct in states.items():
                    self._check_version(acct, expected[aid])

                for leg in legs:
                    if AccountStatus.CLOSED in (
                        states[leg.from_account].status,
                        states[leg.to_account].status,
                    ):
                        raise AccountStatusError("a closed account cannot send or receive")
                    if states[leg.from_account].status is AccountStatus.FROZEN:
                        raise AccountStatusError(
                            f"account {leg.from_account!r} is frozen and cannot send"
                        )

                rates = self._rates_view()
                resolved: list[tuple[TransferLeg, Decimal, Decimal, Decimal | None]] = []
                for leg in legs:
                    rate, target_amount = self._resolve_conversion(
                        rates, leg.currency, leg.target_currency, leg.amount
                    )
                    base_equiv, _ = self._resolve_daily_limit_amount(
                        rates,
                        leg.currency,
                        leg.amount,
                        required=states[leg.from_account].daily_limit is not None,
                    )
                    resolved.append((leg, rate, target_amount, base_equiv))

                # Lazy expiration of every participant's due holds, inside the draft.
                draft = _Draft(states, base)
                expired = self._expire_due_in_draft(draft, states, ts_utc)

                for leg, _rate, target_amount, _b in resolved:
                    available = _decimal_sub(
                        draft.bal[leg.from_account][leg.currency],
                        draft.held[leg.from_account][leg.currency],
                        leg.currency,
                    )
                    if available < leg.amount:
                        raise InsufficientFundsError(
                            f"account {leg.from_account!r} has insufficient available "
                            f"{leg.currency.value}"
                        )
                    draft.bal[leg.from_account][leg.currency] = _decimal_sub(
                        draft.bal[leg.from_account][leg.currency], leg.amount, leg.currency
                    )
                    draft.bal[leg.to_account][leg.target_currency] = _decimal_add(
                        draft.bal[leg.to_account][leg.target_currency],
                        target_amount,
                        leg.target_currency,
                    )
                    with self._meta:  # MUTANT m8: live state mutated mid-validation
                        self._accounts.update(
                            {a: _replace(s, balances=MappingProxyType(dict(draft.bal[a])))
                             for a, s in states.items()})

                day = self._calendar_day(ts_utc)
                for leg, _rate, _t, base_equiv in resolved:
                    if base_equiv is None:
                        continue
                    _add_usage(draft.usage[leg.from_account], day, base_equiv, base)
                    limit = states[leg.from_account].daily_limit
                    if limit is not None and draft.usage[leg.from_account].get(
                        day, base_zero
                    ) > limit:
                        raise DailyLimitExceededError(
                            f"account {leg.from_account!r} would exceed daily limit "
                            f"{limit} {base.value}"
                        )

                # Precompute ledger balances-after by replaying legs on fresh copies.
                running = {aid: dict(s.balances) for aid, s in states.items()}
                specs = []
                for leg, rate, target_amount, _b in resolved:
                    running[leg.from_account][leg.currency] = _decimal_sub(
                        running[leg.from_account][leg.currency], leg.amount, leg.currency
                    )
                    running[leg.to_account][leg.target_currency] = _decimal_add(
                        running[leg.to_account][leg.target_currency],
                        target_amount,
                        leg.target_currency,
                    )
                    specs.append(
                        (
                            leg,
                            rate,
                            target_amount,
                            running[leg.from_account][leg.currency],
                            running[leg.to_account][leg.target_currency],
                        )
                    )
                new_states = draft.build(set(states))
                snapshots = tuple(_account_snapshot(aid, new_states[aid]) for aid in sorted(states))
                metadata = {"accounts": tuple(sorted(states)), "leg_count": len(legs)}

                # ---- commit (no validation below this line) ----
                with self._meta:
                    entries = []
                    for leg, rate, target_amount, from_after, to_after in specs:
                        entry = LedgerEntry(
                            number=len(self._ledger) + 1,
                            entry_type=LedgerEntryType.TRANSFER,
                            timestamp=ts_utc,
                            from_account=leg.from_account,
                            to_account=leg.to_account,
                            source_currency=leg.currency,
                            target_currency=leg.target_currency,
                            source_amount=leg.amount,
                            target_amount=target_amount,
                            exchange_rate=rate,
                            from_balance_after=from_after,
                            to_balance_after=to_after,
                            hold_id=None,
                        )
                        self._ledger.append(entry)
                        entries.append(entry)
                    receipt = BatchReceipt(
                        idempotency_key=idempotency_key,
                        replayed=False,
                        timestamp=ts_utc,
                        entries=tuple(entries),
                        accounts=snapshots,
                    )
                    self._publish_locked(new_states, expired)
                    self._store_idempotency_locked(
                        idempotency_key, "execute_transfers", fingerprint, ts_utc, receipt, metadata
                    )
                return receipt

    # ------------------------------------------------------------------
    # Holds / Reservations
    # ------------------------------------------------------------------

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
    ) -> HoldReceipt:
        """Reserve available funds and daily limit capacity with an explicit expiration."""
        _check_id(idempotency_key, "idempotency_key")
        _check_id(from_account, "from_account")
        _check_id(to_account, "to_account")
        if from_account == to_account:
            raise ValidationError("self-holds are not allowed")
        src_ccy = _check_currency(currency, "currency")
        tgt_ccy = src_ccy if target_currency is None else _check_currency(
            target_currency, "target_currency"
        )
        amt = _check_decimal_amount(amount, src_ccy, "amount", allow_zero=False)
        _check_int(expected_version, "expected_version", 0)
        ts_utc = _check_timestamp(timestamp, "timestamp")
        exp_utc = _check_timestamp(expires_at, "expires_at")
        base = self._base_currency
        base_zero = _CURRENCY_ZEROS[base]

        fingerprint = (
            "create_hold", from_account, to_account, amt, src_ccy, tgt_ccy,
            expected_version, exp_utc,
        )

        with self._key_lock(idempotency_key):
            # A matching active retry replays even if ts_utc >= exp_utc; a non-replay
            # request must satisfy exp_utc > ts_utc before any idempotency conflict.
            with self._meta:
                record = self._requests.get(idempotency_key)
            if record is not None:
                if ts_utc < record.created_at:
                    raise ValidationError(
                        f"timestamp {ts_utc.isoformat()} precedes original request timestamp "
                        f"{record.created_at.isoformat()} for idempotency key {idempotency_key!r}"
                    )
                if ts_utc < record.expires_at and record.request_fingerprint == fingerprint:
                    return _replace(record.result, replayed=True)  # type: ignore[return-value]
            if exp_utc <= ts_utc:
                raise ValidationError("expires_at must be strictly greater than timestamp")
            if record is not None and ts_utc < record.expires_at:
                raise IdempotencyConflictError(
                    f"idempotency key {idempotency_key!r} reused with a different request"
                )

            with self._account_locks_for((from_account, to_account)):
                sender = self._state(from_account)
                receiver = self._state(to_account)
                self._check_version(sender, expected_version)
                if sender.status is not AccountStatus.ACTIVE:
                    raise AccountStatusError(
                        f"account {from_account!r} must be ACTIVE to create a hold"
                    )
                if receiver.status is AccountStatus.CLOSED:
                    raise AccountStatusError("a closed account cannot receive a hold")

                rates = self._rates_view()
                rate, target_amount = self._resolve_conversion(rates, src_ccy, tgt_ccy, amt)
                base_equiv, dl_rate = self._resolve_daily_limit_amount(
                    rates, src_ccy, amt, required=sender.daily_limit is not None
                )
                daily_limit_amount = base_equiv if base_equiv is not None else base_zero

                draft = _Draft({from_account: sender}, base)
                expired = self._expire_due_in_draft(draft, {from_account: sender}, ts_utc)

                available = _decimal_sub(
                    draft.bal[from_account][src_ccy], draft.held[from_account][src_ccy], src_ccy
                )
                if available < amt:
                    raise InsufficientFundsError(
                        f"account {from_account!r} has insufficient available {src_ccy.value}"
                    )
                day = self._calendar_day(ts_utc)
                _add_usage(draft.usage[from_account], day, daily_limit_amount, base)
                if sender.daily_limit is not None and draft.usage[from_account].get(
                    day, base_zero
                ) > sender.daily_limit:
                    raise DailyLimitExceededError(
                        f"account {from_account!r} would exceed daily limit "
                        f"{sender.daily_limit} {base.value}"
                    )
                draft.held[from_account][src_ccy] = _decimal_add(
                    draft.held[from_account][src_ccy], amt, src_ccy
                )
                new_states = draft.build({from_account})
                account_snap = _account_snapshot(from_account, new_states[from_account])

                # ---- commit (no validation below this line) ----
                with self._meta:
                    self._hold_seq += 1
                    hold_id = f"H-{self._hold_seq}"
                    hold = _Hold(
                        sequence=self._hold_seq,
                        hold_id=hold_id,
                        from_account=from_account,
                        to_account=to_account,
                        source_currency=src_ccy,
                        target_currency=tgt_ccy,
                        source_amount=amt,
                        target_amount=target_amount,
                        exchange_rate=rate,
                        daily_limit_amount=daily_limit_amount,
                        daily_limit_currency=base,
                        daily_limit_day=day,
                        daily_limit_rate=dl_rate,
                        created_at=ts_utc,
                        expires_at=exp_utc,
                        remaining_amount=amt,
                        captured_amount=_CURRENCY_ZEROS[src_ccy],
                        released_amount=_CURRENCY_ZEROS[src_ccy],
                        captured_target_amount=_CURRENCY_ZEROS[tgt_ccy],
                        captured_daily_limit_amount=base_zero,
                        remaining_daily_limit_amount=daily_limit_amount,
                    )
                    receipt = HoldReceipt(
                        idempotency_key=idempotency_key,
                        replayed=False,
                        timestamp=ts_utc,
                        hold=_hold_snapshot(hold),
                        account=account_snap,
                    )
                    self._publish_locked(new_states, expired + [hold])
                    self._store_idempotency_locked(
                        idempotency_key,
                        "create_hold",
                        fingerprint,
                        ts_utc,
                        receipt,
                        {"hold_id": hold_id, "from_account": from_account, "to_account": to_account},
                    )
                return receipt

    def capture_hold(
        self,
        idempotency_key: str,
        hold_id: str,
        expected_versions: dict[str, int],
        timestamp: datetime,
        *,
        amount: Decimal | None = None,
    ) -> CaptureReceipt:
        """Settle all or part of an active hold using its snapshotted exchange rate."""
        _check_id(idempotency_key, "idempotency_key")
        _check_id(hold_id, "hold_id")
        if not isinstance(expected_versions, dict) or not expected_versions:
            raise ValidationError("expected_versions must be a non-empty dict")
        expected = {
            _check_id(aid, "expected_versions key"): _check_int(
                ver, f"expected_versions[{aid!r}]", 0
            )
            for aid, ver in expected_versions.items()
        }
        ts_utc = _check_timestamp(timestamp, "timestamp")
        raw_amount: Decimal | None = None
        if amount is not None:
            raw_amount = _check_positive_decimal_shape(amount, "amount")
        fp_amount = None if raw_amount is None else _canonical_decimal(raw_amount)
        fingerprint = ("capture_hold", hold_id, tuple(sorted(expected.items())), fp_amount)
        base = self._base_currency

        with self._key_lock(idempotency_key):
            # Precision depends only on the hold's immutable source currency; it is
            # validated before the idempotency lookup so an invalid amount can never
            # replay or conflict with a stored request.
            hold = self._hold_or_none(hold_id)
            if hold is not None and raw_amount is not None:
                _check_decimal_amount(raw_amount, hold.source_currency, "amount")
            replayed = self._check_idempotency(idempotency_key, fingerprint, ts_utc)
            if replayed is not None:
                return replayed  # type: ignore[return-value]
            if hold is None:
                raise HoldNotFoundError(f"unknown hold {hold_id!r}")
            if ts_utc < hold.created_at:
                raise ValidationError("capture timestamp cannot precede hold creation")
            if set(expected) != {hold.from_account, hold.to_account}:
                raise ValidationError(
                    "expected_versions must cover exactly the hold's from_account and to_account"
                )

            with self._account_locks_for((hold.from_account, hold.to_account)):
                hold = self._hold_or_none(hold_id)
                assert hold is not None
                validated_amount: Decimal | None = None
                if raw_amount is not None:
                    validated_amount = _check_decimal_amount(
                        raw_amount, hold.source_currency, "amount"
                    )
                if hold.status is HoldStatus.EXPIRED:
                    raise HoldExpiredError(f"hold {hold_id!r} has expired")
                if hold.status is not HoldStatus.ACTIVE:
                    raise HoldStateError(
                        f"hold {hold_id!r} is {hold.status.value} and cannot be captured"
                    )
                if _is_due(hold, ts_utc):
                    raise HoldExpiredError(
                        f"hold {hold_id!r} expired at {hold.expires_at.isoformat()}"
                    )

                cap_src = hold.remaining_amount if validated_amount is None else validated_amount
                if cap_src > hold.remaining_amount:
                    raise ValidationError(
                        f"capture amount {cap_src} exceeds remaining hold amount "
                        f"{hold.remaining_amount}"
                    )
                src_ccy, tgt_ccy = hold.source_currency, hold.target_currency
                new_captured = _decimal_add(hold.captured_amount, cap_src, src_ccy)
                new_remaining = _decimal_sub(hold.remaining_amount, cap_src, src_ccy)
                new_captured_tgt = _hold_settlement_value(hold, new_captured)
                cap_tgt = _decimal_sub(new_captured_tgt, hold.captured_target_amount, tgt_ccy)
                if cap_tgt <= 0:
                    raise ValidationError(
                        f"converted capture amount for {cap_src} {src_ccy.value} -> "
                        f"{tgt_ccy.value} at rate {hold.exchange_rate} rounds to zero"
                    )

                sender = self._state(hold.from_account)
                receiver = self._state(hold.to_account)
                self._check_version(sender, expected[hold.from_account])
                self._check_version(receiver, expected[hold.to_account])
                if sender.status is not AccountStatus.ACTIVE:
                    raise AccountStatusError(
                        f"account {hold.from_account!r} must be ACTIVE to capture a hold"
                    )
                if receiver.status is AccountStatus.CLOSED:
                    raise AccountStatusError("a closed account cannot receive a captured hold")

                states = {hold.from_account: sender, hold.to_account: receiver}
                draft = _Draft(states, base)
                expired = self._expire_due_in_draft(draft, states, ts_utc, skip=hold_id)

                # Daily-limit: the hold's contribution V(captured + remaining) is unchanged
                # by a capture; only the split between captured and reserved moves.
                contribution = _decimal_add(
                    hold.captured_daily_limit_amount, hold.remaining_daily_limit_amount, base
                )
                new_captured_dl = _hold_limit_value(hold, new_captured)
                new_remaining_dl = _decimal_sub(contribution, new_captured_dl, base)

                fa, ta = hold.from_account, hold.to_account
                draft.held[fa][src_ccy] = _decimal_sub(draft.held[fa][src_ccy], cap_src, src_ccy)
                draft.bal[fa][src_ccy] = _decimal_sub(draft.bal[fa][src_ccy], cap_src, src_ccy)
                draft.bal[ta][tgt_ccy] = _decimal_add(draft.bal[ta][tgt_ccy], cap_tgt, tgt_ccy)
                is_final = new_remaining == 0
                new_hold = _replace(
                    hold,
                    captured_amount=new_captured,
                    remaining_amount=new_remaining,
                    captured_target_amount=new_captured_tgt,
                    captured_daily_limit_amount=new_captured_dl,
                    remaining_daily_limit_amount=new_remaining_dl,
                    status=HoldStatus.CAPTURED if is_final else HoldStatus.ACTIVE,
                    resolved_at=ts_utc if is_final else None,
                )
                new_states = draft.build({fa, ta})
                participants = tuple(sorted((fa, ta)))
                snapshots = tuple(_account_snapshot(a, new_states[a]) for a in participants)
                from_after = new_states[fa].balances[src_ccy]
                to_after = new_states[ta].balances[tgt_ccy]
                hold_snap = _hold_snapshot(new_hold)

                # ---- commit (no validation below this line) ----
                with self._meta:
                    entry = LedgerEntry(
                        number=len(self._ledger) + 1,
                        entry_type=LedgerEntryType.HOLD_CAPTURE,
                        timestamp=ts_utc,
                        from_account=fa,
                        to_account=ta,
                        source_currency=src_ccy,
                        target_currency=tgt_ccy,
                        source_amount=cap_src,
                        target_amount=cap_tgt,
                        exchange_rate=hold.exchange_rate,
                        from_balance_after=from_after,
                        to_balance_after=to_after,
                        hold_id=hold_id,
                    )
                    self._ledger.append(entry)
                    receipt = CaptureReceipt(
                        idempotency_key=idempotency_key,
                        replayed=False,
                        timestamp=ts_utc,
                        hold=hold_snap,
                        entry=entry,
                        accounts=snapshots,
                    )
                    self._publish_locked(new_states, expired + [new_hold])
                    self._store_idempotency_locked(
                        idempotency_key,
                        "capture_hold",
                        fingerprint,
                        ts_utc,
                        receipt,
                        {"hold_id": hold_id, "accounts": participants, "amount": cap_src},
                    )
                return receipt

    def release_hold(
        self,
        idempotency_key: str,
        hold_id: str,
        expected_version: int,
        timestamp: datetime,
        *,
        amount: Decimal | None = None,
    ) -> HoldReceipt:
        """Release all or part of an active hold, restoring available balance and daily limit."""
        _check_id(idempotency_key, "idempotency_key")
        _check_id(hold_id, "hold_id")
        _check_int(expected_version, "expected_version", 0)
        ts_utc = _check_timestamp(timestamp, "timestamp")
        raw_amount: Decimal | None = None
        if amount is not None:
            raw_amount = _check_positive_decimal_shape(amount, "amount")
        fp_amount = None if raw_amount is None else _canonical_decimal(raw_amount)
        fingerprint = ("release_hold", hold_id, expected_version, fp_amount)
        base = self._base_currency

        with self._key_lock(idempotency_key):
            hold = self._hold_or_none(hold_id)
            if hold is not None and raw_amount is not None:
                _check_decimal_amount(raw_amount, hold.source_currency, "amount")
            replayed = self._check_idempotency(idempotency_key, fingerprint, ts_utc)
            if replayed is not None:
                return replayed  # type: ignore[return-value]
            if hold is None:
                raise HoldNotFoundError(f"unknown hold {hold_id!r}")
            if ts_utc < hold.created_at:
                raise ValidationError("release timestamp cannot precede hold creation")

            with self._account_locks_for((hold.from_account,)):
                hold = self._hold_or_none(hold_id)
                assert hold is not None
                validated_amount: Decimal | None = None
                if raw_amount is not None:
                    validated_amount = _check_decimal_amount(
                        raw_amount, hold.source_currency, "amount"
                    )
                if hold.status is HoldStatus.EXPIRED:
                    raise HoldExpiredError(f"hold {hold_id!r} has expired")
                if hold.status is not HoldStatus.ACTIVE:
                    raise HoldStateError(
                        f"hold {hold_id!r} is {hold.status.value} and cannot be released"
                    )
                if _is_due(hold, ts_utc):
                    raise HoldExpiredError(
                        f"hold {hold_id!r} expired at {hold.expires_at.isoformat()}"
                    )
                rel_src = hold.remaining_amount if validated_amount is None else validated_amount
                if rel_src > hold.remaining_amount:
                    raise ValidationError(
                        f"release amount {rel_src} exceeds remaining hold amount "
                        f"{hold.remaining_amount}"
                    )
                sender = self._state(hold.from_account)
                self._check_version(sender, expected_version)
                if sender.status is AccountStatus.CLOSED:
                    raise AccountStatusError("cannot release a hold on a closed account")

                fa, src_ccy = hold.from_account, hold.source_currency
                states = {fa: sender}
                draft = _Draft(states, base)
                expired = self._expire_due_in_draft(draft, states, ts_utc, skip=hold_id)

                new_released = _decimal_add(hold.released_amount, rel_src, src_ccy)
                new_remaining = _decimal_sub(hold.remaining_amount, rel_src, src_ccy)
                old_contribution = _decimal_add(
                    hold.captured_daily_limit_amount, hold.remaining_daily_limit_amount, base
                )
                new_contribution = _hold_limit_value(
                    hold, _decimal_add(hold.captured_amount, new_remaining, src_ccy)
                )
                refund_dl = _decimal_sub(old_contribution, new_contribution, base)
                new_remaining_dl = _decimal_sub(
                    new_contribution, hold.captured_daily_limit_amount, base
                )
                draft.held[fa][src_ccy] = _decimal_sub(draft.held[fa][src_ccy], rel_src, src_ccy)
                _refund_usage(draft.usage[fa], hold.daily_limit_day, refund_dl, base)
                is_final = new_remaining == 0
                new_hold = _replace(
                    hold,
                    released_amount=new_released,
                    remaining_amount=new_remaining,
                    remaining_daily_limit_amount=new_remaining_dl,
                    status=HoldStatus.RELEASED if is_final else HoldStatus.ACTIVE,
                    resolved_at=ts_utc if is_final else None,
                )
                new_states = draft.build({fa})
                receipt = HoldReceipt(
                    idempotency_key=idempotency_key,
                    replayed=False,
                    timestamp=ts_utc,
                    hold=_hold_snapshot(new_hold),
                    account=_account_snapshot(fa, new_states[fa]),
                )

                # ---- commit (no validation below this line) ----
                with self._meta:
                    self._publish_locked(new_states, expired + [new_hold])
                    self._store_idempotency_locked(
                        idempotency_key,
                        "release_hold",
                        fingerprint,
                        ts_utc,
                        receipt,
                        {"hold_id": hold_id, "from_account": fa, "amount": rel_src},
                    )
                return receipt

    def expire_holds(self, as_of: datetime) -> tuple[HoldSnapshot, ...]:
        """Expire all ACTIVE holds with expires_at <= as_of and restore remaining capacity."""
        as_of_utc = _check_timestamp(as_of, "as_of")
        with self._meta:
            candidates = {
                aid
                for aid, ids in self._active_holds.items()
                if any(_is_due(self._holds[hid], as_of_utc) for hid in ids)
            }
        if not candidates:
            return ()
        with self._account_locks_for(candidates):
            states = {aid: self._state(aid) for aid in sorted(candidates)}
            draft = _Draft(states, self._base_currency)
            expired = self._expire_due_in_draft(draft, states, as_of_utc)
            if not expired:
                return ()
            affected = {h.from_account for h in expired}
            new_states = {
                aid: s for aid, s in draft.build(affected).items() if aid in affected
            }
            with self._meta:
                self._publish_locked(new_states, expired)
            return tuple(_hold_snapshot(h) for h in expired)

    def get_hold(self, hold_id: str) -> HoldSnapshot:
        """Return an immutable snapshot of the specified hold."""
        _check_id(hold_id, "hold_id")
        hold = self._hold_or_none(hold_id)
        if hold is None:
            raise HoldNotFoundError(f"unknown hold {hold_id!r}")
        return _hold_snapshot(hold)

    def get_holds(
        self,
        account_id: str | None = None,
        status: HoldStatus | str | None = None,
    ) -> tuple[HoldSnapshot, ...]:
        """Return holds in creation order, optionally filtered by from_account and/or status."""
        if account_id is not None:
            _check_id(account_id, "account_id")
        target_status: HoldStatus | None = None
        if status is not None:
            if not isinstance(status, str):
                raise ValidationError(f"unknown hold status {status!r}")
            try:
                target_status = HoldStatus(status)
            except ValueError:
                raise ValidationError(f"unknown hold status {status!r}") from None
        with self._meta:
            if account_id is not None and account_id not in self._accounts:
                raise AccountNotFoundError(f"unknown account {account_id!r}")
            matches = [
                h
                for h in self._holds.values()
                if (account_id is None or h.from_account == account_id)
                and (target_status is None or h.status is target_status)
            ]
        matches.sort(key=lambda h: h.sequence)
        return tuple(_hold_snapshot(h) for h in matches)

    # ------------------------------------------------------------------
    # Ledger & Idempotency inspection
    # ------------------------------------------------------------------

    def get_ledger(self) -> tuple[LedgerEntry, ...]:
        """Return all committed ledger entries as an immutable tuple."""
        with self._meta:
            return tuple(self._ledger)

    def get_idempotency_record(self, idempotency_key: str) -> IdempotencyRecord | None:
        """Return the stored IdempotencyRecord for key, or None if not present."""
        _check_id(idempotency_key, "idempotency_key")
        with self._meta:
            return self._requests.get(idempotency_key)

    # ------------------------------------------------------------------
    # Internal helpers: locking, state access, publication
    # ------------------------------------------------------------------

    def _key_lock(self, key: str) -> _threading.Lock:
        with self._meta:
            lock = self._key_locks.get(key)
            if lock is None:
                lock = self._key_locks[key] = _threading.Lock()
        return lock

    @_contextmanager
    def _account_locks_for(self, account_ids: Iterable[str]) -> Iterator[None]:
        """Acquire the locks of the existing accounts among account_ids in ascending order."""
        ordered = sorted(set(account_ids))
        with self._meta:
            locks = [self._account_locks[a] for a in ordered if a in self._account_locks]
        with _ExitStack() as stack:
            for lock in locks:
                stack.enter_context(lock)
            yield

    def _state(self, account_id: str) -> _Account:
        with self._meta:
            state = self._accounts.get(account_id)
        if state is None:
            raise AccountNotFoundError(f"unknown account {account_id!r}")
        return state

    def _hold_or_none(self, hold_id: str) -> _Hold | None:
        with self._meta:
            return self._holds.get(hold_id)

    def _rates_view(self) -> dict[tuple[Currency, Currency], tuple[Decimal, datetime]]:
        with self._meta:
            return dict(self._rates)

    def _expire_due_in_draft(
        self,
        draft: _Draft,
        states: Mapping[str, _Account],
        as_of: datetime,
        *,
        skip: str | None = None,
    ) -> list[_Hold]:
        """Expire, inside the draft, every ACTIVE due hold whose from_account is in states.

        The caller holds the locks of all accounts in states, so these holds cannot change
        concurrently. Returned in ascending creation order.
        """
        with self._meta:
            due = [
                self._holds[hid]
                for aid in states
                for hid in self._active_holds.get(aid, ())
                if hid != skip and _is_due(self._holds[hid], as_of)
            ]
        due.sort(key=lambda h: h.sequence)
        return [draft.expire(h, as_of) for h in due]

    def _publish_locked(self, new_states: Mapping[str, _Account], holds: Iterable[_Hold]) -> None:
        """Swap prepared immutable records into place. Caller holds self._meta."""
        for aid, state in new_states.items():
            self._accounts[aid] = state
        for hold in holds:
            self._holds[hold.hold_id] = hold
            active = self._active_holds[hold.from_account]
            if hold.status is HoldStatus.ACTIVE:
                active[hold.hold_id] = None
            else:
                active.pop(hold.hold_id, None)

    def _store_idempotency_locked(
        self,
        key: str,
        operation: str,
        fingerprint: tuple,
        created_at: datetime,
        result: BatchReceipt | HoldReceipt | CaptureReceipt,
        metadata: dict[str, object],
    ) -> None:
        self._requests[key] = IdempotencyRecord(
            idempotency_key=key,
            operation=operation,
            request_fingerprint=fingerprint,
            created_at=created_at,
            expires_at=created_at + self._idempotency_ttl,
            result=result,
            metadata=MappingProxyType(dict(metadata)),
        )

    def _check_idempotency(
        self,
        key: str,
        fingerprint: tuple,
        ts_utc: datetime,
    ) -> BatchReceipt | HoldReceipt | CaptureReceipt | None:
        with self._meta:
            record = self._requests.get(key)
        if record is None:
            return None
        if ts_utc < record.created_at:
            raise ValidationError(
                f"timestamp {ts_utc.isoformat()} precedes original request timestamp "
                f"{record.created_at.isoformat()} for idempotency key {key!r}"
            )
        if ts_utc < record.expires_at:
            if record.request_fingerprint != fingerprint:
                raise IdempotencyConflictError(
                    f"idempotency key {key!r} reused with a different request"
                )
            return _replace(record.result, replayed=True)
        return None  # expired key: execute fresh

    # ------------------------------------------------------------------
    # Internal helpers: validation & valuation
    # ------------------------------------------------------------------

    @staticmethod
    def _validate_transfer_request(
        key: object,
        transfers: object,
        expected_versions: object,
        timestamp: object,
    ) -> tuple[tuple[TransferLeg, ...], dict[str, int], datetime]:
        _check_id(key, "idempotency_key")
        ts_utc = _check_timestamp(timestamp, "timestamp")
        if not isinstance(transfers, (list, tuple)) or not transfers:
            raise ValidationError("transfers must be a non-empty list or tuple")
        legs: list[TransferLeg] = []
        for i, raw in enumerate(transfers):
            if not isinstance(raw, dict):
                raise ValidationError(f"transfers[{i}]: expected a dict")
            keys = set(raw.keys())
            if keys not in (
                {"from", "to", "amount", "currency"},
                {"from", "to", "amount", "currency", "target_currency"},
            ):
                raise ValidationError(
                    f"transfers[{i}]: expected keys 'from', 'to', 'amount', 'currency' "
                    "(and optional 'target_currency')"
                )
            frm = _check_id(raw["from"], "from")
            to = _check_id(raw["to"], "to")
            if frm == to:
                raise ValidationError("self-transfers are not allowed")
            src_ccy = _check_currency(raw["currency"], "currency")
            tgt_ccy = (
                _check_currency(raw["target_currency"], "target_currency")
                if "target_currency" in raw
                else src_ccy
            )
            amt = _check_decimal_amount(raw["amount"], src_ccy, "amount", allow_zero=False)
            legs.append(TransferLeg(frm, to, amt, src_ccy, tgt_ccy))
        if not isinstance(expected_versions, dict):
            raise ValidationError("expected_versions must be a dict")
        participants = {a for leg in legs for a in (leg.from_account, leg.to_account)}
        if set(expected_versions.keys()) != participants:
            raise ValidationError(
                "expected_versions must cover exactly the participating accounts"
            )
        checked_versions = {
            aid: _check_int(ver, f"expected_versions[{aid!r}]", 0)
            for aid, ver in expected_versions.items()
        }
        return tuple(legs), checked_versions, ts_utc

    @staticmethod
    def _resolve_conversion(
        rates: Mapping[tuple[Currency, Currency], tuple[Decimal, datetime]],
        source_currency: Currency,
        target_currency: Currency,
        source_amount: Decimal,
    ) -> tuple[Decimal, Decimal]:
        if source_currency is target_currency:
            return Decimal("1"), source_amount
        pair = rates.get((source_currency, target_currency))
        if pair is None:
            raise ExchangeRateNotFoundError(
                f"no exchange rate configured for {source_currency.value}->{target_currency.value}"
            )
        rate = pair[0]
        target_amount = _convert_amount(source_amount, rate, target_currency)
        if target_amount <= 0:
            raise ValidationError(
                f"converted amount for {source_amount} {source_currency.value} -> "
                f"{target_currency.value} at rate {rate} rounds to zero"
            )
        return rate, target_amount

    def _resolve_daily_limit_amount(
        self,
        rates: Mapping[tuple[Currency, Currency], tuple[Decimal, datetime]],
        source_currency: Currency,
        source_amount: Decimal,
        *,
        required: bool,
    ) -> tuple[Decimal | None, Decimal | None]:
        if source_currency is self._base_currency:
            return source_amount, Decimal("1")
        pair = rates.get((source_currency, self._base_currency))
        if pair is None:
            if required:
                raise ExchangeRateNotFoundError(
                    f"no exchange rate configured for {source_currency.value}->"
                    f"{self._base_currency.value} (required for daily limit)"
                )
            return None, None
        rate = pair[0]
        base_amount = _convert_amount(source_amount, rate, self._base_currency)
        if required and base_amount <= 0:
            raise ValidationError(
                f"daily-limit valuation for {source_amount} {source_currency.value} -> "
                f"{self._base_currency.value} at rate {rate} rounds to zero"
            )
        return base_amount, rate

    def _calendar_day(self, ts_utc: datetime) -> date:
        return ts_utc.astimezone(self._daily_limit_tz).date()

    @staticmethod
    def _check_version(acct: _Account, expected: int) -> None:
        if acct.version != expected:
            raise VersionConflictError(
                f"expected version {expected}, account is at {acct.version}"
            )
