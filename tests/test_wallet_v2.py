"""Comprehensive V2 test suite: multi-currency, holds, daily limits, idempotency TTL,
cross-feature consistency, concurrency, and deterministic seeded invariant testing.
"""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_EVEN, localcontext
import importlib
import os
import random
import sys
import threading
import unittest

sys.path.insert(
    0,
    os.path.join(os.path.dirname(__file__), "..", os.environ.get("IMPL", "solution")),
)
wallet = importlib.import_module("wallet")

AccountNotFoundError = wallet.AccountNotFoundError
AccountStatus = wallet.AccountStatus
AccountStatusError = wallet.AccountStatusError
CURRENCY_PRECISION = wallet.CURRENCY_PRECISION
Currency = wallet.Currency
DailyLimitExceededError = wallet.DailyLimitExceededError
ExchangeRateNotFoundError = wallet.ExchangeRateNotFoundError
HoldExpiredError = wallet.HoldExpiredError
HoldNotFoundError = wallet.HoldNotFoundError
HoldStateError = wallet.HoldStateError
HoldStatus = wallet.HoldStatus
IdempotencyConflictError = wallet.IdempotencyConflictError
InsufficientFundsError = wallet.InsufficientFundsError
LedgerEntryType = wallet.LedgerEntryType
UnsupportedCurrencyError = wallet.UnsupportedCurrencyError
ValidationError = wallet.ValidationError
VersionConflictError = wallet.VersionConflictError
WalletEngine = wallet.WalletEngine
WalletError = wallet.WalletError

T0 = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
US = timedelta(microseconds=1)


# ---------------------------------------------------------------------------
# 1. Multi-currency & Exchange Rates
# ---------------------------------------------------------------------------


class MultiCurrencyAndExchangeRateTests(unittest.TestCase):
    def test_supported_currencies_and_precisions(self):
        self.assertEqual(
            dict(CURRENCY_PRECISION),
            {
                Currency.USD: 2,
                Currency.EUR: 2,
                Currency.GBP: 2,
                Currency.JPY: 0,
                Currency.KWD: 3,
            },
        )
        eng = WalletEngine()
        snap = eng.create_account(
            "multi",
            {
                "USD": Decimal("10.5"),
                Currency.EUR: Decimal("20.000"),
                "GBP": Decimal("0"),
                "JPY": Decimal("1500"),
                "KWD": Decimal("3.125"),
            },
        )
        self.assertEqual(snap.balances[Currency.USD], Decimal("10.50"))
        self.assertEqual(snap.balances[Currency.EUR], Decimal("20.00"))
        self.assertEqual(snap.balances[Currency.GBP], Decimal("0.00"))
        self.assertEqual(snap.balances[Currency.JPY], Decimal("1500"))
        self.assertEqual(snap.balances[Currency.KWD], Decimal("3.125"))
        # Canonical string forms reflect exact currency scales.
        self.assertEqual(str(snap.balances[Currency.USD]), "10.50")
        self.assertEqual(str(snap.balances[Currency.JPY]), "1500")
        self.assertEqual(str(snap.balances[Currency.KWD]), "3.125")

    def test_unsupported_currency_rejected(self):
        eng = WalletEngine()
        for bad_ccy in ("CAD", "usd", "BTC", "", " USD"):
            with self.assertRaises(UnsupportedCurrencyError):
                eng.create_account("a", {bad_ccy: Decimal("10.00")})
            with self.assertRaises(ValidationError):
                eng.set_exchange_rate(bad_ccy, "USD", Decimal("1.1"), T0)
        with self.assertRaises(ValidationError):
            eng.create_account("a", {123: Decimal("10.00")})
        with self.assertRaises(ValidationError):
            WalletEngine(base_currency="CAD")

    def test_precision_validation_per_currency(self):
        eng = WalletEngine()
        # USD: max 2 decimals
        with self.assertRaises(ValidationError):
            eng.create_account("u", {"USD": Decimal("1.005")})
        # JPY: 0 decimals
        with self.assertRaises(ValidationError):
            eng.create_account("j", {"JPY": Decimal("10.5")})
        # KWD: max 3 decimals
        with self.assertRaises(ValidationError):
            eng.create_account("k", {"KWD": Decimal("1.2345")})
        # Trailing zeros beyond scale are allowed if exact value fits scale.
        snap = eng.create_account("ok", {"JPY": Decimal("100.00"), "KWD": Decimal("1.2500")})
        self.assertEqual(snap.balances[Currency.JPY], Decimal("100"))
        self.assertEqual(snap.balances[Currency.KWD], Decimal("1.250"))

    def test_exchange_rate_validation_and_directed_pairs(self):
        eng = WalletEngine()
        # Identity rate works via get_exchange_rate without configuring.
        ident = eng.get_exchange_rate("USD", Currency.USD)
        self.assertEqual(ident.rate, Decimal("1"))
        self.assertIsNone(ident.updated_at)

        # Cannot overwrite identity rate.
        with self.assertRaises(ValidationError):
            eng.set_exchange_rate("USD", "USD", Decimal("1"), T0)

        # Bad rates & naive timestamps rejected.
        for bad_rate in (
            Decimal("0"),
            Decimal("-1.2"),
            Decimal("NaN"),
            Decimal("Infinity"),
            1.25,
            2,
            "1.25",
            None,
        ):
            with self.assertRaises(ValidationError):
                eng.set_exchange_rate("USD", "EUR", bad_rate, T0)
        with self.assertRaises(ValidationError):
            eng.set_exchange_rate("USD", "EUR", Decimal("0.92"), datetime(2026, 6, 1, 12, 0))

        # Directed pair: USD->EUR does NOT imply EUR->USD.
        snap = eng.set_exchange_rate("USD", "EUR", Decimal("0.9250"), T0)
        self.assertEqual(snap.rate, Decimal("0.9250"))
        self.assertEqual(eng.get_exchange_rate("USD", "EUR"), snap)
        with self.assertRaises(ExchangeRateNotFoundError):
            eng.get_exchange_rate("EUR", "USD")

    def test_cross_currency_transfer_and_bankers_rounding_midpoints(self):
        eng = WalletEngine()
        eng.create_account("alice", {"USD": Decimal("100.00"), "KWD": Decimal("10.000")})
        eng.create_account("bob")

        # Midpoint tests for ROUND_HALF_EVEN:
        # 0.01 USD * 1.5 = 0.015 EUR -> rounds to 0.02 (even)
        # 0.01 USD * 2.5 = 0.025 EUR -> rounds to 0.02 (even, NOT 0.03 as ROUND_HALF_UP would!)
        # 0.01 USD * 3.5 = 0.035 EUR -> rounds to 0.04 (even)
        eng.set_exchange_rate("USD", "EUR", Decimal("2.5"), T0)
        r1 = eng.execute_transfers(
            "round-even-1",
            [
                {
                    "from": "alice",
                    "to": "bob",
                    "amount": Decimal("0.01"),
                    "currency": "USD",
                    "target_currency": "EUR",
                }
            ],
            {"alice": 0, "bob": 0},
            T0,
        )
        self.assertEqual(r1.entries[0].target_amount, Decimal("0.02"))
        self.assertEqual(r1.entries[0].exchange_rate, Decimal("2.5"))

        eng.set_exchange_rate("USD", "EUR", Decimal("3.5"), T0)
        r2 = eng.execute_transfers(
            "round-even-2",
            [
                {
                    "from": "alice",
                    "to": "bob",
                    "amount": Decimal("0.01"),
                    "currency": "USD",
                    "target_currency": "EUR",
                }
            ],
            {"alice": 1, "bob": 1},
            T0,
        )
        self.assertEqual(r2.entries[0].target_amount, Decimal("0.04"))

        # JPY zero-decimal midpoint: 1.00 USD * 2.5 = 2.5 JPY -> 2 JPY (even)
        # 1.00 USD * 1.5 = 1.5 JPY -> 2 JPY (even)
        eng.set_exchange_rate("USD", "JPY", Decimal("2.5"), T0)
        r3 = eng.execute_transfers(
            "round-jpy",
            [
                {
                    "from": "alice",
                    "to": "bob",
                    "amount": Decimal("1.00"),
                    "currency": "USD",
                    "target_currency": "JPY",
                }
            ],
            {"alice": 2, "bob": 2},
            T0,
        )
        self.assertEqual(r3.entries[0].target_amount, Decimal("2"))

        # KWD 3-decimal midpoint: 0.01 USD * 0.25 = 0.0025 KWD -> 0.002 KWD (even)
        eng.set_exchange_rate("USD", "KWD", Decimal("0.25"), T0)
        r4 = eng.execute_transfers(
            "round-kwd",
            [
                {
                    "from": "alice",
                    "to": "bob",
                    "amount": Decimal("0.01"),
                    "currency": "USD",
                    "target_currency": "KWD",
                }
            ],
            {"alice": 3, "bob": 3},
            T0,
        )
        self.assertEqual(r4.entries[0].target_amount, Decimal("0.002"))

    def test_conversion_rounding_to_zero_rejected_atomically(self):
        eng = WalletEngine()
        eng.create_account("a", {"JPY": Decimal("100")})
        eng.create_account("b")
        # 1 JPY * 0.005 = 0.005 USD -> rounds to 0.00 USD under ROUND_HALF_EVEN -> rejected!
        eng.set_exchange_rate("JPY", "USD", Decimal("0.005"), T0)
        with self.assertRaises(ValidationError):
            eng.execute_transfers(
                "tiny",
                [
                    {
                        "from": "a",
                        "to": "b",
                        "amount": Decimal("1"),
                        "currency": "JPY",
                        "target_currency": "USD",
                    }
                ],
                {"a": 0, "b": 0},
                T0,
            )
        self.assertEqual(eng.get_account("a").balances[Currency.JPY], Decimal("100"))
        self.assertEqual(eng.get_account("a").version, 0)
        self.assertEqual(eng.get_ledger(), ())

    def test_missing_exchange_rate_and_rate_change_snapshot_immutability(self):
        eng = WalletEngine()
        eng.create_account("a", {"USD": Decimal("100.00")})
        eng.create_account("b")

        with self.assertRaises(ExchangeRateNotFoundError):
            eng.execute_transfers(
                "missing",
                [
                    {
                        "from": "a",
                        "to": "b",
                        "amount": Decimal("10.00"),
                        "currency": "USD",
                        "target_currency": "EUR",
                    }
                ],
                {"a": 0, "b": 0},
                T0,
            )

        eng.set_exchange_rate("USD", "EUR", Decimal("0.90"), T0)
        r1 = eng.execute_transfers(
            "fx-1",
            [
                {
                    "from": "a",
                    "to": "b",
                    "amount": Decimal("10.00"),
                    "currency": "USD",
                    "target_currency": "EUR",
                }
            ],
            {"a": 0, "b": 0},
            T0,
        )
        # Update rate later; committed ledger & replay must preserve 0.90 / 9.00 EUR.
        eng.set_exchange_rate("USD", "EUR", Decimal("1.50"), T0 + timedelta(minutes=5))
        replay = eng.execute_transfers(
            "fx-1",
            [
                {
                    "from": "a",
                    "to": "b",
                    "amount": Decimal("10.00"),
                    "currency": "USD",
                    "target_currency": "EUR",
                }
            ],
            {"a": 0, "b": 0},
            T0 + timedelta(minutes=10),
        )
        self.assertTrue(replay.replayed)
        self.assertEqual(replay.entries[0].exchange_rate, Decimal("0.90"))
        self.assertEqual(replay.entries[0].target_amount, Decimal("9.00"))
        self.assertEqual(eng.get_ledger()[0].exchange_rate, Decimal("0.90"))
        self.assertEqual(r1.entries[0], eng.get_ledger()[0])


# ---------------------------------------------------------------------------
# 2. Holds & Reservations Lifecycle
# ---------------------------------------------------------------------------


class HoldLifecycleTests(unittest.TestCase):
    def _make_engine(self):
        eng = WalletEngine()
        eng.create_account("alice", {"USD": Decimal("100.00"), "EUR": Decimal("50.00")})
        eng.create_account("merchant")
        return eng

    def test_create_capture_release_and_get_holds(self):
        eng = self._make_engine()
        exp = T0 + timedelta(minutes=10)
        h1_rec = eng.create_hold(
            "h-1", "alice", "merchant", Decimal("40.00"), "USD", 0, T0, exp
        )
        self.assertFalse(h1_rec.replayed)
        self.assertEqual(h1_rec.hold.hold_id, "H-1")
        self.assertEqual(h1_rec.hold.status, HoldStatus.ACTIVE)
        self.assertEqual(h1_rec.account.balances[Currency.USD], Decimal("100.00"))
        self.assertEqual(h1_rec.account.held_balances[Currency.USD], Decimal("40.00"))
        self.assertEqual(h1_rec.account.available_balances[Currency.USD], Decimal("60.00"))
        self.assertEqual(h1_rec.account.version, 1)

        # Second hold on remaining available balance
        h2_rec = eng.create_hold(
            "h-2", "alice", "merchant", Decimal("60.00"), "USD", 1, T0, exp
        )
        self.assertEqual(h2_rec.hold.hold_id, "H-2")
        self.assertEqual(h2_rec.account.available_balances[Currency.USD], Decimal("0.00"))

        # Third hold fails with InsufficientFundsError and does not consume H-3
        with self.assertRaises(InsufficientFundsError):
            eng.create_hold("h-3", "alice", "merchant", Decimal("0.01"), "USD", 2, T0, exp)

        # Capture H-1
        cap = eng.capture_hold(
            "cap-1", "H-1", {"alice": 2, "merchant": 0}, T0 + timedelta(minutes=5)
        )
        self.assertEqual(cap.hold.status, HoldStatus.CAPTURED)
        self.assertEqual(cap.entry.entry_type, LedgerEntryType.HOLD_CAPTURE)
        self.assertEqual(cap.entry.hold_id, "H-1")
        self.assertEqual(cap.entry.source_amount, Decimal("40.00"))
        self.assertEqual(eng.get_account("alice").balances[Currency.USD], Decimal("60.00"))
        self.assertEqual(eng.get_account("alice").held_balances[Currency.USD], Decimal("60.00"))
        self.assertEqual(eng.get_account("alice").available_balances[Currency.USD], Decimal("0.00"))
        self.assertEqual(eng.get_account("merchant").balances[Currency.USD], Decimal("40.00"))

        # Release H-2
        rel = eng.release_hold("rel-2", "H-2", 3, T0 + timedelta(minutes=6))
        self.assertEqual(rel.hold.status, HoldStatus.RELEASED)
        self.assertEqual(rel.account.balances[Currency.USD], Decimal("60.00"))
        self.assertEqual(rel.account.held_balances[Currency.USD], Decimal("0.00"))
        self.assertEqual(rel.account.available_balances[Currency.USD], Decimal("60.00"))

        # Query holds
        self.assertEqual([h.hold_id for h in eng.get_holds()], ["H-1", "H-2"])
        self.assertEqual([h.hold_id for h in eng.get_holds("alice", HoldStatus.CAPTURED)], ["H-1"])
        self.assertEqual([h.hold_id for h in eng.get_holds("alice", "RELEASED")], ["H-2"])
        self.assertEqual(eng.get_hold("H-1").status, HoldStatus.CAPTURED)

        # Next created hold gets H-3 (failed attempt didn't burn a sequence number)
        h3 = eng.create_hold(
            "h-3-ok", "alice", "merchant", Decimal("10.00"), "USD", 4, T0 + timedelta(minutes=7), exp
        )
        self.assertEqual(h3.hold.hold_id, "H-3")

    def test_expiration_exact_boundaries_and_repeated_expiration(self):
        eng = self._make_engine()
        exp = T0 + timedelta(seconds=60)
        eng.create_hold("h1", "alice", "merchant", Decimal("40.00"), "USD", 0, T0, exp)
        eng.create_hold("h2", "alice", "merchant", Decimal("30.00"), "USD", 1, T0, exp)

        # 1 microsecond before expiration: neither hold expires.
        self.assertEqual(eng.expire_holds(exp - US), ())
        self.assertEqual(eng.get_account("alice").version, 2)
        self.assertEqual(eng.get_account("alice").held_balances[Currency.USD], Decimal("70.00"))

        # Attempting capture at exact expiration timestamp fails with HoldExpiredError (no mutation).
        with self.assertRaises(HoldExpiredError):
            eng.capture_hold("cap-late", "H-1", {"alice": 2, "merchant": 0}, exp)
        with self.assertRaises(HoldExpiredError):
            eng.release_hold("rel-late", "H-1", 2, exp)
        self.assertEqual(eng.get_hold("H-1").status, HoldStatus.ACTIVE)

        # 1 microsecond before expiration: release_hold SUCCEEDS!
        rel = eng.release_hold("rel-just-in-time", "H-2", 2, exp - US)
        self.assertEqual(rel.hold.status, HoldStatus.RELEASED)

        # Exactly at expiration timestamp: H-1 expires, version bumped once.
        expired = eng.expire_holds(exp)
        self.assertEqual(len(expired), 1)
        self.assertEqual(expired[0].hold_id, "H-1")
        self.assertEqual(expired[0].status, HoldStatus.EXPIRED)
        self.assertEqual(expired[0].resolved_at, exp)
        self.assertEqual(eng.get_account("alice").held_balances[Currency.USD], Decimal("0.00"))
        self.assertEqual(eng.get_account("alice").available_balances[Currency.USD], Decimal("100.00"))
        self.assertEqual(eng.get_account("alice").version, 4)

        # Repeated expire_holds at same and later timestamp is a no-op (no version bump).
        self.assertEqual(eng.expire_holds(exp), ())
        self.assertEqual(eng.expire_holds(exp + US), ())
        self.assertEqual(eng.get_account("alice").version, 4)

    def test_multiple_holds_expiring_same_account_bumps_version_once(self):
        eng = self._make_engine()
        exp1 = T0 + timedelta(seconds=30)
        exp2 = T0 + timedelta(seconds=60)
        eng.create_hold("h1", "alice", "merchant", Decimal("10.00"), "USD", 0, T0, exp1)
        eng.create_hold("h2", "alice", "merchant", Decimal("20.00"), "USD", 1, T0, exp2)

        expired = eng.expire_holds(exp2)
        self.assertEqual([h.hold_id for h in expired], ["H-1", "H-2"])
        self.assertEqual(eng.get_account("alice").version, 3)

    def test_capture_one_microsecond_before_expiration_succeeds(self):
        eng = self._make_engine()
        exp = T0 + timedelta(seconds=60)
        eng.create_hold("h1", "alice", "merchant", Decimal("25.00"), "USD", 0, T0, exp)
        cap = eng.capture_hold("c1", "H-1", {"alice": 1, "merchant": 0}, exp - US)
        self.assertEqual(cap.hold.status, HoldStatus.CAPTURED)
        self.assertEqual(eng.get_account("merchant").balances[Currency.USD], Decimal("25.00"))

    def test_invalid_hold_transitions_and_errors(self):
        eng = self._make_engine()
        exp = T0 + timedelta(minutes=10)
        eng.create_hold("h1", "alice", "merchant", Decimal("20.00"), "USD", 0, T0, exp)
        eng.create_hold("h2", "alice", "merchant", Decimal("20.00"), "USD", 1, T0, exp)
        eng.create_hold("h3", "alice", "merchant", Decimal("20.00"), "USD", 2, T0, exp)

        # Unknown hold
        with self.assertRaises(HoldNotFoundError):
            eng.get_hold("H-999")
        with self.assertRaises(HoldNotFoundError):
            eng.capture_hold("c-ghost", "H-999", {"alice": 3, "merchant": 0}, T0)
        with self.assertRaises(HoldNotFoundError):
            eng.release_hold("r-ghost", "H-999", 3, T0)

        # Timestamp before creation rejected
        with self.assertRaises(ValidationError):
            eng.capture_hold("c-early", "H-1", {"alice": 3, "merchant": 0}, T0 - US)
        with self.assertRaises(ValidationError):
            eng.release_hold("r-early", "H-1", 3, T0 - US)

        # expires_at <= timestamp rejected
        with self.assertRaises(ValidationError):
            eng.create_hold("bad-exp", "alice", "merchant", Decimal("1.00"), "USD", 3, T0, T0)

        # Capture H-1, then try capturing/releasing again with new keys -> HoldStateError
        eng.capture_hold("c1", "H-1", {"alice": 3, "merchant": 0}, T0 + timedelta(minutes=1))
        with self.assertRaises(HoldStateError):
            eng.capture_hold("c1-again", "H-1", {"alice": 4, "merchant": 1}, T0 + timedelta(minutes=2))
        with self.assertRaises(HoldStateError):
            eng.release_hold("r1-after-cap", "H-1", 4, T0 + timedelta(minutes=2))

        # Release H-2, then try capturing/releasing again -> HoldStateError
        eng.release_hold("r2", "H-2", 4, T0 + timedelta(minutes=2))
        with self.assertRaises(HoldStateError):
            eng.capture_hold("c2-after-rel", "H-2", {"alice": 5, "merchant": 1}, T0 + timedelta(minutes=3))
        with self.assertRaises(HoldStateError):
            eng.release_hold("r2-again", "H-2", 5, T0 + timedelta(minutes=3))

        # Expire H-3, then try capturing/releasing -> HoldExpiredError
        eng.expire_holds(exp)
        with self.assertRaises(HoldExpiredError):
            eng.capture_hold("c3-after-exp", "H-3", {"alice": 6, "merchant": 1}, exp + US)
        with self.assertRaises(HoldExpiredError):
            eng.release_hold("r3-after-exp", "H-3", 6, exp + US)

    def test_frozen_and_closed_interactions_with_holds(self):
        eng = self._make_engine()
        exp = T0 + timedelta(minutes=10)
        eng.create_hold("h1", "alice", "merchant", Decimal("50.00"), "USD", 0, T0, exp)

        # Freeze alice: capture is blocked, but release & expire still work!
        eng.set_account_status("alice", AccountStatus.FROZEN, 1)
        with self.assertRaises(AccountStatusError):
            eng.capture_hold("c1", "H-1", {"alice": 2, "merchant": 0}, T0 + timedelta(minutes=1))
        rel = eng.release_hold("r1", "H-1", 2, T0 + timedelta(minutes=2))
        self.assertEqual(rel.hold.status, HoldStatus.RELEASED)

        # Unfreeze alice, create hold, then close merchant -> capture blocked by closed receiver!
        eng.set_account_status("alice", AccountStatus.ACTIVE, 3)
        eng.create_hold("h2", "alice", "merchant", Decimal("25.00"), "USD", 4, T0 + timedelta(minutes=3), exp)
        eng.set_account_status("merchant", AccountStatus.CLOSED, 0)
        with self.assertRaises(AccountStatusError):
            eng.capture_hold("c2", "H-2", {"alice": 5, "merchant": 1}, T0 + timedelta(minutes=4))
        self.assertEqual(eng.get_hold("H-2").status, HoldStatus.ACTIVE)

    def test_transfer_cannot_spend_held_funds(self):
        eng = self._make_engine()
        exp = T0 + timedelta(minutes=10)
        eng.create_hold("h1", "alice", "merchant", Decimal("70.00"), "USD", 0, T0, exp)

        # Alice has 100 total, 70 held -> only 30 available.
        with self.assertRaises(InsufficientFundsError):
            eng.execute_transfers(
                "tx-too-much",
                [{"from": "alice", "to": "merchant", "amount": Decimal("30.01"), "currency": "USD"}],
                {"alice": 1, "merchant": 0},
                T0,
            )
        # Exactly 30.00 available succeeds!
        eng.execute_transfers(
            "tx-exact",
            [{"from": "alice", "to": "merchant", "amount": Decimal("30.00"), "currency": "USD"}],
            {"alice": 1, "merchant": 0},
            T0,
        )
        self.assertEqual(eng.get_account("alice").balances[Currency.USD], Decimal("70.00"))
        self.assertEqual(eng.get_account("alice").available_balances[Currency.USD], Decimal("0.00"))


# ---------------------------------------------------------------------------
# 3. Per-Account Daily Transaction Limits
# ---------------------------------------------------------------------------


class DailyLimitTests(unittest.TestCase):
    def test_exact_limit_exceeded_zero_limit_and_same_timestamp(self):
        eng = WalletEngine()
        eng.create_account("alice", {"USD": Decimal("500.00")}, daily_limit=Decimal("100.00"))
        eng.create_account("bob", {"USD": Decimal("500.00")}, daily_limit=Decimal("0.00"))

        # Zero daily limit blocks any positive outgoing transfer
        with self.assertRaises(DailyLimitExceededError):
            eng.execute_transfers(
                "b-zero",
                [{"from": "bob", "to": "alice", "amount": Decimal("0.01"), "currency": "USD"}],
                {"bob": 0, "alice": 0},
                T0,
            )

        # Multiple transactions at the exact same timestamp accumulate up to 100.00
        eng.execute_transfers(
            "t1",
            [{"from": "alice", "to": "bob", "amount": Decimal("60.00"), "currency": "USD"}],
            {"alice": 0, "bob": 0},
            T0,
        )
        eng.execute_transfers(
            "t2",
            [{"from": "alice", "to": "bob", "amount": Decimal("40.00"), "currency": "USD"}],
            {"alice": 1, "bob": 1},
            T0,
        )
        self.assertEqual(eng.get_daily_usage("alice", T0), Decimal("100.00"))

        # Exceeding by 0.01 fails atomically and leaves usage untouched
        with self.assertRaises(DailyLimitExceededError):
            eng.execute_transfers(
                "t3",
                [{"from": "alice", "to": "bob", "amount": Decimal("0.01"), "currency": "USD"}],
                {"alice": 2, "bob": 2},
                T0,
            )
        self.assertEqual(eng.get_daily_usage("alice", T0), Decimal("100.00"))

    def test_multi_leg_batch_daily_limit_accumulates_and_rolls_back(self):
        eng = WalletEngine()
        eng.create_account("alice", {"USD": Decimal("500.00")}, daily_limit=Decimal("100.00"))
        eng.create_account("bob")
        eng.create_account("carol")

        with self.assertRaises(DailyLimitExceededError):
            eng.execute_transfers(
                "batch-over",
                [
                    {"from": "alice", "to": "bob", "amount": Decimal("60.00"), "currency": "USD"},
                    {"from": "alice", "to": "carol", "amount": Decimal("40.01"), "currency": "USD"},
                ],
                {"alice": 0, "bob": 0, "carol": 0},
                T0,
            )
        self.assertEqual(eng.get_daily_usage("alice", T0), Decimal("0.00"))
        self.assertEqual(eng.get_account("alice").balances[Currency.USD], Decimal("500.00"))
        self.assertEqual(eng.get_ledger(), ())

    def test_cross_currency_daily_limit_and_custom_base_currency(self):
        eng = WalletEngine(base_currency="USD")
        eng.create_account(
            "alice",
            {"USD": Decimal("200.00"), "EUR": Decimal("200.00")},
            daily_limit=Decimal("100.00"),
        )
        eng.create_account("bob")

        # Missing EUR->USD rate raises ExchangeRateNotFoundError when daily limit is active.
        with self.assertRaises(ExchangeRateNotFoundError):
            eng.execute_transfers(
                "eur-no-rate",
                [{"from": "alice", "to": "bob", "amount": Decimal("50.00"), "currency": "EUR"}],
                {"alice": 0, "bob": 0},
                T0,
            )

        eng.set_exchange_rate("EUR", "USD", Decimal("1.20"), T0)
        # 50 EUR * 1.20 = 60.00 USD against 100.00 USD limit
        eng.execute_transfers(
            "eur-ok",
            [{"from": "alice", "to": "bob", "amount": Decimal("50.00"), "currency": "EUR"}],
            {"alice": 0, "bob": 0},
            T0,
        )
        self.assertEqual(eng.get_daily_usage("alice", T0), Decimal("60.00"))

        # Another 40.00 USD hits exact limit 100.00 USD
        eng.execute_transfers(
            "usd-exact",
            [{"from": "alice", "to": "bob", "amount": Decimal("40.00"), "currency": "USD"}],
            {"alice": 1, "bob": 1},
            T0,
        )
        self.assertEqual(eng.get_daily_usage("alice", T0), Decimal("100.00"))

        # Custom base_currency=JPY (0 decimal precision)
        eng_jpy = WalletEngine(base_currency=Currency.JPY)
        eng_jpy.create_account("jp", {"JPY": Decimal("5000")}, daily_limit=Decimal("1000"))
        with self.assertRaises(ValidationError):
            eng_jpy.create_account("bad-jp", daily_limit=Decimal("1000.5"))

    def test_midnight_boundary_and_timezone_policy(self):
        # Default UTC policy
        eng = WalletEngine()
        eng.create_account("alice", {"USD": Decimal("500.00")}, daily_limit=Decimal("100.00"))
        eng.create_account("bob")

        before_midnight = datetime(2026, 6, 1, 23, 59, 59, 999999, tzinfo=timezone.utc)
        exact_midnight = datetime(2026, 6, 2, 0, 0, 0, tzinfo=timezone.utc)
        # +02:00 at 01:30 on June 2 is 23:30 UTC on June 1!
        plus2_still_june1 = datetime(2026, 6, 2, 1, 30, 0, tzinfo=timezone(timedelta(hours=2)))

        eng.execute_transfers(
            "d1-a",
            [{"from": "alice", "to": "bob", "amount": Decimal("100.00"), "currency": "USD"}],
            {"alice": 0, "bob": 0},
            plus2_still_june1,
        )
        # Same UTC day (23:59:59.999999Z) is still exhausted!
        with self.assertRaises(DailyLimitExceededError):
            eng.execute_transfers(
                "d1-b",
                [{"from": "alice", "to": "bob", "amount": Decimal("1.00"), "currency": "USD"}],
                {"alice": 1, "bob": 1},
                before_midnight,
            )
        # Exact midnight 00:00:00Z starts fresh day!
        eng.execute_transfers(
            "d2-a",
            [{"from": "alice", "to": "bob", "amount": Decimal("100.00"), "currency": "USD"}],
            {"alice": 1, "bob": 1},
            exact_midnight,
        )
        self.assertEqual(eng.get_daily_usage("alice", before_midnight), Decimal("100.00"))
        self.assertEqual(eng.get_daily_usage("alice", exact_midnight), Decimal("100.00"))

        # Custom timezone policy (+02:00): midnight occurs at 22:00:00Z!
        tz_plus2 = timezone(timedelta(hours=2))
        eng2 = WalletEngine(daily_limit_tz=tz_plus2)
        eng2.create_account("alice", {"USD": Decimal("500.00")}, daily_limit=Decimal("50.00"))
        eng2.create_account("bob")
        t_2159z = datetime(2026, 6, 1, 21, 59, 59, 999999, tzinfo=timezone.utc)
        t_2200z = datetime(2026, 6, 1, 22, 0, 0, tzinfo=timezone.utc)
        eng2.execute_transfers(
            "tz-1",
            [{"from": "alice", "to": "bob", "amount": Decimal("50.00"), "currency": "USD"}],
            {"alice": 0, "bob": 0},
            t_2159z,
        )
        eng2.execute_transfers(
            "tz-2",
            [{"from": "alice", "to": "bob", "amount": Decimal("50.00"), "currency": "USD"}],
            {"alice": 1, "bob": 1},
            t_2200z,
        )
        self.assertEqual(eng2.get_daily_usage("alice", t_2159z), Decimal("50.00"))
        self.assertEqual(eng2.get_daily_usage("alice", t_2200z), Decimal("50.00"))

    def test_midday_limit_changes_and_refund_does_not_restore_limit(self):
        eng = WalletEngine()
        eng.create_account("alice", {"USD": Decimal("500.00")}, daily_limit=Decimal("100.00"))
        eng.create_account("bob", {"USD": Decimal("100.00")})

        eng.execute_transfers(
            "t1",
            [{"from": "alice", "to": "bob", "amount": Decimal("80.00"), "currency": "USD"}],
            {"alice": 0, "bob": 0},
            T0,
        )
        # Reversing transfer bob -> alice does NOT reduce alice's outgoing daily usage!
        eng.execute_transfers(
            "refund",
            [{"from": "bob", "to": "alice", "amount": Decimal("80.00"), "currency": "USD"}],
            {"bob": 1, "alice": 1},
            T0,
        )
        self.assertEqual(eng.get_daily_usage("alice", T0), Decimal("80.00"))

        # Lowering limit mid-day below 80.00 preserves committed tx and blocks new spend.
        snap = eng.set_daily_limit("alice", Decimal("50.00"), 2)
        self.assertEqual(snap.daily_limit, Decimal("50.00"))
        self.assertEqual(snap.version, 3)
        # No-op set_daily_limit does not bump version
        self.assertEqual(eng.set_daily_limit("alice", Decimal("50.00"), 3).version, 3)

        with self.assertRaises(DailyLimitExceededError):
            eng.execute_transfers(
                "blocked",
                [{"from": "alice", "to": "bob", "amount": Decimal("1.00"), "currency": "USD"}],
                {"alice": 3, "bob": 2},
                T0,
            )

        # Raising limit mid-day unlocks additional capacity immediately.
        eng.set_daily_limit("alice", Decimal("150.00"), 3)
        eng.execute_transfers(
            "unblocked",
            [{"from": "alice", "to": "bob", "amount": Decimal("70.00"), "currency": "USD"}],
            {"alice": 4, "bob": 2},
            T0,
        )
        self.assertEqual(eng.get_daily_usage("alice", T0), Decimal("150.00"))

        # Removing limit (None) allows unlimited spend
        eng.set_daily_limit("alice", None, 5)
        eng.execute_transfers(
            "unlimited",
            [{"from": "alice", "to": "bob", "amount": Decimal("200.00"), "currency": "USD"}],
            {"alice": 6, "bob": 3},
            T0,
        )

    def test_capture_hold_does_not_double_count_daily_limit(self):
        eng = WalletEngine()
        eng.create_account("alice", {"USD": Decimal("200.00")}, daily_limit=Decimal("100.00"))
        eng.create_account("bob")

        exp = T0 + timedelta(hours=2)
        eng.create_hold("h1", "alice", "bob", Decimal("100.00"), "USD", 0, T0, exp)
        self.assertEqual(eng.get_daily_usage("alice", T0), Decimal("100.00"))

        # Capture at 100% of daily limit succeeds without double counting!
        cap = eng.capture_hold("c1", "H-1", {"alice": 1, "bob": 0}, T0 + timedelta(minutes=30))
        self.assertEqual(cap.hold.status, HoldStatus.CAPTURED)
        self.assertEqual(eng.get_daily_usage("alice", T0), Decimal("100.00"))


# ---------------------------------------------------------------------------
# 4. Idempotency with Expiration
# ---------------------------------------------------------------------------


class IdempotencyExpirationTests(unittest.TestCase):
    def test_idempotency_record_contents_and_exact_expiration_boundary(self):
        ttl = timedelta(seconds=60)
        eng = WalletEngine(idempotency_ttl=ttl)
        eng.create_account("alice", {"USD": Decimal("200.00")})
        eng.create_account("bob")

        legs = [{"from": "alice", "to": "bob", "amount": Decimal("10.00"), "currency": "USD"}]
        r1 = eng.execute_transfers("k1", legs, {"alice": 0, "bob": 0}, T0)
        rec = eng.get_idempotency_record("k1")
        self.assertIsNotNone(rec)
        self.assertEqual(rec.idempotency_key, "k1")
        self.assertEqual(rec.operation, "execute_transfers")
        self.assertEqual(rec.created_at, T0)
        self.assertEqual(rec.expires_at, T0 + ttl)
        self.assertEqual(rec.result, r1)
        self.assertFalse(rec.result.replayed)
        self.assertEqual(rec.metadata["accounts"], ("alice", "bob"))
        self.assertEqual(rec.metadata["leg_count"], 1)
        with self.assertRaises(FrozenInstanceError):
            rec.operation = "other"
        with self.assertRaises(TypeError):
            rec.metadata["leg_count"] = 99

        # Timestamp earlier than created_at -> ValidationError
        with self.assertRaises(ValidationError):
            eng.execute_transfers("k1", legs, {"alice": 0, "bob": 0}, T0 - US)

        # 1 microsecond before expiration: active -> replays & conflicts
        replay = eng.execute_transfers("k1", legs, {"alice": 0, "bob": 0}, T0 + ttl - US)
        self.assertTrue(replay.replayed)
        self.assertEqual(replay.timestamp, T0)  # preserves original timestamp
        with self.assertRaises(IdempotencyConflictError):
            eng.execute_transfers(
                "k1",
                [{"from": "alice", "to": "bob", "amount": Decimal("20.00"), "currency": "USD"}],
                {"alice": 0, "bob": 0},
                T0 + ttl - US,
            )

        # Cross-operation reuse of active key -> IdempotencyConflictError
        with self.assertRaises(IdempotencyConflictError):
            eng.create_hold(
                "k1", "alice", "bob", Decimal("5.00"), "USD", 1, T0 + ttl - US, T0 + timedelta(hours=1)
            )

        # Exactly at expiration timestamp (T0 + ttl): expired!
        # Re-sending old expected_versions (0, 0) must NOT replay; it runs fresh and hits VersionConflictError!
        with self.assertRaises(VersionConflictError):
            eng.execute_transfers("k1", legs, {"alice": 0, "bob": 0}, T0 + ttl)
        # Failed fresh attempt leaves expired record intact (not corrupted).
        self.assertEqual(eng.get_idempotency_record("k1").created_at, T0)

        # Reusing expired key with fresh versions and different payload SUCCEEDS and replaces record!
        r2 = eng.execute_transfers(
            "k1",
            [{"from": "alice", "to": "bob", "amount": Decimal("25.00"), "currency": "USD"}],
            {"alice": 1, "bob": 1},
            T0 + ttl,
        )
        self.assertFalse(r2.replayed)
        self.assertEqual(eng.get_account("bob").balances[Currency.USD], Decimal("35.00"))
        new_rec = eng.get_idempotency_record("k1")
        self.assertEqual(new_rec.created_at, T0 + ttl)
        self.assertEqual(new_rec.expires_at, T0 + ttl + ttl)

    def test_canonical_fingerprint_equivalence(self):
        eng = WalletEngine()
        eng.create_account("alice", {"USD": Decimal("100.00")})
        eng.create_account("bob")

        r1 = eng.execute_transfers(
            "canon",
            [{"from": "alice", "to": "bob", "amount": Decimal("10"), "currency": "USD"}],
            {"alice": 0, "bob": 0},
            T0,
        )
        # Replay with explicit target_currency, Currency enum, normalized Decimal, and +02:00 timestamp
        t_plus2 = T0.astimezone(timezone(timedelta(hours=2)))
        r2 = eng.execute_transfers(
            "canon",
            (
                {
                    "from": "alice",
                    "to": "bob",
                    "amount": Decimal("10.00"),
                    "currency": Currency.USD,
                    "target_currency": Currency.USD,
                },
            ),
            {"bob": 0, "alice": 0},
            t_plus2,
        )
        self.assertTrue(r2.replayed)
        self.assertEqual(r2.entries, r1.entries)


# ---------------------------------------------------------------------------
# 5. Cross-Feature Consistency Scenarios
# ---------------------------------------------------------------------------


class CrossFeatureConsistencyTests(unittest.TestCase):
    def test_scenario_1_hold_captures_at_snapshotted_rate_after_rate_change(self):
        eng = WalletEngine(base_currency="USD")
        eng.create_account(
            "alice",
            {"USD": Decimal("200.00"), "EUR": Decimal("100.00")},
            daily_limit=Decimal("100.00"),
        )
        eng.create_account("merchant")
        eng.set_exchange_rate("USD", "EUR", Decimal("0.90"), T0)
        eng.set_exchange_rate("EUR", "USD", Decimal("1.10"), T0)

        exp = T0 + timedelta(hours=1)
        # Hold 1: USD -> EUR at 0.90 => 50.00 USD -> 45.00 EUR, daily_limit_amount = 50.00 USD
        h1 = eng.create_hold(
            "h-usd-eur",
            "alice",
            "merchant",
            Decimal("50.00"),
            "USD",
            0,
            T0,
            exp,
            target_currency="EUR",
        )
        self.assertEqual(h1.hold.exchange_rate, Decimal("0.90"))
        self.assertEqual(h1.hold.target_amount, Decimal("45.00"))
        self.assertEqual(eng.get_daily_usage("alice", T0), Decimal("50.00"))

        # Hold 2: EUR -> USD at 1.10 => 40.00 EUR -> 44.00 USD, daily_limit_amount = 44.00 USD
        h2 = eng.create_hold(
            "h-eur-usd",
            "alice",
            "merchant",
            Decimal("40.00"),
            "EUR",
            1,
            T0,
            exp,
            target_currency="USD",
        )
        self.assertEqual(h2.hold.daily_limit_amount, Decimal("44.00"))
        self.assertEqual(eng.get_daily_usage("alice", T0), Decimal("94.00"))

        # Exchange rates move dramatically BEFORE capture / release!
        eng.set_exchange_rate("USD", "EUR", Decimal("1.50"), T0 + timedelta(minutes=10))
        eng.set_exchange_rate("EUR", "USD", Decimal("2.00"), T0 + timedelta(minutes=10))

        # Capture H-1: must settle at snapshotted 0.90 (45.00 EUR), NOT 1.50 (75.00 EUR)!
        cap = eng.capture_hold("cap-1", "H-1", {"alice": 2, "merchant": 0}, T0 + timedelta(minutes=15))
        self.assertEqual(cap.entry.exchange_rate, Decimal("0.90"))
        self.assertEqual(cap.entry.target_amount, Decimal("45.00"))
        self.assertEqual(eng.get_account("merchant").balances[Currency.EUR], Decimal("45.00"))

        # Release H-2: must refund snapshotted 44.00 USD (leaving 50.00 USD used), NOT 80.00 USD!
        eng.release_hold("rel-2", "H-2", 3, T0 + timedelta(minutes=20))
        self.assertEqual(eng.get_daily_usage("alice", T0), Decimal("50.00"))

    def test_scenario_2_hold_shortly_before_daily_limit_reached(self):
        eng = WalletEngine()
        eng.create_account("alice", {"USD": Decimal("500.00")}, daily_limit=Decimal("100.00"))
        eng.create_account("bob")

        eng.execute_transfers(
            "tx1",
            [{"from": "alice", "to": "bob", "amount": Decimal("70.00"), "currency": "USD"}],
            {"alice": 0, "bob": 0},
            T0,
        )
        # Hold of 30.00 hits exact daily limit (70 + 30 = 100)
        eng.create_hold(
            "h1", "alice", "bob", Decimal("30.00"), "USD", 1, T0, T0 + timedelta(minutes=10)
        )
        # Further transfer blocked by daily limit
        with self.assertRaises(DailyLimitExceededError):
            eng.execute_transfers(
                "tx2",
                [{"from": "alice", "to": "bob", "amount": Decimal("1.00"), "currency": "USD"}],
                {"alice": 2, "bob": 1},
                T0,
            )
        # Releasing hold restores 30.00 of daily capacity
        eng.release_hold("r1", "H-1", 2, T0 + timedelta(minutes=1))
        eng.execute_transfers(
            "tx2",
            [{"from": "alice", "to": "bob", "amount": Decimal("30.00"), "currency": "USD"}],
            {"alice": 3, "bob": 1},
            T0 + timedelta(minutes=2),
        )
        self.assertEqual(eng.get_daily_usage("alice", T0), Decimal("100.00"))

    def test_scenario_3_multiple_holds_competing_for_available_balance(self):
        eng = WalletEngine()
        eng.create_account("alice", {"USD": Decimal("100.00")})
        eng.create_account("m1")
        eng.create_account("m2")
        exp = T0 + timedelta(hours=1)

        eng.create_hold("h1", "alice", "m1", Decimal("45.00"), "USD", 0, T0, exp)
        eng.create_hold("h2", "alice", "m2", Decimal("45.00"), "USD", 1, T0, exp)
        with self.assertRaises(InsufficientFundsError):
            eng.create_hold("h3", "alice", "m1", Decimal("10.01"), "USD", 2, T0, exp)
        eng.create_hold("h3-ok", "alice", "m1", Decimal("10.00"), "USD", 2, T0, exp)
        self.assertEqual(eng.get_account("alice").available_balances[Currency.USD], Decimal("0.00"))

    def test_scenario_4_expired_hold_processed_after_daily_boundary_does_not_corrupt_new_day(self):
        eng = WalletEngine()
        eng.create_account("alice", {"USD": Decimal("300.00")}, daily_limit=Decimal("100.00"))
        eng.create_account("bob")

        day1 = datetime(2026, 6, 1, 23, 50, 0, tzinfo=timezone.utc)
        hold_exp = datetime(2026, 6, 1, 23, 55, 0, tzinfo=timezone.utc)
        day2_spend = datetime(2026, 6, 2, 0, 1, 0, tzinfo=timezone.utc)
        day2_expire = datetime(2026, 6, 2, 0, 5, 0, tzinfo=timezone.utc)

        # Day 1: hold 80.00 USD
        eng.create_hold("h-d1", "alice", "bob", Decimal("80.00"), "USD", 0, day1, hold_exp)
        self.assertEqual(eng.get_daily_usage("alice", day1), Decimal("80.00"))

        # Day 2: spend 40.00 USD before expire_holds runs
        eng.execute_transfers(
            "t-d2",
            [{"from": "alice", "to": "bob", "amount": Decimal("40.00"), "currency": "USD"}],
            {"alice": 1, "bob": 0},
            day2_spend,
        )
        self.assertEqual(eng.get_daily_usage("alice", day2_spend), Decimal("40.00"))

        # Lazy expiration: the Day 2 transfer from alice expired her due Day 1 hold as part
        # of the same commit (one version bump), refunding Day 1 only (80 -> 0).
        hold = eng.get_hold("H-1")
        self.assertEqual(hold.status, HoldStatus.EXPIRED)
        self.assertEqual(hold.resolved_at, day2_spend)
        self.assertEqual(eng.get_account("alice").version, 2)
        self.assertEqual(eng.get_daily_usage("alice", day1), Decimal("0.00"))
        # A later global sweep finds nothing left to expire and bumps nothing.
        self.assertEqual(eng.expire_holds(day2_expire), ())
        self.assertEqual(eng.get_account("alice").version, 2)
        self.assertEqual(eng.get_daily_usage("alice", day1), Decimal("0.00"))
        self.assertEqual(eng.get_daily_usage("alice", day2_expire), Decimal("40.00"))

        # Alice can only spend 60.00 more on Day 2 (NOT 100 or 140)!
        with self.assertRaises(DailyLimitExceededError):
            eng.execute_transfers(
                "t-d2-over",
                [{"from": "alice", "to": "bob", "amount": Decimal("60.01"), "currency": "USD"}],
                {"alice": 2, "bob": 1},
                day2_expire,
            )
        eng.execute_transfers(
            "t-d2-ok",
            [{"from": "alice", "to": "bob", "amount": Decimal("60.00"), "currency": "USD"}],
            {"alice": 2, "bob": 1},
            day2_expire,
        )
        self.assertEqual(eng.get_daily_usage("alice", day2_expire), Decimal("100.00"))

    def test_scenario_5_idempotent_capture_repeated_before_and_after_ttl(self):
        ttl = timedelta(minutes=5)
        eng = WalletEngine(idempotency_ttl=ttl)
        eng.create_account("alice", {"USD": Decimal("100.00")})
        eng.create_account("bob")

        eng.create_hold("h1", "alice", "bob", Decimal("40.00"), "USD", 0, T0, T0 + timedelta(hours=1))
        cap1 = eng.capture_hold("cap-k", "H-1", {"alice": 1, "bob": 0}, T0 + timedelta(minutes=1))
        self.assertFalse(cap1.replayed)

        # Within TTL: repeated capture returns original receipt with replayed=True!
        cap2 = eng.capture_hold("cap-k", "H-1", {"alice": 1, "bob": 0}, T0 + timedelta(minutes=5))
        self.assertTrue(cap2.replayed)
        self.assertEqual(cap2.entry, cap1.entry)
        self.assertEqual(eng.get_account("alice").balances[Currency.USD], Decimal("60.00"))

        # After TTL: expired key runs fresh -> sees hold is CAPTURED -> HoldStateError (never double-captures!)
        with self.assertRaises(HoldStateError):
            eng.capture_hold("cap-k", "H-1", {"alice": 1, "bob": 0}, T0 + timedelta(minutes=6))
        self.assertEqual(len(eng.get_ledger()), 1)

    def test_scenario_6_idempotency_key_expires_while_hold_still_active(self):
        ttl = timedelta(minutes=5)
        eng = WalletEngine(idempotency_ttl=ttl)
        eng.create_account("alice", {"USD": Decimal("100.00")})
        eng.create_account("bob")

        hold_exp = T0 + timedelta(hours=1)
        h1 = eng.create_hold("hold-k", "alice", "bob", Decimal("30.00"), "USD", 0, T0, hold_exp)
        self.assertEqual(h1.hold.hold_id, "H-1")

        # After idempotency TTL (t + 5m), H-1 is STILL ACTIVE, but key "hold-k" has expired.
        t_after_ttl = T0 + ttl
        # Retry with original expected_version=0 fails with VersionConflictError (prevents duplicate!).
        with self.assertRaises(VersionConflictError):
            eng.create_hold("hold-k", "alice", "bob", Decimal("30.00"), "USD", 0, t_after_ttl, hold_exp)

        # New request with current expected_version=1 reuses key and creates H-2 cleanly.
        h2 = eng.create_hold("hold-k", "alice", "bob", Decimal("30.00"), "USD", 1, t_after_ttl, hold_exp)
        self.assertFalse(h2.replayed)
        self.assertEqual(h2.hold.hold_id, "H-2")
        self.assertEqual(eng.get_account("alice").held_balances[Currency.USD], Decimal("60.00"))

    def test_scenario_8_cross_currency_failure_after_source_calculation_is_atomic(self):
        eng = WalletEngine()
        eng.create_account("alice", {"USD": Decimal("100.00"), "JPY": Decimal("10")})
        eng.create_account("bob")
        eng.set_exchange_rate("USD", "EUR", Decimal("0.90"), T0)
        eng.set_exchange_rate("JPY", "USD", Decimal("0.004"), T0)  # 1 JPY -> 0.00 USD (invalid!)

        with self.assertRaises(ValidationError):
            eng.execute_transfers(
                "fx-atomic",
                [
                    {
                        "from": "alice",
                        "to": "bob",
                        "amount": Decimal("50.00"),
                        "currency": "USD",
                        "target_currency": "EUR",
                    },
                    {
                        "from": "alice",
                        "to": "bob",
                        "amount": Decimal("1"),
                        "currency": "JPY",
                        "target_currency": "USD",
                    },
                ],
                {"alice": 0, "bob": 0},
                T0,
            )
        self.assertEqual(eng.get_account("alice").balances[Currency.USD], Decimal("100.00"))
        self.assertEqual(eng.get_account("bob").balances[Currency.EUR], Decimal("0.00"))
        self.assertEqual(eng.get_account("alice").version, 0)
        self.assertEqual(eng.get_ledger(), ())

    def test_scenario_10_retry_after_partial_failure_with_same_key(self):
        eng = WalletEngine()
        eng.create_account("alice", {"USD": Decimal("100.00")}, daily_limit=Decimal("50.00"))
        eng.create_account("bob")

        # Phase 6 (missing FX rate) fails first; key "retry-k" must NOT be reserved.
        with self.assertRaises(ExchangeRateNotFoundError):
            eng.execute_transfers(
                "retry-k",
                [
                    {
                        "from": "alice",
                        "to": "bob",
                        "amount": Decimal("60.00"),
                        "currency": "USD",
                        "target_currency": "EUR",
                    }
                ],
                {"alice": 0, "bob": 0},
                T0,
            )
        # Configure rate -> now Phase 7b (daily limit) fails; key still not reserved!
        eng.set_exchange_rate("USD", "EUR", Decimal("0.95"), T0)
        with self.assertRaises(DailyLimitExceededError):
            eng.execute_transfers(
                "retry-k",
                [
                    {
                        "from": "alice",
                        "to": "bob",
                        "amount": Decimal("60.00"),
                        "currency": "USD",
                        "target_currency": "EUR",
                    }
                ],
                {"alice": 0, "bob": 0},
                T0,
            )
        # Raise daily limit and retry with same key -> succeeds!
        eng.set_daily_limit("alice", Decimal("100.00"), 0)
        rec = eng.execute_transfers(
            "retry-k",
            [
                {
                    "from": "alice",
                    "to": "bob",
                    "amount": Decimal("60.00"),
                    "currency": "USD",
                    "target_currency": "EUR",
                }
            ],
            {"alice": 1, "bob": 0},
            T0,
        )
        self.assertFalse(rec.replayed)
        self.assertEqual(eng.get_account("bob").balances[Currency.EUR], Decimal("57.00"))

    def test_v2_phase_precedence_and_configuration_validation(self):
        # Engine init validation
        with self.assertRaises(ValidationError):
            WalletEngine(idempotency_ttl=timedelta(0))
        with self.assertRaises(ValidationError):
            WalletEngine(idempotency_ttl=timedelta(seconds=-1))
        with self.assertRaises(ValidationError):
            WalletEngine(idempotency_ttl=60)
        with self.assertRaises(ValidationError):
            WalletEngine(daily_limit_tz="UTC")

        eng = WalletEngine()
        eng.create_account("alice", {"USD": Decimal("10.00")}, daily_limit=Decimal("5.00"))
        eng.create_account("bob")
        self.assertIsNone(eng.get_idempotency_record("never-used"))
        with self.assertRaises(ValidationError):
            eng.get_idempotency_record(" bad")

        # InsufficientFundsError precedes DailyLimitExceededError
        with self.assertRaises(InsufficientFundsError):
            eng.execute_transfers(
                "prec-1",
                [{"from": "alice", "to": "bob", "amount": Decimal("20.00"), "currency": "USD"}],
                {"alice": 0, "bob": 0},
                T0,
            )

        # ExchangeRateNotFoundError precedes InsufficientFundsError
        with self.assertRaises(ExchangeRateNotFoundError):
            eng.execute_transfers(
                "prec-2",
                [
                    {
                        "from": "alice",
                        "to": "bob",
                        "amount": Decimal("999.00"),
                        "currency": "USD",
                        "target_currency": "EUR",
                    }
                ],
                {"alice": 0, "bob": 0},
                T0,
            )

        # set_daily_limit error checks
        with self.assertRaises(AccountNotFoundError):
            eng.set_daily_limit("ghost", Decimal("10.00"), 0)
        with self.assertRaises(VersionConflictError):
            eng.set_daily_limit("alice", Decimal("10.00"), 5)
        with self.assertRaises(ValidationError):
            eng.set_daily_limit("alice", Decimal("-1.00"), 0)
        eng.set_account_status("bob", AccountStatus.CLOSED, 0)
        with self.assertRaises(AccountStatusError):
            eng.set_daily_limit("bob", Decimal("10.00"), 1)

        # get_holds validation
        with self.assertRaises(AccountNotFoundError):
            eng.get_holds("ghost")
        with self.assertRaises(ValidationError):
            eng.get_holds(status="INVALID")

    def test_large_cross_currency_decimal_precision(self):
        eng = WalletEngine()
        big = Decimal("1000000000000000000.00")
        eng.create_account("whale", {"USD": big})
        eng.create_account("vault")
        eng.set_exchange_rate("USD", "KWD", Decimal("0.307"), T0)
        rec = eng.execute_transfers(
            "big-fx",
            [
                {
                    "from": "whale",
                    "to": "vault",
                    "amount": Decimal("1000000000000000000.00"),
                    "currency": "USD",
                    "target_currency": "KWD",
                }
            ],
            {"whale": 0, "vault": 0},
            T0,
        )
        self.assertEqual(rec.entries[0].target_amount, Decimal("307000000000000000.000"))
        self.assertEqual(eng.get_account("vault").balances[Currency.KWD], Decimal("307000000000000000.000"))


# ---------------------------------------------------------------------------
# 6. Thread-Safety & Concurrency Tests (Scenarios 7 & 9 + Hold Races)
# ---------------------------------------------------------------------------


class ConcurrencyTests(unittest.TestCase):
    def test_concurrent_duplicate_idempotency_requests_execute_once(self):
        eng = WalletEngine()
        eng.create_account("alice", {"USD": Decimal("100.00")})
        eng.create_account("bob")
        n = 10
        barrier = threading.Barrier(n)

        def worker():
            barrier.wait()
            return eng.execute_transfers(
                "dup-k",
                [{"from": "alice", "to": "bob", "amount": Decimal("40.00"), "currency": "USD"}],
                {"alice": 0, "bob": 0},
                T0,
            )

        with ThreadPoolExecutor(max_workers=n) as pool:
            receipts = list(pool.map(lambda _: worker(), range(n)))

        self.assertEqual(sum(1 for r in receipts if not r.replayed), 1)
        self.assertEqual(sum(1 for r in receipts if r.replayed), n - 1)
        self.assertEqual(eng.get_account("alice").balances[Currency.USD], Decimal("60.00"))
        self.assertEqual(eng.get_account("bob").balances[Currency.USD], Decimal("40.00"))
        self.assertEqual(len(eng.get_ledger()), 1)

    def test_scenario_7_concurrent_transfers_competing_for_same_funds(self):
        eng = WalletEngine()
        eng.create_account("alice", {"USD": Decimal("100.00")})
        eng.create_account("bob")
        n = 8
        barrier = threading.Barrier(n)

        def worker(i):
            barrier.wait()
            # Retry on VersionConflictError so threads genuinely race on available balance.
            for _ in range(20):
                va = eng.get_account("alice").version
                vb = eng.get_account("bob").version
                try:
                    eng.execute_transfers(
                        f"k-{i}",
                        [
                            {
                                "from": "alice",
                                "to": "bob",
                                "amount": Decimal("30.00"),
                                "currency": "USD",
                            }
                        ],
                        {"alice": va, "bob": vb},
                        T0,
                    )
                    return "ok"
                except VersionConflictError:
                    continue
                except InsufficientFundsError:
                    return "insufficient"
            return "gave_up"

        with ThreadPoolExecutor(max_workers=n) as pool:
            results = list(pool.map(worker, range(n)))

        self.assertEqual(results.count("ok"), 3)
        self.assertEqual(results.count("insufficient"), n - 3)
        self.assertEqual(eng.get_account("alice").balances[Currency.USD], Decimal("10.00"))
        self.assertEqual(eng.get_account("bob").balances[Currency.USD], Decimal("90.00"))

    def test_scenario_9_concurrent_operations_respect_daily_limit(self):
        eng = WalletEngine()
        eng.create_account("alice", {"USD": Decimal("1000.00")}, daily_limit=Decimal("100.00"))
        eng.create_account("bob")
        n = 10
        barrier = threading.Barrier(n)

        def worker(i):
            barrier.wait()
            for _ in range(30):
                va = eng.get_account("alice").version
                vb = eng.get_account("bob").version
                try:
                    if i % 2 == 0:
                        eng.execute_transfers(
                            f"tx-{i}",
                            [
                                {
                                    "from": "alice",
                                    "to": "bob",
                                    "amount": Decimal("25.00"),
                                    "currency": "USD",
                                }
                            ],
                            {"alice": va, "bob": vb},
                            T0,
                        )
                    else:
                        eng.create_hold(
                            f"hl-{i}",
                            "alice",
                            "bob",
                            Decimal("25.00"),
                            "USD",
                            va,
                            T0,
                            T0 + timedelta(hours=1),
                        )
                    return "ok"
                except VersionConflictError:
                    continue
                except DailyLimitExceededError:
                    return "limit"
            return "gave_up"

        with ThreadPoolExecutor(max_workers=n) as pool:
            results = list(pool.map(worker, range(n)))

        self.assertEqual(results.count("ok"), 4)
        self.assertEqual(results.count("limit"), n - 4)
        self.assertEqual(eng.get_daily_usage("alice", T0), Decimal("100.00"))

    def test_concurrent_capture_racing_with_expiration_and_release(self):
        # Capture vs Expire race across 20 iterations
        for trial in range(20):
            eng = WalletEngine()
            eng.create_account("alice", {"USD": Decimal("100.00")})
            eng.create_account("bob")
            exp = T0 + timedelta(seconds=60)
            eng.create_hold("h1", "alice", "bob", Decimal("40.00"), "USD", 0, T0, exp)
            barrier = threading.Barrier(2)

            def do_capture():
                barrier.wait()
                try:
                    eng.capture_hold("cap", "H-1", {"alice": 1, "bob": 0}, exp - US)
                    return "captured"
                except (HoldExpiredError, HoldStateError, VersionConflictError):
                    return "failed"

            def do_expire():
                barrier.wait()
                res = eng.expire_holds(exp)
                return "expired" if res else "noop"

            with ThreadPoolExecutor(max_workers=2) as pool:
                f_cap = pool.submit(do_capture)
                f_exp = pool.submit(do_expire)
                r_cap, r_exp = f_cap.result(), f_exp.result()

            hold = eng.get_hold("H-1")
            if r_cap == "captured":
                self.assertEqual(r_exp, "noop")
                self.assertEqual(hold.status, HoldStatus.CAPTURED)
                self.assertEqual(eng.get_account("alice").balances[Currency.USD], Decimal("60.00"))
                self.assertEqual(eng.get_account("alice").held_balances[Currency.USD], Decimal("0.00"))
                self.assertEqual(eng.get_account("bob").balances[Currency.USD], Decimal("40.00"))
            else:
                self.assertEqual(r_exp, "expired")
                self.assertEqual(hold.status, HoldStatus.EXPIRED)
                self.assertEqual(eng.get_account("alice").balances[Currency.USD], Decimal("100.00"))
                self.assertEqual(eng.get_account("alice").held_balances[Currency.USD], Decimal("0.00"))
                self.assertEqual(eng.get_account("bob").balances[Currency.USD], Decimal("0.00"))

        # Capture vs Release race across 20 iterations
        for trial in range(20):
            eng = WalletEngine()
            eng.create_account("alice", {"USD": Decimal("100.00")})
            eng.create_account("bob")
            exp = T0 + timedelta(seconds=60)
            eng.create_hold("h1", "alice", "bob", Decimal("40.00"), "USD", 0, T0, exp)
            barrier = threading.Barrier(2)

            def do_cap():
                barrier.wait()
                try:
                    eng.capture_hold("cap", "H-1", {"alice": 1, "bob": 0}, T0 + timedelta(seconds=10))
                    return "captured"
                except (HoldStateError, VersionConflictError):
                    return "failed"

            def do_rel():
                barrier.wait()
                try:
                    eng.release_hold("rel", "H-1", 1, T0 + timedelta(seconds=10))
                    return "released"
                except (HoldStateError, VersionConflictError):
                    return "failed"

            with ThreadPoolExecutor(max_workers=2) as pool:
                f1 = pool.submit(do_cap)
                f2 = pool.submit(do_rel)
                res = {f1.result(), f2.result()}

            self.assertEqual(len(res), 2)
            self.assertIn("failed", res)
            self.assertEqual(eng.get_account("alice").held_balances[Currency.USD], Decimal("0.00"))


# ---------------------------------------------------------------------------
# 7. Precision, Large Exponents, Daily-Limit Zero Rounding, Retries & Partial Holds
# ---------------------------------------------------------------------------


class DecimalPrecisionAndMagnitudeTests(unittest.TestCase):
    def test_negative_balance_overdraft_above_28_digits_blocked_and_exact_drain_works(self):
        # Exact reproduced scenario from audit: 29 significant digits ending in .06
        eng = WalletEngine()
        bal = Decimal("100000000000000000000000000.06")
        over = Decimal("100000000000000000000000000.10")
        eng.create_account("whale", {"USD": bal})
        eng.create_account("vault")

        # Overdraft above 28-digit precision MUST fail with InsufficientFundsError!
        with self.assertRaises(InsufficientFundsError):
            eng.execute_transfers(
                "overdraft",
                [{"from": "whale", "to": "vault", "amount": over, "currency": "USD"}],
                {"whale": 0, "vault": 0},
                T0,
            )
        self.assertEqual(eng.get_account("whale").balances[Currency.USD], bal)
        self.assertEqual(eng.get_account("whale").version, 0)
        self.assertEqual(eng.get_ledger(), ())

        # Overdraft via create_hold MUST also fail!
        with self.assertRaises(InsufficientFundsError):
            eng.create_hold(
                "overhold", "whale", "vault", over, "USD", 0, T0, T0 + timedelta(hours=1)
            )

        # Exact balance exhaustion succeeds with exact 0.00 remaining!
        eng.execute_transfers(
            "exact",
            [{"from": "whale", "to": "vault", "amount": bal, "currency": "USD"}],
            {"whale": 0, "vault": 0},
            T0,
        )
        self.assertEqual(eng.get_account("whale").balances[Currency.USD], Decimal("0.00"))
        self.assertEqual(eng.get_account("vault").balances[Currency.USD], bal)

    def test_large_precision_holds_and_multi_leg_atomic_rollback(self):
        eng = WalletEngine()
        bal = Decimal("10000000000000000000000000000.05")  # 31 digits
        hold_amt = Decimal("10000000000000000000000000000.02")
        eng.create_account("whale", {"USD": bal})
        eng.create_account("mid")
        eng.create_account("vault")

        eng.create_hold(
            "big-hold", "whale", "vault", hold_amt, "USD", 0, T0, T0 + timedelta(hours=1)
        )
        self.assertEqual(
            eng.get_account("whale").available_balances[Currency.USD], Decimal("0.03")
        )

        # Transferring 0.04 (0.01 over available) fails cleanly
        with self.assertRaises(InsufficientFundsError):
            eng.execute_transfers(
                "over-avail",
                [{"from": "whale", "to": "mid", "amount": Decimal("0.04"), "currency": "USD"}],
                {"whale": 1, "mid": 0},
                T0,
            )

        # Multi-leg batch: leg 1 transfers 0.03 (succeeds in scratch), leg 2 tries 0.04 -> rolls back!
        with self.assertRaises(InsufficientFundsError):
            eng.execute_transfers(
                "multi-fail",
                [
                    {"from": "whale", "to": "mid", "amount": Decimal("0.03"), "currency": "USD"},
                    {"from": "mid", "to": "vault", "amount": Decimal("0.04"), "currency": "USD"},
                ],
                {"whale": 1, "mid": 0, "vault": 0},
                T0,
            )
        self.assertEqual(eng.get_account("whale").balances[Currency.USD], bal)
        self.assertEqual(eng.get_account("mid").balances[Currency.USD], Decimal("0.00"))
        self.assertEqual(eng.get_ledger(), ())

        # Valid 2-leg exact drain of remaining 0.03 succeeds
        eng.execute_transfers(
            "multi-ok",
            [
                {"from": "whale", "to": "mid", "amount": Decimal("0.03"), "currency": "USD"},
                {"from": "mid", "to": "vault", "amount": Decimal("0.03"), "currency": "USD"},
            ],
            {"whale": 1, "mid": 0, "vault": 0},
            T0,
        )
        self.assertEqual(
            eng.get_account("whale").available_balances[Currency.USD], Decimal("0.00")
        )
        self.assertEqual(eng.get_account("vault").balances[Currency.USD], Decimal("0.03"))

    def test_scientific_notation_large_exponents_and_magnitude_bounds(self):
        eng = WalletEngine()
        # 1E+60 and 1E+99 accepted cleanly (never decimal.InvalidOperation)
        snap60 = eng.create_account("e60", {"USD": Decimal("1E+60")})
        self.assertEqual(snap60.balances[Currency.USD], Decimal("1" + "0" * 60 + ".00"))
        snap99 = eng.create_account("e99", {"USD": Decimal("1E+99")})
        self.assertEqual(snap99.balances[Currency.USD], Decimal("1" + "0" * 99 + ".00"))

        # Large balance with tiny fractional component
        big_frac = Decimal("1" + "0" * 59 + ".01")
        snap_f = eng.create_account("frac", {"USD": big_frac})
        self.assertEqual(snap_f.balances[Currency.USD], big_frac)

        # Long trailing zeros beyond scale accepted; non-zero digit beyond scale rejected
        snap_tz = eng.create_account("tz", {"USD": Decimal("10.5" + "0" * 120)})
        self.assertEqual(snap_tz.balances[Currency.USD], Decimal("10.50"))
        with self.assertRaises(ValidationError):
            eng.create_account("bad-tz", {"USD": Decimal("10.5" + "0" * 120 + "1")})

        # Out-of-range large exponents & very small fractional values -> ValidationError
        for bad_amt in (
            Decimal("1E+100"),
            Decimal("1E+500"),
            Decimal("1E-50"),
            Decimal("1E-5000"),
            Decimal("sNaN"),
            Decimal("-Infinity"),
        ):
            with self.assertRaises(ValidationError):
                eng.create_account("bad", {"USD": bad_amt})

        # Large-exponent exchange rates: 1E+60 accepted, 1E+100 / 1E-101 / >100 sig digits rejected
        eng.set_exchange_rate("USD", "EUR", Decimal("1E+60"), T0)
        for bad_rate in (
            Decimal("1E+100"),
            Decimal("1E-101"),
            Decimal("1." + "1" * 105),
        ):
            with self.assertRaises(ValidationError):
                eng.set_exchange_rate("USD", "GBP", bad_rate, T0)

        # Valid conversion with 1E+60 rate: 1.00 USD * 1E+60 -> 1E+60 EUR
        eng.create_account("small", {"USD": Decimal("1.00")})
        eng.create_account("recv")
        r = eng.execute_transfers(
            "big-rate-ok",
            [
                {
                    "from": "small",
                    "to": "recv",
                    "amount": Decimal("1.00"),
                    "currency": "USD",
                    "target_currency": "EUR",
                }
            ],
            {"small": 0, "recv": 0},
            T0,
        )
        self.assertEqual(r.entries[0].target_amount, Decimal("1" + "0" * 60 + ".00"))

        # Unrepresentable conversion product: 1E+60 USD * 1E+60 = 1E+120 >= 1E+100 -> ValidationError (atomic)
        with self.assertRaises(ValidationError):
            eng.execute_transfers(
                "overflow-fx",
                [
                    {
                        "from": "e60",
                        "to": "recv",
                        "amount": Decimal("1E+60"),
                        "currency": "USD",
                        "target_currency": "EUR",
                    }
                ],
                {"e60": 0, "recv": 1},
                T0,
            )
        self.assertEqual(eng.get_account("e60").version, 0)

        # Balance addition overflow (9E+99 + 2E+99 >= 1E+100) -> ValidationError (atomic)
        eng.create_account("nine99", {"USD": Decimal("9E+99")})
        eng.create_account("two99", {"USD": Decimal("2E+99")})
        with self.assertRaises(ValidationError):
            eng.execute_transfers(
                "overflow-add",
                [{"from": "two99", "to": "nine99", "amount": Decimal("2E+99"), "currency": "USD"}],
                {"two99": 0, "nine99": 0},
                T0,
            )
        self.assertEqual(eng.get_account("two99").balances[Currency.USD], Decimal("2E+99"))
        self.assertEqual(eng.get_account("nine99").balances[Currency.USD], Decimal("9E+99"))


class DailyLimitZeroRoundingAndQueryTests(unittest.TestCase):
    def test_daily_limit_zero_rounding_bypass_blocked_for_transfers_and_holds(self):
        eng = WalletEngine(base_currency="USD")
        eng.create_account("zero_lim", {"JPY": Decimal("10000")}, daily_limit=Decimal("0.00"))
        eng.create_account("pos_lim", {"JPY": Decimal("10000")}, daily_limit=Decimal("0.05"))
        eng.create_account("unlim", {"JPY": Decimal("10000")}, daily_limit=None)
        eng.create_account("bob")
        eng.set_exchange_rate("JPY", "USD", Decimal("0.004"), T0)

        # 1 JPY * 0.004 = 0.004 -> 0.00 USD: MUST be rejected for zero & positive limits!
        for acct in ("zero_lim", "pos_lim"):
            with self.assertRaises(ValidationError):
                eng.execute_transfers(
                    f"tx-{acct}",
                    [{"from": acct, "to": "bob", "amount": Decimal("1"), "currency": "JPY"}],
                    {acct: 0, "bob": 0},
                    T0,
                )
            with self.assertRaises(ValidationError):
                eng.create_hold(
                    f"hl-{acct}", acct, "bob", Decimal("1"), "JPY", 0, T0, T0 + timedelta(hours=1)
                )
            self.assertEqual(eng.get_account(acct).balances[Currency.JPY], Decimal("10000"))
            self.assertEqual(eng.get_daily_usage(acct, T0), Decimal("0.00"))
            self.assertEqual(eng.get_account(acct).version, 0)

        # Exact midpoint 1 JPY * 0.005 = 0.005 -> 0.00 USD under ROUND_HALF_EVEN -> rejected
        eng.set_exchange_rate("JPY", "USD", Decimal("0.005"), T0)
        with self.assertRaises(ValidationError):
            eng.execute_transfers(
                "tx-mid",
                [{"from": "pos_lim", "to": "bob", "amount": Decimal("1"), "currency": "JPY"}],
                {"pos_lim": 0, "bob": 0},
                T0,
            )

        # Just above midpoint: 1 JPY * 0.0051 = 0.0051 -> 0.01 USD -> accepted & charges 0.01 USD!
        eng.set_exchange_rate("JPY", "USD", Decimal("0.0051"), T0)
        for i in range(5):
            eng.execute_transfers(
                f"tx-ok-{i}",
                [{"from": "pos_lim", "to": "bob", "amount": Decimal("1"), "currency": "JPY"}],
                {"pos_lim": i, "bob": i},
                T0,
            )
        self.assertEqual(eng.get_daily_usage("pos_lim", T0), Decimal("0.05"))
        # 6th transfer hits daily_limit (0.06 > 0.05) -> DailyLimitExceededError
        with self.assertRaises(DailyLimitExceededError):
            eng.execute_transfers(
                "tx-over",
                [{"from": "pos_lim", "to": "bob", "amount": Decimal("1"), "currency": "JPY"}],
                {"pos_lim": 5, "bob": 5},
                T0,
            )

        # Unlimited account (daily_limit=None) is NOT rejected when base valuation rounds to 0
        eng.set_exchange_rate("JPY", "USD", Decimal("0.004"), T0)
        eng.execute_transfers(
            "tx-unlim",
            [{"from": "unlim", "to": "bob", "amount": Decimal("1"), "currency": "JPY"}],
            {"unlim": 0, "bob": 5},
            T0,
        )
        self.assertEqual(eng.get_account("unlim").balances[Currency.JPY], Decimal("9999"))

    def test_query_validation_and_unlimited_create_hold_without_base_rate(self):
        eng = WalletEngine(base_currency="USD")
        eng.create_account("alice", {"EUR": Decimal("100.00")})  # daily_limit=None
        eng.create_account("bob")

        # get_daily_usage validation & unknown account
        with self.assertRaises(ValidationError):
            eng.get_daily_usage(" alice", T0)
        with self.assertRaises(ValidationError):
            eng.get_daily_usage("alice", datetime(2026, 6, 1, 12, 0))
        with self.assertRaises(AccountNotFoundError):
            eng.get_daily_usage("ghost", T0)

        # create_hold with daily_limit=None does NOT require EUR->USD rate; daily_limit_amount == 0.00
        h = eng.create_hold(
            "hl-eur", "alice", "bob", Decimal("40.00"), "EUR", 0, T0, T0 + timedelta(hours=1)
        )
        self.assertEqual(h.hold.daily_limit_amount, Decimal("0.00"))
        self.assertEqual(h.hold.remaining_daily_limit_amount, Decimal("0.00"))

        # expire_holds rejects naive timestamp and works cleanly on FROZEN accounts
        with self.assertRaises(ValidationError):
            eng.expire_holds(datetime(2026, 6, 1, 14, 0))
        eng.set_account_status("alice", AccountStatus.FROZEN, 1)
        expired = eng.expire_holds(T0 + timedelta(hours=1))
        self.assertEqual(len(expired), 1)
        self.assertEqual(eng.get_account("alice").held_balances[Currency.EUR], Decimal("0.00"))
        self.assertEqual(eng.get_account("alice").version, 3)


class HoldRetryAndPartialHoldTests(unittest.TestCase):
    def test_create_hold_idempotent_retry_after_hold_expiration_and_canonical_equivalence(self):
        ttl = timedelta(hours=24)
        eng = WalletEngine(idempotency_ttl=ttl)
        eng.create_account("alice", {"USD": Decimal("100.00")}, daily_limit=Decimal("80.00"))
        eng.create_account("bob")

        exp = T0 + timedelta(minutes=10)
        r1 = eng.create_hold(
            "hk-1", "alice", "bob", Decimal("30.0"), "USD", 0, T0, exp
        )
        self.assertFalse(r1.replayed)
        rec = eng.get_idempotency_record("hk-1")
        self.assertEqual(
            dict(rec.metadata),
            {"hold_id": "H-1", "from_account": "alice", "to_account": "bob"},
        )

        # 1. Retry before hold expiration with canonical equivalents (target_currency, trailing zeros, +02:00 offset)
        t_before = (T0 + timedelta(minutes=5)).astimezone(timezone(timedelta(hours=2)))
        exp_plus2 = exp.astimezone(timezone(timedelta(hours=2)))
        r2 = eng.create_hold(
            "hk-1",
            "alice",
            "bob",
            Decimal("30.00"),
            Currency.USD,
            0,
            t_before,
            exp_plus2,
            target_currency=Currency.USD,
        )
        self.assertTrue(r2.replayed)
        self.assertEqual(r2.hold, r1.hold)

        # 2. Retry AFTER hold expiration (T0 + 15m > exp) but BEFORE idempotency TTL -> MUST replay!
        t_after_hold = T0 + timedelta(minutes=15)
        r3 = eng.create_hold("hk-1", "alice", "bob", Decimal("30.00"), "USD", 0, t_after_hold, exp)
        self.assertTrue(r3.replayed)
        self.assertEqual(r3.hold, r1.hold)
        self.assertEqual(len(eng.get_holds()), 1)
        self.assertEqual(eng.get_account("alice").version, 1)
        self.assertEqual(eng.get_daily_usage("alice", T0), Decimal("30.00"))

        # 3. Active key with DIFFERENT payload:
        #    - valid expires_at -> IdempotencyConflictError
        #    - invalid expires_at <= timestamp -> ValidationError (validation precedes conflict)
        with self.assertRaises(IdempotencyConflictError):
            eng.create_hold(
                "hk-1", "alice", "bob", Decimal("31.00"), "USD", 0, t_after_hold, t_after_hold + timedelta(minutes=5)
            )
        with self.assertRaises(ValidationError):
            eng.create_hold(
                "hk-1", "alice", "bob", Decimal("31.00"), "USD", 0, t_after_hold, exp
            )

        # 4. After idempotency TTL: old expires_at <= timestamp -> ValidationError; valid new hold succeeds!
        t_after_ttl = T0 + ttl
        with self.assertRaises(ValidationError):
            eng.create_hold("hk-1", "alice", "bob", Decimal("30.00"), "USD", 1, t_after_ttl, exp)
        r4 = eng.create_hold(
            "hk-1", "alice", "bob", Decimal("20.00"), "USD", 1, t_after_ttl, t_after_ttl + timedelta(minutes=10)
        )
        self.assertFalse(r4.replayed)
        self.assertEqual(r4.hold.hold_id, "H-2")

    def test_release_hold_replay_conflict_and_metadata_across_operations(self):
        ttl = timedelta(minutes=10)
        eng = WalletEngine(idempotency_ttl=ttl)
        eng.create_account("alice", {"USD": Decimal("100.00")})
        eng.create_account("bob")
        exp = T0 + timedelta(hours=1)
        eng.create_hold("h1", "alice", "bob", Decimal("40.00"), "USD", 0, T0, exp)

        rel1 = eng.release_hold("rel-k", "H-1", 1, T0 + timedelta(minutes=1))
        self.assertFalse(rel1.replayed)
        rel_rec = eng.get_idempotency_record("rel-k")
        self.assertEqual(
            dict(rel_rec.metadata),
            {"hold_id": "H-1", "from_account": "alice", "amount": Decimal("40.00")},
        )

        # Replay within TTL
        rel2 = eng.release_hold("rel-k", "H-1", 1, T0 + timedelta(minutes=5))
        self.assertTrue(rel2.replayed)
        self.assertEqual(rel2.hold, rel1.hold)

        # Conflict within TTL (different expected_version or different amount)
        with self.assertRaises(IdempotencyConflictError):
            eng.release_hold("rel-k", "H-1", 2, T0 + timedelta(minutes=5))
        with self.assertRaises(IdempotencyConflictError):
            eng.release_hold("rel-k", "H-1", 1, T0 + timedelta(minutes=5), amount=Decimal("10.00"))

        # After TTL: runs fresh -> HoldStateError (already RELEASED)
        with self.assertRaises(HoldStateError):
            eng.release_hold("rel-k", "H-1", 1, T0 + timedelta(minutes=11))

    def test_partial_capture_partial_release_and_cross_day_expiration(self):
        eng = WalletEngine(base_currency="USD")
        eng.create_account("alice", {"EUR": Decimal("100.00")}, daily_limit=Decimal("200.00"))
        eng.create_account("merchant")
        day1 = datetime(2026, 6, 1, 23, 50, 0, tzinfo=timezone.utc)
        exp = datetime(2026, 6, 1, 23, 55, 0, tzinfo=timezone.utc)
        day2 = datetime(2026, 6, 2, 0, 5, 0, tzinfo=timezone.utc)
        eng.set_exchange_rate("EUR", "USD", Decimal("1.105"), day1)

        h = eng.create_hold(
            "ph-1", "alice", "merchant", Decimal("100.00"), "EUR", 0, day1, exp, target_currency="USD"
        )
        self.assertEqual(h.hold.remaining_amount, Decimal("100.00"))
        self.assertEqual(h.hold.daily_limit_amount, Decimal("110.50"))
        self.assertEqual(h.hold.remaining_daily_limit_amount, Decimal("110.50"))

        # Rate changes sharply; partial capture MUST still use snapshotted 1.105!
        eng.set_exchange_rate("EUR", "USD", Decimal("1.50"), day1 + timedelta(seconds=30))
        c1 = eng.capture_hold(
            "pc-1", "H-1", {"alice": 1, "merchant": 0}, day1 + timedelta(minutes=1), amount=Decimal("40.00")
        )
        self.assertEqual(c1.hold.status, HoldStatus.ACTIVE)
        self.assertIsNone(c1.hold.resolved_at)
        self.assertEqual(c1.hold.captured_amount, Decimal("40.00"))
        self.assertEqual(c1.hold.remaining_amount, Decimal("60.00"))
        self.assertEqual(c1.hold.captured_target_amount, Decimal("44.20"))
        self.assertEqual(c1.hold.captured_daily_limit_amount, Decimal("44.20"))
        self.assertEqual(c1.hold.remaining_daily_limit_amount, Decimal("66.30"))
        self.assertEqual(c1.entry.source_amount, Decimal("40.00"))
        self.assertEqual(c1.entry.target_amount, Decimal("44.20"))
        self.assertEqual(c1.entry.exchange_rate, Decimal("1.105"))
        self.assertEqual(eng.get_daily_usage("alice", day1), Decimal("110.50"))
        self.assertEqual(
            dict(eng.get_idempotency_record("pc-1").metadata),
            {"hold_id": "H-1", "accounts": ("alice", "merchant"), "amount": Decimal("40.00")},
        )

        # Replay partial capture with canonical equivalent Decimal("40.0")
        c1_rep = eng.capture_hold(
            "pc-1", "H-1", {"alice": 1, "merchant": 0}, day1 + timedelta(minutes=2), amount=Decimal("40.0")
        )
        self.assertTrue(c1_rep.replayed)
        self.assertEqual(c1_rep.entry, c1.entry)

        # Partial release of 20.00 EUR refunds proportional 22.10 USD on Day 1
        r1 = eng.release_hold("pr-1", "H-1", 2, day1 + timedelta(minutes=2), amount=Decimal("20.00"))
        self.assertEqual(r1.hold.status, HoldStatus.ACTIVE)
        self.assertEqual(r1.hold.released_amount, Decimal("20.00"))
        self.assertEqual(r1.hold.remaining_amount, Decimal("40.00"))
        self.assertEqual(r1.hold.remaining_daily_limit_amount, Decimal("44.20"))
        self.assertEqual(eng.get_daily_usage("alice", day1), Decimal("88.40"))
        self.assertEqual(eng.get_account("alice").held_balances[Currency.EUR], Decimal("40.00"))

        # Exceeding remaining 40.00 EUR fails atomically
        with self.assertRaises(ValidationError):
            eng.capture_hold(
                "pc-over", "H-1", {"alice": 3, "merchant": 1}, day1 + timedelta(minutes=3), amount=Decimal("40.01")
            )
        with self.assertRaises(ValidationError):
            eng.release_hold("pr-over", "H-1", 3, day1 + timedelta(minutes=3), amount=Decimal("40.01"))

        # Day 2 spend before expiration
        eng.execute_transfers(
            "d2-tx",
            [{"from": "alice", "to": "merchant", "amount": Decimal("10.00"), "currency": "EUR"}],
            {"alice": 3, "merchant": 1},
            day2,
        )
        self.assertEqual(eng.get_daily_usage("alice", day2), Decimal("15.00"))

        # The Day 2 transfer lazily expired the remaining 40.00 EUR (refunding the
        # remaining 44.20 USD to Day 1 ONLY) inside its own commit; a later sweep is a no-op.
        self.assertEqual(eng.expire_holds(day2), ())
        expired = (eng.get_hold("H-1"),)
        self.assertEqual(expired[0].resolved_at, day2)
        self.assertEqual(eng.get_account("alice").version, 4)
        self.assertEqual(expired[0].status, HoldStatus.EXPIRED)
        self.assertEqual(expired[0].remaining_amount, Decimal("0.00"))
        self.assertEqual(expired[0].remaining_daily_limit_amount, Decimal("0.00"))
        self.assertEqual(expired[0].captured_amount, Decimal("40.00"))
        self.assertEqual(expired[0].released_amount, Decimal("20.00"))
        self.assertEqual(eng.get_daily_usage("alice", day1), Decimal("44.20"))
        self.assertEqual(eng.get_daily_usage("alice", day2), Decimal("15.00"))
        self.assertEqual(eng.get_account("alice").balances[Currency.EUR], Decimal("50.00"))
        self.assertEqual(eng.get_account("alice").held_balances[Currency.EUR], Decimal("0.00"))

    def test_multiple_partial_captures_exact_remainder_reconciliation_and_close_with_hold(self):
        eng = WalletEngine(base_currency="USD")
        eng.create_account("alice", {"EUR": Decimal("3.00")}, daily_limit=Decimal("10.00"))
        eng.create_account("merchant")
        eng.set_exchange_rate("EUR", "USD", Decimal("1.006"), T0)
        exp = T0 + timedelta(hours=1)

        # 3.00 EUR * 1.006 = 3.018 -> 3.02 USD daily limit reserved
        h = eng.create_hold(
            "h3", "alice", "merchant", Decimal("3.00"), "EUR", 0, T0, exp, target_currency="USD"
        )
        self.assertEqual(h.hold.daily_limit_amount, Decimal("3.02"))

        # Cannot close alice while hold is active
        with self.assertRaises(AccountStatusError):
            eng.set_account_status("alice", AccountStatus.CLOSED, 1)

        # Three partial captures of 1.00 EUR each:
        # 1st: prop_dl = 1.01 -> rem = 2.01
        # 2nd: prop_dl = 1.01 -> rem = 1.00
        # 3rd (final): exact remainder = 1.00 -> rem = 0.00, total captured_dl == 3.02!
        c1 = eng.capture_hold("c1", "H-1", {"alice": 1, "merchant": 0}, T0 + timedelta(minutes=1), amount=Decimal("1.00"))
        c2 = eng.capture_hold("c2", "H-1", {"alice": 2, "merchant": 1}, T0 + timedelta(minutes=2), amount=Decimal("1.00"))
        c3 = eng.capture_hold("c3", "H-1", {"alice": 3, "merchant": 2}, T0 + timedelta(minutes=3), amount=Decimal("1.00"))
        self.assertEqual(c1.hold.status, HoldStatus.ACTIVE)
        self.assertEqual(c2.hold.status, HoldStatus.ACTIVE)
        self.assertEqual(c3.hold.status, HoldStatus.CAPTURED)
        self.assertEqual(c3.hold.captured_daily_limit_amount, Decimal("3.02"))
        self.assertEqual(c3.hold.remaining_daily_limit_amount, Decimal("0.00"))
        self.assertEqual(eng.get_daily_usage("alice", T0), Decimal("3.02"))
        self.assertEqual(eng.get_account("alice").balances[Currency.EUR], Decimal("0.00"))
        self.assertEqual(eng.get_account("alice").held_balances[Currency.EUR], Decimal("0.00"))

        # Now alice has zero balance and zero active holds -> CLOSED succeeds!
        closed = eng.set_account_status("alice", AccountStatus.CLOSED, 4)
        self.assertEqual(closed.status, AccountStatus.CLOSED)

    def test_partial_capture_zero_rounding_and_bad_precision_rejected(self):
        eng = WalletEngine(base_currency="USD")
        eng.create_account("alice", {"JPY": Decimal("100")})
        eng.create_account("merchant")
        eng.set_exchange_rate("JPY", "USD", Decimal("0.006"), T0)
        eng.set_exchange_rate("JPY", "EUR", Decimal("0.004"), T0)
        # 10 JPY * 0.004 = 0.04 EUR (valid hold)
        eng.create_hold(
            "h-jpy", "alice", "merchant", Decimal("10"), "JPY", 0, T0, T0 + timedelta(hours=1), target_currency="EUR"
        )
        # Partial capture of 1 JPY -> 0.004 -> 0.00 EUR -> ValidationError (atomic)
        with self.assertRaises(ValidationError):
            eng.capture_hold("c-zero", "H-1", {"alice": 1, "merchant": 0}, T0 + timedelta(minutes=1), amount=Decimal("1"))
        # Fractional JPY precision rejected
        with self.assertRaises(ValidationError):
            eng.capture_hold("c-prec", "H-1", {"alice": 1, "merchant": 0}, T0 + timedelta(minutes=1), amount=Decimal("2.5"))
        # Finalize via partial capture of 5 JPY + full release of remaining 5 JPY
        c = eng.capture_hold("c-ok", "H-1", {"alice": 1, "merchant": 0}, T0 + timedelta(minutes=2), amount=Decimal("5"))
        self.assertEqual(c.entry.target_amount, Decimal("0.02"))
        rel = eng.release_hold("r-rem", "H-1", 2, T0 + timedelta(minutes=3))
        self.assertEqual(rel.hold.status, HoldStatus.RELEASED)
        self.assertEqual(rel.hold.released_amount, Decimal("5"))
        self.assertEqual(rel.hold.captured_amount, Decimal("5"))
        self.assertEqual(rel.hold.remaining_amount, Decimal("0"))


# ---------------------------------------------------------------------------
# 8. Legacy seeded randomized invariant checker (6,000 steps).
#    NOT an oracle: it tolerates WalletError outcomes without predicting them and runs the
#    full invariant set every 10th step. The independent shadow oracle that predicts every
#    outcome and compares full state after every step lives in tests/test_wallet_oracle.py.
# ---------------------------------------------------------------------------


class PropertyAndRandomizedInvariantTests(unittest.TestCase):
    @staticmethod
    def _oracle_convert_usd(amount: Decimal, rate: Decimal) -> Decimal:
        with localcontext() as ctx:
            ctx.prec = 250
            return (amount * rate.normalize()).quantize(Decimal("0.01"), rounding=ROUND_HALF_EVEN)

    def _assert_all_invariants(
        self, eng, initial_balances, account_ids, seen_days, transfer_daily_usage
    ):
        # 1 & 2. Non-negative balances, held <= balance, available == balance - held, no floats
        snaps = {aid: eng.get_account(aid) for aid in account_ids}
        holds = eng.get_holds()
        ledger = eng.get_ledger()

        # Ledger contiguous 1..N
        self.assertEqual([e.number for e in ledger], list(range(1, len(ledger) + 1)))

        # Reconcile held balances from ACTIVE holds' remaining_amount
        expected_held = {aid: {c: Decimal(0) for c in Currency} for aid in account_ids}
        for h in holds:
            self.assertNotIsInstance(h.source_amount, float)
            self.assertNotIsInstance(h.target_amount, float)
            self.assertNotIsInstance(h.exchange_rate, float)
            self.assertGreaterEqual(h.remaining_amount, Decimal(0))
            self.assertGreaterEqual(h.remaining_daily_limit_amount, Decimal(0))
            if h.status is HoldStatus.ACTIVE:
                self.assertEqual(
                    h.captured_amount + h.released_amount + h.remaining_amount,
                    h.source_amount,
                )
                expected_held[h.from_account][h.source_currency] += h.remaining_amount
            else:
                self.assertEqual(h.remaining_amount, Decimal(0))
                self.assertEqual(h.remaining_daily_limit_amount, Decimal(0))
                self.assertLessEqual(h.captured_amount + h.released_amount, h.source_amount)

        for aid, snap in snaps.items():
            for c in Currency:
                bal = snap.balances[c]
                hld = snap.held_balances[c]
                avl = snap.available_balances[c]
                self.assertIsInstance(bal, Decimal)
                self.assertIsInstance(hld, Decimal)
                self.assertIsInstance(avl, Decimal)
                self.assertGreaterEqual(bal, Decimal(0))
                self.assertGreaterEqual(hld, Decimal(0))
                self.assertGreaterEqual(avl, Decimal(0))
                self.assertEqual(hld, expected_held[aid][c])
                self.assertEqual(avl, bal - hld)

        # Reconcile balances from initial_balances + ledger replay
        reconciled = {aid: dict(initial_balances[aid]) for aid in account_ids}
        fx_in = {c: Decimal(0) for c in Currency}
        fx_out = {c: Decimal(0) for c in Currency}
        for e in ledger:
            self.assertIsInstance(e.source_amount, Decimal)
            self.assertIsInstance(e.target_amount, Decimal)
            self.assertIsInstance(e.exchange_rate, Decimal)
            reconciled[e.from_account][e.source_currency] -= e.source_amount
            reconciled[e.to_account][e.target_currency] += e.target_amount
            self.assertEqual(reconciled[e.from_account][e.source_currency], e.from_balance_after)
            self.assertEqual(reconciled[e.to_account][e.target_currency], e.to_balance_after)
            self.assertGreaterEqual(reconciled[e.from_account][e.source_currency], Decimal(0))
            if e.source_currency != e.target_currency:
                fx_out[e.source_currency] += e.source_amount
                fx_in[e.target_currency] += e.target_amount

        for aid in account_ids:
            for c in Currency:
                self.assertEqual(snaps[aid].balances[c], reconciled[aid][c])

        # Conservation per currency accounting for FX inflows/outflows
        for c in Currency:
            init_total = sum(initial_balances[aid][c] for aid in account_ids)
            curr_total = sum(snaps[aid].balances[c] for aid in account_ids)
            self.assertEqual(curr_total, init_total + fx_in[c] - fx_out[c])

        # Exact daily usage reconciliation:
        # tracked outgoing TRANSFER base-equivalents + sum(captured_dl + remaining_dl) per hold
        for aid in account_ids:
            for d in seen_days:
                dt = datetime(d.year, d.month, d.day, 12, 0, tzinfo=timezone.utc)
                usage = eng.get_daily_usage(aid, dt)
                self.assertIsInstance(usage, Decimal)
                self.assertGreaterEqual(usage, Decimal(0))
                hold_contrib = sum(
                    (
                        h.captured_daily_limit_amount + h.remaining_daily_limit_amount
                        for h in holds
                        if h.from_account == aid and h.daily_limit_day == d
                    ),
                    Decimal("0.00"),
                )
                expected_usage = transfer_daily_usage.get((aid, d), Decimal("0.00")) + hold_contrib
                self.assertEqual(usage, expected_usage)

    def test_deterministic_random_sequences_preserve_all_invariants(self):
        # 4 reproducible seeds x 1,500 steps = 6,000 deterministic operation steps
        currencies = list(Currency)
        total_steps = 0
        for seed in (42, 1337, 20261201, 20261203):
            rng = random.Random(seed)
            eng = WalletEngine(base_currency=Currency.USD, idempotency_ttl=timedelta(minutes=30))
            account_ids = ["a", "b", "c", "d", "e"]
            initial_balances = {}
            for aid in account_ids:
                if aid == "e":
                    # Start one zero-balance account to exercise CLOSED transitions
                    init = {
                        Currency.USD: Decimal("0.00"),
                        Currency.EUR: Decimal("0.00"),
                        Currency.GBP: Decimal("0.00"),
                        Currency.JPY: Decimal("0"),
                        Currency.KWD: Decimal("0.000"),
                    }
                else:
                    init = {
                        Currency.USD: Decimal(rng.randint(30, 200)).quantize(Decimal("0.01")),
                        Currency.EUR: Decimal(rng.randint(30, 200)).quantize(Decimal("0.01")),
                        Currency.GBP: Decimal("0.00"),
                        Currency.JPY: Decimal(rng.randint(0, 3000)),
                        Currency.KWD: Decimal(rng.randint(0, 40)).quantize(Decimal("0.001")),
                    }
                limit = (
                    Decimal(rng.choice([80, 150, 300])).quantize(Decimal("0.01"))
                    if rng.random() < 0.70
                    else None
                )
                eng.create_account(aid, init, daily_limit=limit)
                initial_balances[aid] = init

            now = T0
            for c1 in currencies:
                for c2 in currencies:
                    if c1 != c2:
                        rate = Decimal(rng.randint(50, 200)) / Decimal(100)
                        eng.set_exchange_rate(c1, c2, rate, now)

            seen_days = {now.date()}
            committed_ops: list[tuple] = []
            transfer_daily_usage: dict[tuple[str, date], Decimal] = {}

            def record_transfer_usage(receipt):
                if receipt.replayed:
                    return
                day = receipt.timestamp.date()
                for entry in receipt.entries:
                    if entry.source_currency == Currency.USD:
                        base_amt = entry.source_amount
                    else:
                        r = eng.get_exchange_rate(entry.source_currency, Currency.USD).rate
                        base_amt = self._oracle_convert_usd(entry.source_amount, r)
                    k = (entry.from_account, day)
                    transfer_daily_usage[k] = transfer_daily_usage.get(k, Decimal("0.00")) + base_amt

            for step in range(1500):
                total_steps += 1
                now = now + timedelta(minutes=rng.choice([0, 2, 10, 25, 90, 480]))
                seen_days.add(now.date())
                op = rng.choice(
                    [
                        "transfer",
                        "transfer",
                        "transfer_near_balance",
                        "create_hold",
                        "create_hold",
                        "capture_hold",
                        "capture_hold_partial",
                        "release_hold",
                        "release_hold_partial",
                        "expire_holds",
                        "set_rate",
                        "set_limit",
                        "set_status",
                        "replay",
                    ]
                )

                try:
                    if op == "transfer":
                        num_legs = rng.randint(1, 3)
                        legs = []
                        for _ in range(num_legs):
                            frm, to = rng.sample(account_ids, 2)
                            c_src = rng.choice([Currency.USD, Currency.EUR, Currency.JPY, Currency.KWD])
                            c_tgt = rng.choice([c_src, Currency.USD, Currency.EUR])
                            if c_src == Currency.JPY:
                                amt = Decimal(rng.randint(1, 400))
                            elif c_src == Currency.KWD:
                                amt = (Decimal(rng.randint(1, 4000)) / Decimal(1000)).quantize(
                                    Decimal("0.001")
                                )
                            else:
                                amt = (Decimal(rng.randint(1, 7000)) / Decimal(100)).quantize(
                                    Decimal("0.01")
                                )
                            legs.append(
                                {
                                    "from": frm,
                                    "to": to,
                                    "amount": amt,
                                    "currency": c_src,
                                    "target_currency": c_tgt,
                                }
                            )
                        parts = {a for leg in legs for a in (leg["from"], leg["to"])}
                        vers = {a: eng.get_account(a).version for a in parts}
                        key = f"tx-{seed}-{step}"
                        rec = eng.execute_transfers(key, legs, vers, now)
                        record_transfer_usage(rec)
                        committed_ops.append(("transfer", key, legs, vers))

                    elif op == "transfer_near_balance":
                        # Deliberately attempt transfers between available and total balance to stress held-funds isolation
                        frm, to = rng.sample(account_ids[:4], 2)
                        c_src = rng.choice([Currency.USD, Currency.EUR])
                        snap_f = eng.get_account(frm)
                        bal_f = snap_f.balances[c_src]
                        if bal_f > Decimal("0.00"):
                            amt = bal_f
                            vers = {frm: snap_f.version, to: eng.get_account(to).version}
                            key = f"txnb-{seed}-{step}"
                            legs = [
                                {
                                    "from": frm,
                                    "to": to,
                                    "amount": amt,
                                    "currency": c_src,
                                    "target_currency": c_src,
                                }
                            ]
                            rec = eng.execute_transfers(key, legs, vers, now)
                            record_transfer_usage(rec)
                            committed_ops.append(("transfer", key, legs, vers))

                    elif op == "create_hold":
                        frm, to = rng.sample(account_ids, 2)
                        c_src = rng.choice([Currency.USD, Currency.EUR])
                        c_tgt = rng.choice([c_src, Currency.USD, Currency.EUR])
                        amt = (Decimal(rng.randint(100, 6000)) / Decimal(100)).quantize(
                            Decimal("0.01")
                        )
                        exp = now + timedelta(minutes=rng.choice([10, 30, 120]))
                        ver = eng.get_account(frm).version
                        key = f"hl-{seed}-{step}"
                        eng.create_hold(
                            key, frm, to, amt, c_src, ver, now, exp, target_currency=c_tgt
                        )
                        committed_ops.append(("create_hold", key, frm, to, amt, c_src, ver, exp, c_tgt))

                    elif op in ("capture_hold", "capture_hold_partial"):
                        active = eng.get_holds(status=HoldStatus.ACTIVE)
                        if active:
                            h = rng.choice(active)
                            vers = {
                                h.from_account: eng.get_account(h.from_account).version,
                                h.to_account: eng.get_account(h.to_account).version,
                            }
                            cap_amt = None
                            if op == "capture_hold_partial" and h.remaining_amount > Decimal("0.02"):
                                half = (h.remaining_amount / Decimal("2")).quantize(
                                    Decimal("0.01"), rounding=ROUND_HALF_EVEN
                                )
                                if half > Decimal("0.00"):
                                    cap_amt = half
                            key = f"cap-{seed}-{step}"
                            eng.capture_hold(key, h.hold_id, vers, now, amount=cap_amt)
                            committed_ops.append(("capture_hold", key, h.hold_id, vers, cap_amt))

                    elif op in ("release_hold", "release_hold_partial"):
                        active = eng.get_holds(status=HoldStatus.ACTIVE)
                        if active:
                            h = rng.choice(active)
                            ver = eng.get_account(h.from_account).version
                            rel_amt = None
                            if op == "release_hold_partial" and h.remaining_amount > Decimal("0.02"):
                                half = (h.remaining_amount / Decimal("2")).quantize(
                                    Decimal("0.01"), rounding=ROUND_HALF_EVEN
                                )
                                if half > Decimal("0.00"):
                                    rel_amt = half
                            key = f"rel-{seed}-{step}"
                            eng.release_hold(key, h.hold_id, ver, now, amount=rel_amt)
                            committed_ops.append(("release_hold", key, h.hold_id, ver, rel_amt))

                    elif op == "expire_holds":
                        eng.expire_holds(now)

                    elif op == "set_rate":
                        c1, c2 = rng.sample(currencies, 2)
                        rate = Decimal(rng.randint(50, 250)) / Decimal(100)
                        eng.set_exchange_rate(c1, c2, rate, now)

                    elif op == "set_limit":
                        aid = rng.choice(account_ids)
                        new_lim = (
                            None
                            if rng.random() < 0.25
                            else Decimal(rng.choice([50, 120, 250])).quantize(Decimal("0.01"))
                        )
                        eng.set_daily_limit(aid, new_lim, eng.get_account(aid).version)

                    elif op == "set_status":
                        aid = rng.choice(account_ids)
                        st = rng.choice([AccountStatus.ACTIVE, AccountStatus.FROZEN, AccountStatus.CLOSED])
                        eng.set_account_status(aid, st, eng.get_account(aid).version)

                    elif op == "replay" and committed_ops:
                        entry = rng.choice(committed_ops)
                        kind = entry[0]
                        if kind == "transfer":
                            _, key, legs, vers = entry
                            rec = eng.execute_transfers(key, legs, vers, now)
                            record_transfer_usage(rec)
                        elif kind == "create_hold":
                            _, key, frm, to, amt, c_src, ver, exp, c_tgt = entry
                            eng.create_hold(key, frm, to, amt, c_src, ver, now, exp, target_currency=c_tgt)
                        elif kind == "capture_hold":
                            _, key, hid, vers, cap_amt = entry
                            eng.capture_hold(key, hid, vers, now, amount=cap_amt)
                        elif kind == "release_hold":
                            _, key, hid, ver, rel_amt = entry
                            eng.release_hold(key, hid, ver, now, amount=rel_amt)

                except WalletError:
                    pass

                # Full invariants every 10th step; core balance checks on every step.
                if step % 10 == 0 or step == 1499:
                    self._assert_all_invariants(
                        eng, initial_balances, account_ids, seen_days, transfer_daily_usage
                    )
                else:
                    # Fast per-step core balance/held/ledger checks on every single step
                    for aid in account_ids:
                        s = eng.get_account(aid)
                        for c in Currency:
                            self.assertGreaterEqual(s.balances[c], Decimal(0))
                            self.assertGreaterEqual(s.held_balances[c], Decimal(0))
                            self.assertGreaterEqual(s.available_balances[c], Decimal(0))
                            self.assertEqual(s.available_balances[c], s.balances[c] - s.held_balances[c])

            # Full end-of-seed invariant verification
            self._assert_all_invariants(
                eng, initial_balances, account_ids, seen_days, transfer_daily_usage
            )

        self.assertEqual(total_steps, 6000)


if __name__ == "__main__":
    unittest.main()
