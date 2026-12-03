from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace as _replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_EVEN as _ROUND_HALF_EVEN, localcontext as _localcontext
from enum import Enum
import threading as _threading
from types import MappingProxyType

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
# Internal mutable records
# ---------------------------------------------------------------------------


@dataclass
class _Account:
    balances: dict[Currency, Decimal]
    held: dict[Currency, Decimal]
    daily_limit: Decimal | None = None
    daily_usage: dict[date, Decimal] | None = None
    version: int = 0
    status: AccountStatus = AccountStatus.ACTIVE

    def __post_init__(self) -> None:
        if self.daily_usage is None:
            self.daily_usage = {}

    def available_balance(self, currency: Currency) -> Decimal:
        return _decimal_sub(self.balances[currency], self.held[currency], currency)


@dataclass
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


def _check_positive_decimal_shape(value: object, field: str) -> Decimal:
    """Validate that value is a finite positive Decimal within supported magnitude bounds."""
    if not isinstance(value, Decimal) or not value.is_finite():
        raise ValidationError(f"{field}: expected a finite Decimal")
    if value <= 0:
        raise ValidationError(f"{field}: expected a Decimal > 0")
    if value.adjusted() >= _MAX_AMOUNT_EXPONENT:
        raise ValidationError(
            f"{field}: magnitude exceeds maximum supported value (< 10^{_MAX_AMOUNT_EXPONENT})"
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
    if value.adjusted() < -prec:
        raise ValidationError(
            f"{field}: exceeds precision of {prec} decimal places for {currency.value}"
        )
    tup = value.as_tuple()
    exp = tup.exponent
    assert isinstance(exp, int)
    candidate = value
    if exp < -prec:
        excess = -prec - exp
        if excess >= len(tup.digits) or any(d != 0 for d in tup.digits[-excess:]):
            raise ValidationError(
                f"{field}: exceeds precision of {prec} decimal places for {currency.value}"
            )
        candidate = Decimal((tup.sign, tup.digits[:-excess], -prec))
    with _localcontext() as ctx:
        ctx.prec = _CALC_PREC
        return candidate.quantize(quant, rounding=_ROUND_HALF_EVEN)


def _check_rate(value: object, field: str) -> Decimal:
    if not isinstance(value, Decimal) or not value.is_finite() or value <= 0:
        raise ValidationError(f"{field}: expected a finite positive Decimal")
    adj = value.adjusted()
    if adj >= _MAX_RATE_EXPONENT or adj < -_MAX_RATE_EXPONENT:
        raise ValidationError(
            f"{field}: exchange rate magnitude must satisfy "
            f"10^-{_MAX_RATE_EXPONENT} <= rate < 10^{_MAX_RATE_EXPONENT}"
        )
    digits = value.as_tuple().digits
    end = len(digits)
    while end > 0 and digits[end - 1] == 0:
        end -= 1
    if end > _MAX_RATE_DIGITS:
        raise ValidationError(
            f"{field}: exchange rate exceeds maximum of {_MAX_RATE_DIGITS} significant digits"
        )
    return value


def _normalize_decimal_for_fingerprint(value: Decimal) -> Decimal:
    """Return a canonical Decimal value for fingerprinting independent of trailing zeros."""
    with _localcontext() as ctx:
        ctx.prec = _CALC_PREC
        return value.normalize()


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
# WalletEngine
# ---------------------------------------------------------------------------


class WalletEngine:
    """Thread-safe, deterministic, multi-currency in-memory wallet engine."""

    def __init__(
        self,
        *,
        base_currency: Currency | str = Currency.USD,
        idempotency_ttl: timedelta = timedelta(hours=24),
        daily_limit_tz: timezone = timezone.utc,
    ) -> None:
        self._base_currency = _check_currency(base_currency, "base_currency")
        if not isinstance(idempotency_ttl, timedelta) or idempotency_ttl <= timedelta(0):
            raise ValidationError("idempotency_ttl: expected a positive timedelta")
        if not isinstance(daily_limit_tz, timezone):
            raise ValidationError("daily_limit_tz: expected a datetime.timezone instance")
        self._idempotency_ttl = idempotency_ttl
        self._daily_limit_tz = daily_limit_tz

        self._lock = _threading.RLock()
        self._accounts: dict[str, _Account] = {}
        self._rates: dict[tuple[Currency, Currency], tuple[Decimal, datetime]] = {}
        self._holds: dict[str, _Hold] = {}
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
    def daily_limit_tz(self) -> timezone:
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
                amt = _check_decimal_amount(
                    raw_amt, ccy, f"initial_balances[{ccy.value}]", allow_zero=True
                )
                balances[ccy] = amt
        validated_limit: Decimal | None = None
        if daily_limit is not None:
            validated_limit = _check_decimal_amount(
                daily_limit, self._base_currency, "daily_limit", allow_zero=True
            )

        with self._lock:
            if account_id in self._accounts:
                raise AccountAlreadyExistsError(f"account {account_id!r} already exists")
            held = {ccy: _CURRENCY_ZEROS[ccy] for ccy in Currency}
            self._accounts[account_id] = _Account(
                balances=balances,
                held=held,
                daily_limit=validated_limit,
            )
            return self._snapshot(account_id)

    def get_account(self, account_id: str) -> AccountSnapshot:
        """Return an immutable snapshot of the specified account."""
        _check_id(account_id, "account_id")
        with self._lock:
            return self._snapshot(account_id)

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

        with self._lock:
            acct = self._require(account_id)
            self._check_version(acct, expected_version)
            if acct.status is AccountStatus.CLOSED:
                if target_status is AccountStatus.CLOSED:
                    return self._snapshot(account_id)
                raise AccountStatusError("a closed account cannot be reopened")
            if target_status is AccountStatus.CLOSED:
                if any(b != 0 for b in acct.balances.values()) or any(
                    h != 0 for h in acct.held.values()
                ):
                    raise AccountStatusError(
                        "only an account with zero balances and no active holds can be closed"
                    )
            if target_status is acct.status:
                return self._snapshot(account_id)
            acct.status = target_status
            acct.version += 1
            return self._snapshot(account_id)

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

        with self._lock:
            acct = self._require(account_id)
            self._check_version(acct, expected_version)
            if acct.status is AccountStatus.CLOSED:
                raise AccountStatusError("cannot modify daily limit of a closed account")
            if acct.daily_limit == validated_limit:
                return self._snapshot(account_id)
            acct.daily_limit = validated_limit
            acct.version += 1
            return self._snapshot(account_id)

    def get_daily_usage(self, account_id: str, timestamp: datetime) -> Decimal:
        """Return an account's consumed daily limit (in base currency) for the day of timestamp."""
        _check_id(account_id, "account_id")
        ts_utc = _check_timestamp(timestamp, "timestamp")
        with self._lock:
            acct = self._require(account_id)
            day = self._calendar_day(ts_utc)
            return acct.daily_usage.get(day, _CURRENCY_ZEROS[self._base_currency])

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

        with self._lock:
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
        with self._lock:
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

        with self._lock:
            replayed = self._check_idempotency(idempotency_key, fingerprint, ts_utc)
            if replayed is not None:
                return replayed  # type: ignore[return-value]

            # Phase 3: Existence
            accounts = {aid: self._require(aid) for aid in expected}

            # Phase 4: Versions
            for aid, acct in accounts.items():
                self._check_version(acct, expected[aid])

            # Phase 5: Status
            for leg in legs:
                if AccountStatus.CLOSED in (
                    accounts[leg.from_account].status,
                    accounts[leg.to_account].status,
                ):
                    raise AccountStatusError("a closed account cannot send or receive")
                if accounts[leg.from_account].status is AccountStatus.FROZEN:
                    raise AccountStatusError(
                        f"account {leg.from_account!r} is frozen and cannot send"
                    )

            # Phase 6: Exchange rates & conversions
            resolved_legs: list[tuple[TransferLeg, Decimal, Decimal, Decimal | None]] = []
            for leg in legs:
                rate, target_amount = self._resolve_conversion(
                    leg.currency, leg.target_currency, leg.amount
                )
                sender = accounts[leg.from_account]
                base_equiv, _dl_rate = self._resolve_daily_limit_amount(
                    leg.currency, leg.amount, required=sender.daily_limit is not None
                )
                resolved_legs.append((leg, rate, target_amount, base_equiv))

            # Phase 7a: Simulate available balances (respecting active holds) & balance bounds
            scratch_avail: dict[str, dict[Currency, Decimal]] = {
                aid: {ccy: acct.available_balance(ccy) for ccy in Currency}
                for aid, acct in accounts.items()
            }
            scratch_bal: dict[str, dict[Currency, Decimal]] = {
                aid: {ccy: acct.balances[ccy] for ccy in Currency}
                for aid, acct in accounts.items()
            }
            for leg, _rate, target_amount, _base_equiv in resolved_legs:
                new_from = _decimal_sub(
                    scratch_avail[leg.from_account][leg.currency], leg.amount, leg.currency
                )
                if new_from < 0:
                    raise InsufficientFundsError(
                        f"account {leg.from_account!r} has insufficient available {leg.currency.value}"
                    )
                scratch_avail[leg.from_account][leg.currency] = new_from
                scratch_avail[leg.to_account][leg.target_currency] = _decimal_add(
                    scratch_avail[leg.to_account][leg.target_currency],
                    target_amount,
                    leg.target_currency,
                )
                scratch_bal[leg.from_account][leg.currency] = _decimal_sub(
                    scratch_bal[leg.from_account][leg.currency], leg.amount, leg.currency
                )
                scratch_bal[leg.to_account][leg.target_currency] = _decimal_add(
                    scratch_bal[leg.to_account][leg.target_currency],
                    target_amount,
                    leg.target_currency,
                )

            # Phase 7b: Simulate daily spending limits
            day = self._calendar_day(ts_utc)
            base_zero = _CURRENCY_ZEROS[self._base_currency]
            scratch_usage: dict[str, Decimal] = {
                aid: acct.daily_usage.get(day, base_zero) for aid, acct in accounts.items()
            }
            for leg, _rate, _target_amount, base_equiv in resolved_legs:
                sender = accounts[leg.from_account]
                if base_equiv is not None:
                    scratch_usage[leg.from_account] = _decimal_add(
                        scratch_usage[leg.from_account], base_equiv, self._base_currency
                    )
                    if (
                        sender.daily_limit is not None
                        and scratch_usage[leg.from_account] > sender.daily_limit
                    ):
                        raise DailyLimitExceededError(
                            f"account {leg.from_account!r} would exceed daily limit "
                            f"{sender.daily_limit} {self._base_currency.value}"
                        )

            # Phase 8: Single atomic commit
            entries: list[LedgerEntry] = []
            for leg, rate, target_amount, base_equiv in resolved_legs:
                debit = accounts[leg.from_account]
                credit = accounts[leg.to_account]
                debit.balances[leg.currency] = _decimal_sub(
                    debit.balances[leg.currency], leg.amount, leg.currency
                )
                credit.balances[leg.target_currency] = _decimal_add(
                    credit.balances[leg.target_currency], target_amount, leg.target_currency
                )
                if base_equiv is not None:
                    prev_used = debit.daily_usage.get(day, base_zero)
                    debit.daily_usage[day] = _decimal_add(
                        prev_used, base_equiv, self._base_currency
                    )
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
                    from_balance_after=debit.balances[leg.currency],
                    to_balance_after=credit.balances[leg.target_currency],
                    hold_id=None,
                )
                entries.append(entry)
                self._ledger.append(entry)

            for acct in accounts.values():
                acct.version += 1

            receipt = BatchReceipt(
                idempotency_key=idempotency_key,
                replayed=False,
                timestamp=ts_utc,
                entries=tuple(entries),
                accounts=tuple(self._snapshot(aid) for aid in sorted(accounts)),
            )
            self._store_idempotency(
                idempotency_key=idempotency_key,
                operation="execute_transfers",
                fingerprint=fingerprint,
                created_at=ts_utc,
                result=receipt,
                metadata={
                    "accounts": tuple(sorted(accounts)),
                    "leg_count": len(legs),
                },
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

        fingerprint = (
            "create_hold",
            from_account,
            to_account,
            amt,
            src_ccy,
            tgt_ccy,
            expected_version,
            exp_utc,
        )

        with self._lock:
            # Matching active idempotent retries must replay even if ts_utc >= exp_utc
            # (when hold_ttl < idempotency_ttl). Non-replay requests must still satisfy
            # exp_utc > ts_utc before any idempotency conflict is raised.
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

            # Existence
            sender = self._require(from_account)
            receiver = self._require(to_account)

            # Version
            self._check_version(sender, expected_version)

            # Status
            if sender.status is not AccountStatus.ACTIVE:
                raise AccountStatusError(
                    f"account {from_account!r} must be ACTIVE to create a hold"
                )
            if receiver.status is AccountStatus.CLOSED:
                raise AccountStatusError("a closed account cannot receive a hold")

            # Exchange rates & snapshots
            rate, target_amount = self._resolve_conversion(src_ccy, tgt_ccy, amt)
            base_equiv, dl_rate = self._resolve_daily_limit_amount(
                src_ccy, amt, required=sender.daily_limit is not None
            )
            base_zero = _CURRENCY_ZEROS[self._base_currency]
            daily_limit_amount = base_equiv if base_equiv is not None else base_zero

            # Available balance check
            if sender.available_balance(src_ccy) < amt:
                raise InsufficientFundsError(
                    f"account {from_account!r} has insufficient available {src_ccy.value}"
                )

            # Daily limit check
            day = self._calendar_day(ts_utc)
            used_today = sender.daily_usage.get(day, base_zero)
            new_used = _decimal_add(used_today, daily_limit_amount, self._base_currency)
            if sender.daily_limit is not None and new_used > sender.daily_limit:
                raise DailyLimitExceededError(
                    f"account {from_account!r} would exceed daily limit "
                    f"{sender.daily_limit} {self._base_currency.value}"
                )

            # Commit
            self._hold_seq += 1
            hold_id = f"H-{self._hold_seq}"
            src_zero = _CURRENCY_ZEROS[src_ccy]
            tgt_zero = _CURRENCY_ZEROS[tgt_ccy]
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
                daily_limit_currency=self._base_currency,
                daily_limit_day=day,
                daily_limit_rate=dl_rate,
                created_at=ts_utc,
                expires_at=exp_utc,
                remaining_amount=amt,
                captured_amount=src_zero,
                released_amount=src_zero,
                captured_target_amount=tgt_zero,
                captured_daily_limit_amount=base_zero,
                remaining_daily_limit_amount=daily_limit_amount,
                status=HoldStatus.ACTIVE,
                resolved_at=None,
            )
            self._holds[hold_id] = hold
            sender.held[src_ccy] = _decimal_add(sender.held[src_ccy], amt, src_ccy)
            if daily_limit_amount != 0:
                sender.daily_usage[day] = new_used
            sender.version += 1

            receipt = HoldReceipt(
                idempotency_key=idempotency_key,
                replayed=False,
                timestamp=ts_utc,
                hold=self._hold_snapshot(hold),
                account=self._snapshot(from_account),
            )
            self._store_idempotency(
                idempotency_key=idempotency_key,
                operation="create_hold",
                fingerprint=fingerprint,
                created_at=ts_utc,
                result=receipt,
                metadata={
                    "hold_id": hold_id,
                    "from_account": from_account,
                    "to_account": to_account,
                },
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

        fp_amount = None if raw_amount is None else _normalize_decimal_for_fingerprint(raw_amount)
        fingerprint = ("capture_hold", hold_id, tuple(sorted(expected.items())), fp_amount)

        with self._lock:
            replayed = self._check_idempotency(idempotency_key, fingerprint, ts_utc)
            if replayed is not None:
                return replayed  # type: ignore[return-value]

            hold = self._require_hold(hold_id)
            if ts_utc < hold.created_at:
                raise ValidationError("capture timestamp cannot precede hold creation")
            if set(expected) != {hold.from_account, hold.to_account}:
                raise ValidationError(
                    "expected_versions must cover exactly the hold's from_account and to_account"
                )
            validated_amount: Decimal | None = None
            if raw_amount is not None:
                validated_amount = _check_decimal_amount(
                    raw_amount, hold.source_currency, "amount", allow_zero=False
                )

            if hold.status is HoldStatus.EXPIRED:
                raise HoldExpiredError(f"hold {hold_id!r} has expired")
            if hold.status is not HoldStatus.ACTIVE:
                raise HoldStateError(
                    f"hold {hold_id!r} is {hold.status.value} and cannot be captured"
                )
            if ts_utc >= hold.expires_at:
                raise HoldExpiredError(f"hold {hold_id!r} expired at {hold.expires_at.isoformat()}")

            cap_src = hold.remaining_amount if validated_amount is None else validated_amount
            if cap_src > hold.remaining_amount:
                raise ValidationError(
                    f"capture amount {cap_src} exceeds remaining hold amount {hold.remaining_amount}"
                )

            if hold.source_currency is hold.target_currency:
                cap_tgt = cap_src
            elif cap_src == hold.source_amount:
                cap_tgt = hold.target_amount
            else:
                cap_tgt = _convert_amount(cap_src, hold.exchange_rate, hold.target_currency)
                if cap_tgt <= 0:
                    raise ValidationError(
                        f"converted capture amount for {cap_src} {hold.source_currency.value} -> "
                        f"{hold.target_currency.value} at rate {hold.exchange_rate} rounds to zero"
                    )

            sender = self._require(hold.from_account)
            receiver = self._require(hold.to_account)
            self._check_version(sender, expected[hold.from_account])
            self._check_version(receiver, expected[hold.to_account])

            if sender.status is not AccountStatus.ACTIVE:
                raise AccountStatusError(
                    f"account {hold.from_account!r} must be ACTIVE to capture a hold"
                )
            if receiver.status is AccountStatus.CLOSED:
                raise AccountStatusError("a closed account cannot receive a captured hold")

            # Pre-check receiver balance bound before any state mutation
            new_receiver_bal = _decimal_add(
                receiver.balances[hold.target_currency], cap_tgt, hold.target_currency
            )

            is_final = cap_src == hold.remaining_amount
            base_zero = _CURRENCY_ZEROS[self._base_currency]
            if hold.remaining_daily_limit_amount == 0:
                cap_dl = base_zero
            elif is_final:
                cap_dl = hold.remaining_daily_limit_amount
            else:
                assert hold.daily_limit_rate is not None
                prop_dl = _convert_amount(cap_src, hold.daily_limit_rate, self._base_currency)
                cap_dl = min(prop_dl, hold.remaining_daily_limit_amount)

            # MUTANT: double-count daily limit on capture
            cap_day = self._calendar_day(ts_utc)
            cap_used = _decimal_add(
                sender.daily_usage.get(cap_day, base_zero),
                cap_dl,
                self._base_currency,
            )
            if sender.daily_limit is not None and cap_used > sender.daily_limit:
                raise DailyLimitExceededError("daily limit exceeded on capture")
            if cap_dl != 0:
                sender.daily_usage[cap_day] = cap_used
            # Commit atomically
            hold.captured_amount = _decimal_add(
                hold.captured_amount, cap_src, hold.source_currency
            )
            hold.remaining_amount = _decimal_sub(
                hold.remaining_amount, cap_src, hold.source_currency
            )
            hold.captured_target_amount = _decimal_add(
                hold.captured_target_amount, cap_tgt, hold.target_currency
            )
            hold.captured_daily_limit_amount = _decimal_add(
                hold.captured_daily_limit_amount, cap_dl, self._base_currency
            )
            hold.remaining_daily_limit_amount = _decimal_sub(
                hold.remaining_daily_limit_amount, cap_dl, self._base_currency
            )
            if is_final:
                hold.status = HoldStatus.CAPTURED
                hold.resolved_at = ts_utc

            sender.held[hold.source_currency] = _decimal_sub(
                sender.held[hold.source_currency], cap_src, hold.source_currency
            )
            sender.balances[hold.source_currency] = _decimal_sub(
                sender.balances[hold.source_currency], cap_src, hold.source_currency
            )
            receiver.balances[hold.target_currency] = new_receiver_bal

            entry = LedgerEntry(
                number=len(self._ledger) + 1,
                entry_type=LedgerEntryType.HOLD_CAPTURE,
                timestamp=ts_utc,
                from_account=hold.from_account,
                to_account=hold.to_account,
                source_currency=hold.source_currency,
                target_currency=hold.target_currency,
                source_amount=cap_src,
                target_amount=cap_tgt,
                exchange_rate=hold.exchange_rate,
                from_balance_after=sender.balances[hold.source_currency],
                to_balance_after=receiver.balances[hold.target_currency],
                hold_id=hold.hold_id,
            )
            self._ledger.append(entry)

            sender.version += 1
            receiver.version += 1

            participants = sorted((hold.from_account, hold.to_account))
            receipt = CaptureReceipt(
                idempotency_key=idempotency_key,
                replayed=False,
                timestamp=ts_utc,
                hold=self._hold_snapshot(hold),
                entry=entry,
                accounts=tuple(self._snapshot(aid) for aid in participants),
            )
            self._store_idempotency(
                idempotency_key=idempotency_key,
                operation="capture_hold",
                fingerprint=fingerprint,
                created_at=ts_utc,
                result=receipt,
                metadata={
                    "hold_id": hold.hold_id,
                    "accounts": tuple(participants),
                    "amount": cap_src,
                },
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

        fp_amount = None if raw_amount is None else _normalize_decimal_for_fingerprint(raw_amount)
        fingerprint = ("release_hold", hold_id, expected_version, fp_amount)

        with self._lock:
            replayed = self._check_idempotency(idempotency_key, fingerprint, ts_utc)
            if replayed is not None:
                return replayed  # type: ignore[return-value]

            hold = self._require_hold(hold_id)
            if ts_utc < hold.created_at:
                raise ValidationError("release timestamp cannot precede hold creation")
            validated_amount: Decimal | None = None
            if raw_amount is not None:
                validated_amount = _check_decimal_amount(
                    raw_amount, hold.source_currency, "amount", allow_zero=False
                )

            if hold.status is HoldStatus.EXPIRED:
                raise HoldExpiredError(f"hold {hold_id!r} has expired")
            if hold.status is not HoldStatus.ACTIVE:
                raise HoldStateError(
                    f"hold {hold_id!r} is {hold.status.value} and cannot be released"
                )
            if ts_utc >= hold.expires_at:
                raise HoldExpiredError(f"hold {hold_id!r} expired at {hold.expires_at.isoformat()}")

            rel_src = hold.remaining_amount if validated_amount is None else validated_amount
            if rel_src > hold.remaining_amount:
                raise ValidationError(
                    f"release amount {rel_src} exceeds remaining hold amount {hold.remaining_amount}"
                )

            sender = self._require(hold.from_account)
            self._check_version(sender, expected_version)
            if sender.status is AccountStatus.CLOSED:
                raise AccountStatusError("cannot release a hold on a closed account")

            is_final = rel_src == hold.remaining_amount
            base_zero = _CURRENCY_ZEROS[self._base_currency]
            if hold.remaining_daily_limit_amount == 0:
                refund_dl = base_zero
            elif is_final:
                refund_dl = hold.remaining_daily_limit_amount
            else:
                assert hold.daily_limit_rate is not None
                prop_dl = _convert_amount(rel_src, hold.daily_limit_rate, self._base_currency)
                refund_dl = min(prop_dl, hold.remaining_daily_limit_amount)

            # Commit atomically
            hold.released_amount = _decimal_add(
                hold.released_amount, rel_src, hold.source_currency
            )
            hold.remaining_amount = _decimal_sub(
                hold.remaining_amount, rel_src, hold.source_currency
            )
            hold.remaining_daily_limit_amount = _decimal_sub(
                hold.remaining_daily_limit_amount, refund_dl, self._base_currency
            )
            if is_final:
                hold.status = HoldStatus.RELEASED
                hold.resolved_at = ts_utc

            sender.held[hold.source_currency] = _decimal_sub(
                sender.held[hold.source_currency], rel_src, hold.source_currency
            )
            self._refund_daily_limit(sender, hold.daily_limit_day, refund_dl)
            sender.version += 1

            receipt = HoldReceipt(
                idempotency_key=idempotency_key,
                replayed=False,
                timestamp=ts_utc,
                hold=self._hold_snapshot(hold),
                account=self._snapshot(hold.from_account),
            )
            self._store_idempotency(
                idempotency_key=idempotency_key,
                operation="release_hold",
                fingerprint=fingerprint,
                created_at=ts_utc,
                result=receipt,
                metadata={
                    "hold_id": hold.hold_id,
                    "from_account": hold.from_account,
                    "amount": rel_src,
                },
            )
            return receipt

    def expire_holds(self, as_of: datetime) -> tuple[HoldSnapshot, ...]:
        """Expire all ACTIVE holds with expires_at <= as_of and restore remaining capacity."""
        as_of_utc = _check_timestamp(as_of, "as_of")

        with self._lock:
            due = [
                h
                for h in self._holds.values()
                if h.status is HoldStatus.ACTIVE and h.expires_at <= as_of_utc
            ]
            due.sort(key=lambda h: h.sequence)
            affected_accounts: set[str] = set()
            base_zero = _CURRENCY_ZEROS[self._base_currency]
            for hold in due:
                rem_src = hold.remaining_amount
                rem_dl = hold.remaining_daily_limit_amount
                hold.status = HoldStatus.EXPIRED
                hold.resolved_at = as_of_utc
                hold.remaining_amount = _CURRENCY_ZEROS[hold.source_currency]
                hold.remaining_daily_limit_amount = base_zero
                sender = self._accounts[hold.from_account]
                sender.held[hold.source_currency] = _decimal_sub(
                    sender.held[hold.source_currency], rem_src, hold.source_currency
                )
                self._refund_daily_limit(sender, hold.daily_limit_day, rem_dl)
                affected_accounts.add(hold.from_account)
            for aid in affected_accounts:
                self._accounts[aid].version += 1
            return tuple(self._hold_snapshot(h) for h in due)

    def get_hold(self, hold_id: str) -> HoldSnapshot:
        """Return an immutable snapshot of the specified hold."""
        _check_id(hold_id, "hold_id")
        with self._lock:
            return self._hold_snapshot(self._require_hold(hold_id))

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

        with self._lock:
            if account_id is not None:
                self._require(account_id)
            matches = [
                h
                for h in self._holds.values()
                if (account_id is None or h.from_account == account_id)
                and (target_status is None or h.status is target_status)
            ]
            matches.sort(key=lambda h: h.sequence)
            return tuple(self._hold_snapshot(h) for h in matches)

    # ------------------------------------------------------------------
    # Ledger & Idempotency inspection
    # ------------------------------------------------------------------

    def get_ledger(self) -> tuple[LedgerEntry, ...]:
        """Return all committed ledger entries as an immutable tuple."""
        with self._lock:
            return tuple(self._ledger)

    def get_idempotency_record(self, idempotency_key: str) -> IdempotencyRecord | None:
        """Return the stored IdempotencyRecord for key, or None if not present."""
        _check_id(idempotency_key, "idempotency_key")
        with self._lock:
            return self._requests.get(idempotency_key)

    # ------------------------------------------------------------------
    # Internal helpers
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

    def _check_idempotency(
        self,
        key: str,
        fingerprint: tuple,
        ts_utc: datetime,
    ) -> BatchReceipt | HoldReceipt | CaptureReceipt | None:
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
        # Expired key: ignore old record and allow fresh execution
        return None

    def _store_idempotency(
        self,
        *,
        idempotency_key: str,
        operation: str,
        fingerprint: tuple,
        created_at: datetime,
        result: BatchReceipt | HoldReceipt | CaptureReceipt,
        metadata: dict[str, object],
    ) -> None:
        self._requests[idempotency_key] = IdempotencyRecord(
            idempotency_key=idempotency_key,
            operation=operation,
            request_fingerprint=fingerprint,
            created_at=created_at,
            expires_at=created_at + self._idempotency_ttl,
            result=result,
            metadata=MappingProxyType(dict(metadata)),
        )

    def _resolve_conversion(
        self,
        source_currency: Currency,
        target_currency: Currency,
        source_amount: Decimal,
    ) -> tuple[Decimal, Decimal]:
        if source_currency is target_currency:
            return Decimal("1"), source_amount
        pair = self._rates.get((source_currency, target_currency))
        if pair is None:
            raise ExchangeRateNotFoundError(
                f"no exchange rate configured for {source_currency.value}->{target_currency.value}"
            )
        rate, _updated = pair
        target_amount = _convert_amount(source_amount, rate, target_currency)
        if target_amount <= 0:
            raise ValidationError(
                f"converted amount for {source_amount} {source_currency.value} -> "
                f"{target_currency.value} at rate {rate} rounds to zero"
            )
        return rate, target_amount

    def _resolve_daily_limit_amount(
        self,
        source_currency: Currency,
        source_amount: Decimal,
        *,
        required: bool,
    ) -> tuple[Decimal | None, Decimal | None]:
        if source_currency is self._base_currency:
            return source_amount, Decimal("1")
        pair = self._rates.get((source_currency, self._base_currency))
        if pair is None:
            if required:
                raise ExchangeRateNotFoundError(
                    f"no exchange rate configured for "
                    f"{source_currency.value}->{self._base_currency.value} (required for daily limit)"
                )
            return None, None
        rate, _updated = pair
        base_amount = _convert_amount(source_amount, rate, self._base_currency)
        if required and base_amount <= 0:
            raise ValidationError(
                f"daily-limit valuation for {source_amount} {source_currency.value} -> "
                f"{self._base_currency.value} at rate {rate} rounds to zero"
            )
        return base_amount, rate

    def _refund_daily_limit(self, acct: _Account, day: date, amount: Decimal) -> None:
        if amount == 0:
            return
        base_zero = _CURRENCY_ZEROS[self._base_currency]
        prev = acct.daily_usage.get(day, base_zero)
        updated = _decimal_sub(prev, amount, self._base_currency)
        if updated == 0:
            acct.daily_usage.pop(day, None)
        else:
            acct.daily_usage[day] = updated

    def _calendar_day(self, ts_utc: datetime) -> date:
        return ts_utc.astimezone(self._daily_limit_tz).date()

    def _require(self, account_id: str) -> _Account:
        try:
            return self._accounts[account_id]
        except KeyError:
            raise AccountNotFoundError(f"unknown account {account_id!r}") from None

    def _require_hold(self, hold_id: str) -> _Hold:
        try:
            return self._holds[hold_id]
        except KeyError:
            raise HoldNotFoundError(f"unknown hold {hold_id!r}") from None

    @staticmethod
    def _check_version(acct: _Account, expected: int) -> None:
        if acct.version != expected:
            raise VersionConflictError(
                f"expected version {expected}, account is at {acct.version}"
            )

    def _snapshot(self, account_id: str) -> AccountSnapshot:
        acct = self._require(account_id)
        balances = {ccy: acct.balances[ccy] for ccy in Currency}
        held = {ccy: acct.held[ccy] for ccy in Currency}
        available = {
            ccy: _decimal_sub(acct.balances[ccy], acct.held[ccy], ccy) for ccy in Currency
        }
        return AccountSnapshot(
            account_id=account_id,
            balances=MappingProxyType(balances),
            held_balances=MappingProxyType(held),
            available_balances=MappingProxyType(available),
            daily_limit=acct.daily_limit,
            version=acct.version,
            status=acct.status,
        )

    @staticmethod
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
