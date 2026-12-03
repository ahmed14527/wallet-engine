from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone, tzinfo
from decimal import Decimal
from enum import Enum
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


class WalletEngine:
    def __init__(
        self,
        *,
        base_currency: Currency | str = Currency.USD,
        idempotency_ttl: timedelta = timedelta(hours=24),
        daily_limit_tz: tzinfo = timezone.utc,  # datetime.timezone or zoneinfo.ZoneInfo
    ) -> None:
        """Initialize an empty multi-currency wallet engine."""

    @property
    def base_currency(self) -> Currency:
        raise NotImplementedError("not implemented")

    @property
    def idempotency_ttl(self) -> timedelta:
        raise NotImplementedError("not implemented")

    @property
    def daily_limit_tz(self) -> tzinfo:
        raise NotImplementedError("not implemented")

    def create_account(
        self,
        account_id: str,
        initial_balances: Mapping[Currency | str, Decimal] | None = None,
        *,
        daily_limit: Decimal | None = None,
    ) -> AccountSnapshot:
        """Create a new ACTIVE multi-currency account at version 0."""
        raise NotImplementedError("not implemented")

    def get_account(self, account_id: str) -> AccountSnapshot:
        """Return an immutable snapshot of the specified account."""
        raise NotImplementedError("not implemented")

    def set_account_status(
        self,
        account_id: str,
        status: AccountStatus | str,
        expected_version: int,
    ) -> AccountSnapshot:
        """Update an account's status with optimistic version checking."""
        raise NotImplementedError("not implemented")

    def set_daily_limit(
        self,
        account_id: str,
        daily_limit: Decimal | None,
        expected_version: int,
    ) -> AccountSnapshot:
        """Configure or remove an account's daily outgoing limit (in base currency)."""
        raise NotImplementedError("not implemented")

    def get_daily_usage(self, account_id: str, timestamp: datetime) -> Decimal:
        """Return an account's consumed daily limit (in base currency) for the day of timestamp."""
        raise NotImplementedError("not implemented")

    def set_exchange_rate(
        self,
        source_currency: Currency | str,
        target_currency: Currency | str,
        rate: Decimal,
        timestamp: datetime,
    ) -> ExchangeRateSnapshot:
        """Set the directed exchange rate from source_currency to target_currency."""
        raise NotImplementedError("not implemented")

    def get_exchange_rate(
        self,
        source_currency: Currency | str,
        target_currency: Currency | str,
    ) -> ExchangeRateSnapshot:
        """Return the current directed exchange rate snapshot."""
        raise NotImplementedError("not implemented")

    def execute_transfers(
        self,
        idempotency_key: str,
        transfers: list[dict] | tuple[dict, ...],
        expected_versions: dict[str, int],
        timestamp: datetime,
    ) -> BatchReceipt:
        """Atomically and idempotently execute an ordered batch of multi-currency transfers."""
        raise NotImplementedError("not implemented")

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
        raise NotImplementedError("not implemented")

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
        raise NotImplementedError("not implemented")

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
        raise NotImplementedError("not implemented")

    def expire_holds(self, as_of: datetime) -> tuple[HoldSnapshot, ...]:
        """Expire all ACTIVE holds with expires_at <= as_of and restore their capacity."""
        raise NotImplementedError("not implemented")

    def get_hold(self, hold_id: str) -> HoldSnapshot:
        """Return an immutable snapshot of the specified hold."""
        raise NotImplementedError("not implemented")

    def get_holds(
        self,
        account_id: str | None = None,
        status: HoldStatus | str | None = None,
    ) -> tuple[HoldSnapshot, ...]:
        """Return holds in creation order, optionally filtered by from_account and/or status."""
        raise NotImplementedError("not implemented")

    def get_ledger(self) -> tuple[LedgerEntry, ...]:
        """Return all committed ledger entries as an immutable tuple."""
        raise NotImplementedError("not implemented")

    def get_idempotency_record(self, idempotency_key: str) -> IdempotencyRecord | None:
        """Return the stored IdempotencyRecord for key, or None if not present."""
        raise NotImplementedError("not implemented")
