"""Focused regression tests for the three financial defects found by the V2 audit.

R1  capture_hold mid-commit atomicity / cumulative captured-target overflow
R2  partial-release daily-limit rounding bypass
R3  Decimal idempotency fingerprint precision truncation

Every test exercises the public API only. The principal regression of each defect
fails against the pre-remediation implementation (commit e99a881) and passes against
the remediated reference solution.
"""

from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_EVEN, localcontext
from fractions import Fraction
import importlib
import itertools
import os
import sys
import unittest

sys.path.insert(
    0,
    os.path.join(os.path.dirname(__file__), "..", os.environ.get("IMPL", "solution")),
)
wallet = importlib.import_module("wallet")

AccountStatus = wallet.AccountStatus
AccountStatusError = wallet.AccountStatusError
Currency = wallet.Currency
DailyLimitExceededError = wallet.DailyLimitExceededError
HoldStatus = wallet.HoldStatus
IdempotencyConflictError = wallet.IdempotencyConflictError
ValidationError = wallet.ValidationError
VersionConflictError = wallet.VersionConflictError
WalletEngine = wallet.WalletEngine

T0 = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
MIN = timedelta(minutes=1)


def public_state(eng, account_ids, keys=(), days=(T0,)):
    """Capture every relevant piece of public state for exact before/after comparison."""
    return {
        "accounts": {aid: eng.get_account(aid) for aid in account_ids},
        "holds": eng.get_holds(),
        "ledger": eng.get_ledger(),
        "records": {k: eng.get_idempotency_record(k) for k in keys},
        "usage": {(aid, d): eng.get_daily_usage(aid, d) for aid in account_ids for d in days},
    }


def big(text):
    with localcontext() as ctx:
        ctx.prec = 300
        return Decimal(text)


def exact_sub(a, b):
    with localcontext() as ctx:
        ctx.prec = 300
        return a - b


MAX_AMOUNT = exact_sub(big("1E100"), Decimal("1"))  # 10^100 - 1, the largest integer amount


# Independent test-side valuation of a hold portion (Fraction arithmetic, no Decimal context).
def _round_half_even(frac, places):
    scaled = frac * (10 ** places)
    floor = scaled.numerator // scaled.denominator
    rem = scaled - floor
    if rem > Fraction(1, 2) or (rem == Fraction(1, 2) and floor % 2 == 1):
        floor += 1
    return Fraction(floor, 10 ** places)


def oracle_limit_value(amount, source_amount, reserved, rate, places=2):
    """V(x): 0 at 0, the snapshotted reservation at the full amount, otherwise the
    half-even valuation floored at one minor unit when capacity was reserved."""
    if amount == 0 or reserved == 0:
        return Fraction(0)
    if amount == source_amount:
        return Fraction(reserved)
    v = _round_half_even(Fraction(amount) * Fraction(rate), places)
    return v if v > 0 else Fraction(1, 10 ** places)


# ---------------------------------------------------------------------------
# R1. capture_hold atomicity and cumulative settlement
# ---------------------------------------------------------------------------


class CaptureAtomicityRegressionTests(unittest.TestCase):
    def _near_max_hold(self):
        """Hold whose per-capture rounding used to push cumulative target to 10^100.

        rate 2.5 USD->JPY, X = 5*10^99 - 1 (odd), a = 0.4X + 0.2 USD.
        a * 2.5 = X + 0.5 -> half-even rounds up to X + 1.
        Full hold 2a converts exactly to 2X + 1 = 10^100 - 1 JPY (the maximum).
        """
        with localcontext() as ctx:
            ctx.prec = 300
            x = Decimal(10) ** 100 / 2 - 1
            a = (Decimal("0.4") * x + Decimal("0.2")).quantize(Decimal("0.01"))
            total = a * 2
        eng = WalletEngine()
        eng.create_account("payer", {"USD": total})
        eng.create_account("shop")
        eng.create_account("sink")
        eng.set_exchange_rate("USD", "JPY", Decimal("2.5"), T0)
        h = eng.create_hold(
            "h", "payer", "shop", total, "USD", 0, T0, T0 + timedelta(hours=1),
            target_currency="JPY",
        )
        return eng, x, a, h.hold

    def test_r1_cumulative_target_cannot_exceed_snapshot_or_corrupt_state(self):
        # Principal R1 regression (fails on e99a881: ValidationError after partial mutation).
        eng, x, a, hold = self._near_max_hold()
        self.assertEqual(hold.target_amount, MAX_AMOUNT)

        c1 = eng.capture_hold("c1", "H-1", {"payer": 1, "shop": 0}, T0 + MIN, amount=a)
        self.assertEqual(c1.entry.target_amount, x + 1)
        # Receiver spends the first capture, so its balance is far below the bound.
        eng.execute_transfers(
            "drain",
            [{"from": "shop", "to": "sink", "amount": x + 1, "currency": "JPY"}],
            {"shop": 1, "sink": 0},
            T0 + 2 * MIN,
        )
        self.assertEqual(eng.get_account("shop").balances[Currency.JPY], Decimal("0"))

        before = public_state(eng, ["payer", "shop", "sink"], keys=("c1", "c2"))
        c2 = eng.capture_hold("c2", "H-1", {"payer": 2, "shop": 2}, T0 + 3 * MIN)
        # Exact-remainder reconciliation: final capture settles target_amount - captured.
        self.assertEqual(c2.entry.target_amount, x)
        self.assertEqual(c2.hold.status, HoldStatus.CAPTURED)
        self.assertEqual(c2.hold.captured_target_amount, hold.target_amount)
        self.assertEqual(c2.hold.captured_amount, hold.source_amount)
        self.assertEqual(c2.hold.remaining_amount, Decimal("0.00"))
        with localcontext() as ctx:
            ctx.prec = 300
            credited = sum(e.target_amount for e in eng.get_ledger() if e.hold_id == "H-1")
        self.assertEqual(credited, hold.target_amount)
        payer = eng.get_account("payer")
        self.assertEqual(payer.held_balances[Currency.USD], Decimal("0.00"))
        self.assertEqual(payer.balances[Currency.USD], Decimal("0.00"))
        self.assertEqual(payer.version, before["accounts"]["payer"].version + 1)

    def test_r1_failed_capture_after_partial_captures_leaves_all_state_identical(self):
        eng = WalletEngine()
        eng.create_account("payer", {"EUR": Decimal("90.00")}, daily_limit=Decimal("500.00"))
        # 10^100 - 29.01: after two 11.00 credits the receiver sits at 10^100 - 7.01.
        eng.create_account("shop", {"USD": exact_sub(big("1E100"), Decimal("29.01"))})
        eng.set_exchange_rate("EUR", "USD", Decimal("1.1"), T0)
        eng.create_hold("h", "payer", "shop", Decimal("90.00"), "EUR", 0, T0, T0 + timedelta(hours=1),
                        target_currency="USD")
        eng.capture_hold("c1", "H-1", {"payer": 1, "shop": 0}, T0 + MIN, amount=Decimal("10.00"))
        eng.capture_hold("c2", "H-1", {"payer": 2, "shop": 1}, T0 + 2 * MIN, amount=Decimal("10.00"))
        self.assertEqual(
            eng.get_account("shop").balances[Currency.USD], exact_sub(big("1E100"), Decimal("7.01"))
        )
        keys = ("c1", "c2", "c3")
        before = public_state(eng, ["payer", "shop"], keys=keys)
        # 10.00 EUR -> +11.00 USD and 6.37 EUR -> +7.01 USD (lands exactly on 10^100): rejected.
        for amount in (Decimal("10.00"), Decimal("6.37")):
            with self.subTest(amount=amount):
                with self.assertRaises(ValidationError):
                    eng.capture_hold("c3", "H-1", {"payer": 3, "shop": 2}, T0 + 4 * MIN, amount=amount)
                self.assertEqual(public_state(eng, ["payer", "shop"], keys=keys), before)
                self.assertIsNone(eng.get_idempotency_record("c3"))
        # Exact magnitude boundary: a credit landing on 10^100 - 0.01 is still accepted.
        ok = eng.capture_hold("c3", "H-1", {"payer": 3, "shop": 2}, T0 + 4 * MIN, amount=Decimal("6.36"))
        self.assertEqual(ok.entry.target_amount, Decimal("7.00"))
        self.assertEqual(ok.entry.to_balance_after, exact_sub(big("1E100"), Decimal("0.01")))

    def test_r1_rejections_after_partials_preserve_versions_usage_ledger_and_records(self):
        eng = WalletEngine()
        eng.create_account("payer", {"JPY": Decimal("1000")}, daily_limit=Decimal("10.00"))
        eng.create_account("shop")
        eng.set_exchange_rate("JPY", "USD", Decimal("0.0067"), T0)
        eng.set_exchange_rate("JPY", "EUR", Decimal("0.0061"), T0)
        eng.create_hold("h", "payer", "shop", Decimal("1000"), "JPY", 0, T0, T0 + timedelta(hours=1),
                        target_currency="EUR")
        eng.capture_hold("c1", "H-1", {"payer": 1, "shop": 0}, T0 + MIN, amount=Decimal("333"))
        eng.capture_hold("c2", "H-1", {"payer": 2, "shop": 1}, T0 + 2 * MIN, amount=Decimal("333"))
        keys = ("h", "c1", "c2", "bad")
        snap = lambda: public_state(eng, ["payer", "shop"], keys=keys)  # noqa: E731
        before = snap()
        failures = [
            (VersionConflictError, dict(expected={"payer": 2, "shop": 1})),
            (ValidationError, dict(expected={"payer": 3, "shop": 2}, amount=Decimal("335"))),
            (ValidationError, dict(expected={"payer": 3, "shop": 2}, amount=Decimal("1.5"))),
            (wallet.HoldExpiredError, dict(expected={"payer": 3, "shop": 2}, ts=T0 + timedelta(hours=1))),
        ]
        for exc, kw in failures:
            with self.subTest(exc=exc.__name__, kw=kw):
                with self.assertRaises(exc):
                    eng.capture_hold("bad", "H-1", kw["expected"], kw.get("ts", T0 + 3 * MIN),
                                     amount=kw.get("amount"))
                self.assertEqual(snap(), before)
        eng.set_account_status("payer", AccountStatus.FROZEN, 3)
        frozen = snap()
        with self.assertRaises(AccountStatusError):
            eng.capture_hold("bad", "H-1", {"payer": 4, "shop": 2}, T0 + 3 * MIN)
        self.assertEqual(snap(), frozen)

    def test_r1_full_capture_after_several_partials_reconciles_exactly(self):
        eng = WalletEngine()
        eng.create_account("payer", {"KWD": Decimal("10.000")}, daily_limit=Decimal("100.00"))
        eng.create_account("shop")
        eng.set_exchange_rate("KWD", "USD", Decimal("3.2575"), T0)
        eng.set_exchange_rate("KWD", "JPY", Decimal("491.7"), T0)
        h = eng.create_hold("h", "payer", "shop", Decimal("10.000"), "KWD", 0, T0,
                            T0 + timedelta(hours=1), target_currency="JPY").hold
        self.assertEqual(h.target_amount, Decimal("4917"))
        self.assertEqual(h.daily_limit_amount, Decimal("32.58"))  # 32.575 -> half-even 32.58
        parts = [Decimal("0.001"), Decimal("0.003"), Decimal("1.111"), Decimal("2.221")]
        cumulative = Decimal("0.000")
        credited = Decimal("0")
        ver = {"payer": 1, "shop": 0}
        for i, part in enumerate(parts):
            if part * Decimal("491.7") < Decimal("0.5") and cumulative == 0:
                with self.assertRaises(ValidationError):
                    eng.capture_hold(f"z{i}", "H-1", dict(ver), T0 + MIN, amount=part)
                continue
            c = eng.capture_hold(f"c{i}", "H-1", dict(ver), T0 + MIN, amount=part)
            ver = {"payer": ver["payer"] + 1, "shop": ver["shop"] + 1}
            cumulative += part
            credited += c.entry.target_amount
            # Cumulative settlement equals the half-even value of the cumulative amount.
            self.assertEqual(
                c.hold.captured_target_amount,
                (cumulative * Decimal("491.7")).quantize(Decimal("1"), rounding=ROUND_HALF_EVEN),
            )
            self.assertEqual(c.hold.captured_target_amount, credited)
        final = eng.capture_hold("final", "H-1", dict(ver), T0 + 2 * MIN)
        self.assertEqual(final.hold.status, HoldStatus.CAPTURED)
        self.assertEqual(final.hold.captured_target_amount, Decimal("4917"))
        self.assertEqual(credited + final.entry.target_amount, Decimal("4917"))
        self.assertEqual(final.hold.captured_daily_limit_amount, Decimal("32.58"))
        self.assertEqual(eng.get_daily_usage("payer", T0), Decimal("32.58"))


# ---------------------------------------------------------------------------
# R2. Partial-release daily-limit conservation
# ---------------------------------------------------------------------------


class DailyLimitConservationRegressionTests(unittest.TestCase):
    def _jpy_engine(self, limit="0.01", rate="0.006", balance="100"):
        eng = WalletEngine(base_currency="USD")
        eng.create_account("alice", {"JPY": Decimal(balance)}, daily_limit=Decimal(limit))
        eng.create_account("shop")
        eng.set_exchange_rate("JPY", "USD", Decimal(rate), T0)
        return eng

    def test_r2_exact_audit_scenario_release_then_capture_cannot_exceed_limit(self):
        # Principal R2 regression (fails on e99a881: releasing 1 JPY refunded 0.01 USD).
        eng = self._jpy_engine()
        h = eng.create_hold("h1", "alice", "shop", Decimal("2"), "JPY", 0, T0, T0 + timedelta(hours=1))
        self.assertEqual(h.hold.daily_limit_amount, Decimal("0.01"))
        self.assertEqual(eng.get_daily_usage("alice", T0), Decimal("0.01"))

        r = eng.release_hold("r1", "H-1", 1, T0 + MIN, amount=Decimal("1"))
        # The 1 JPY still capturable values at 0.01 USD: nothing is refunded.
        self.assertEqual(r.hold.remaining_daily_limit_amount, Decimal("0.01"))
        self.assertEqual(eng.get_daily_usage("alice", T0), Decimal("0.01"))

        # No capacity was manufactured: another hold is rejected.
        with self.assertRaises(DailyLimitExceededError):
            eng.create_hold("h2", "alice", "shop", Decimal("2"), "JPY", 2, T0 + 2 * MIN,
                            T0 + timedelta(hours=1))

        c = eng.capture_hold("c1", "H-1", {"alice": 2, "shop": 0}, T0 + 3 * MIN)
        self.assertEqual(c.hold.status, HoldStatus.CAPTURED)
        self.assertEqual(c.hold.captured_daily_limit_amount, Decimal("0.01"))
        self.assertEqual(eng.get_daily_usage("alice", T0), Decimal("0.01"))
        with self.assertRaises(DailyLimitExceededError):
            eng.execute_transfers(
                "t", [{"from": "alice", "to": "shop", "amount": Decimal("1"), "currency": "JPY"}],
                {"alice": 3, "shop": 1}, T0 + 4 * MIN,
            )

    def test_r2_repeated_cycles_cannot_spend_beyond_limit(self):
        eng = self._jpy_engine(limit="0.05")
        spent_jpy = Decimal("0")
        for cycle in range(10):
            ver = eng.get_account("alice").version
            try:
                h = eng.create_hold(f"h{cycle}", "alice", "shop", Decimal("2"), "JPY", ver,
                                    T0 + cycle * MIN, T0 + timedelta(hours=1))
            except DailyLimitExceededError:
                break
            hid = h.hold.hold_id
            eng.release_hold(f"r{cycle}", hid, ver + 1, T0 + cycle * MIN, amount=Decimal("1"))
            eng.capture_hold(f"c{cycle}", hid, {"alice": ver + 2, "shop": eng.get_account("shop").version},
                             T0 + cycle * MIN)
            spent_jpy += 1
        self.assertLessEqual(eng.get_daily_usage("alice", T0), Decimal("0.05"))
        # 0.006 USD per JPY valued at >= 0.01: at most 5 JPY may be spent.
        self.assertEqual(spent_jpy, Decimal("5"))

    def test_r2_every_capture_release_ordering_conserves_reservation(self):
        """Exhaustive: every ordering of unit captures/releases (with optional expiry)."""
        for rate in ("0.004", "0.005", "0.006", "0.0049", "0.015", "1.005"):
            for size in range(1, 6):
                for ops in itertools.product("CR", repeat=size):
                    for expire_at in range(size + 1):
                        with self.subTest(rate=rate, size=size, ops="".join(ops), expire_at=expire_at):
                            self._run_sequence(rate, size, ops, expire_at)

    def _run_sequence(self, rate, size, ops, expire_at):
        eng = self._jpy_engine(limit="1000.00", rate=rate)
        exp = T0 + timedelta(hours=1)
        if _round_half_even(Fraction(size) * Fraction(rate), 2) == 0:
            # A positive hold valued at zero under an active limit is rejected outright.
            with self.assertRaises(ValidationError):
                eng.create_hold("h", "alice", "shop", Decimal(size), "JPY", 0, T0, exp)
            self.assertEqual(eng.get_daily_usage("alice", T0), Decimal("0.00"))
            return
        h = eng.create_hold("h", "alice", "shop", Decimal(size), "JPY", 0, T0, exp).hold
        reserved = h.daily_limit_amount
        captured = 0
        released = 0
        prev_usage = reserved
        for i, op in enumerate(ops):
            if i == expire_at:
                eng.expire_holds(exp)
                break
            ver = eng.get_account("alice").version
            if op == "C":
                eng.capture_hold(f"k{i}", "H-1", {"alice": ver, "shop": eng.get_account("shop").version},
                                 T0 + MIN, amount=Decimal(1))
                captured += 1
            else:
                eng.release_hold(f"k{i}", "H-1", ver, T0 + MIN, amount=Decimal(1))
                released += 1
            usage = eng.get_daily_usage("alice", T0)
            hold = eng.get_hold("H-1")
            expected = oracle_limit_value(size - released, size, reserved, rate)
            self.assertEqual(Fraction(usage), expected)
            self.assertEqual(hold.captured_daily_limit_amount + hold.remaining_daily_limit_amount, usage)
            self.assertEqual(Fraction(hold.captured_daily_limit_amount),
                             oracle_limit_value(captured, size, reserved, rate))
            self.assertLessEqual(usage, prev_usage)  # refunds never negative
            self.assertLessEqual(usage, reserved)  # never more than reserved
            prev_usage = usage
        final = eng.get_hold("H-1")
        usage = eng.get_daily_usage("alice", T0)
        if final.status is not HoldStatus.ACTIVE:
            # Terminal: exactly the valuation of what was actually captured remains.
            self.assertEqual(Fraction(usage), oracle_limit_value(captured, size, reserved, rate))
            self.assertEqual(final.remaining_daily_limit_amount, Decimal("0.00"))
        # Total refunds are bounded by the original reservation.
        self.assertGreaterEqual(usage, Decimal("0.00"))
        self.assertGreaterEqual(reserved - usage, Decimal("0.00"))
        if captured:
            self.assertGreater(usage, Decimal("0.00"))  # a positive spend is never free

    def test_r2_snapshotted_rate_cross_day_and_precision_boundaries(self):
        eng = WalletEngine(base_currency="USD")
        eng.create_account("alice", {"KWD": Decimal("5.000")}, daily_limit=Decimal("20.00"))
        eng.create_account("shop")
        day1 = datetime(2026, 6, 1, 23, 50, tzinfo=timezone.utc)
        day2 = datetime(2026, 6, 2, 0, 10, tzinfo=timezone.utc)
        eng.set_exchange_rate("KWD", "USD", Decimal("3.255"), day1)
        h = eng.create_hold("h", "alice", "shop", Decimal("5.000"), "KWD", 0, day1,
                            day2 + timedelta(hours=1)).hold
        self.assertEqual(h.daily_limit_amount, Decimal("16.28"))  # 16.275 -> 16.28
        # Rate moves violently after creation: valuation keeps using 3.255.
        eng.set_exchange_rate("KWD", "USD", Decimal("100"), day1 + MIN)
        releases = [Decimal("0.001"), Decimal("0.001"), Decimal("0.003"), Decimal("1.995")]
        remaining = Decimal("5.000")
        for i, part in enumerate(releases):
            ver = eng.get_account("alice").version
            eng.release_hold(f"r{i}", "H-1", ver, day2, amount=part)  # released on Day 2
            remaining -= part
            expected = oracle_limit_value(remaining, Decimal("5.000"), h.daily_limit_amount, "3.255")
            self.assertEqual(Fraction(eng.get_daily_usage("alice", day1)), expected)
            self.assertEqual(eng.get_daily_usage("alice", day2), Decimal("0.00"))
        self.assertEqual(eng.get_daily_usage("alice", day1), Decimal("9.76"))  # 9.765 -> half-even 9.76
        ver = eng.get_account("alice").version
        eng.capture_hold("c", "H-1", {"alice": ver, "shop": 0}, day2, amount=Decimal("1.000"))
        self.assertEqual(eng.get_daily_usage("alice", day1), Decimal("9.76"))
        eng.expire_holds(day2 + timedelta(hours=1))
        self.assertEqual(eng.get_daily_usage("alice", day1), Decimal("3.26"))  # 3.255 -> 3.26
        self.assertEqual(eng.get_daily_usage("alice", day2), Decimal("0.00"))

    def test_r2_failed_release_does_not_change_usage(self):
        eng = self._jpy_engine(limit="1.00")
        eng.create_hold("h", "alice", "shop", Decimal("50"), "JPY", 0, T0, T0 + timedelta(hours=1))
        before = public_state(eng, ["alice", "shop"], keys=("h", "bad"))
        for kwargs, exc in (
            (dict(ver=0), VersionConflictError),
            (dict(ver=1, amount=Decimal("51")), ValidationError),
            (dict(ver=1, amount=Decimal("0.5")), ValidationError),
            (dict(ver=1, ts=T0 + timedelta(hours=1)), wallet.HoldExpiredError),
        ):
            with self.assertRaises(exc):
                eng.release_hold("bad", "H-1", kwargs["ver"], kwargs.get("ts", T0 + MIN),
                                 amount=kwargs.get("amount"))
            self.assertEqual(public_state(eng, ["alice", "shop"], keys=("h", "bad")), before)


# ---------------------------------------------------------------------------
# R3. Exact Decimal fingerprinting
# ---------------------------------------------------------------------------


LONG_INVALID = Decimal("10." + "0" * 260 + "1")


class FingerprintPrecisionRegressionTests(unittest.TestCase):
    def _engine(self):
        eng = WalletEngine()
        eng.create_account("alice", {"USD": Decimal("100.00")})
        eng.create_account("shop")
        eng.create_hold("h", "alice", "shop", Decimal("50.00"), "USD", 0, T0, T0 + timedelta(hours=1))
        return eng

    def test_r3_long_invalid_capture_amount_cannot_replay_valid_receipt(self):
        # Principal R3 regression (fails on e99a881: normalize() at prec 250 rounded to 10.00).
        eng = self._engine()
        eng.capture_hold("k", "H-1", {"alice": 1, "shop": 0}, T0 + MIN, amount=Decimal("10.00"))
        before = public_state(eng, ["alice", "shop"], keys=("k",))
        with self.assertRaises(ValidationError):
            eng.capture_hold("k", "H-1", {"alice": 1, "shop": 0}, T0 + 2 * MIN, amount=LONG_INVALID)
        self.assertEqual(public_state(eng, ["alice", "shop"], keys=("k",)), before)

    def test_r3_long_invalid_release_amount_cannot_replay_valid_receipt(self):
        eng = self._engine()
        eng.release_hold("k", "H-1", 1, T0 + MIN, amount=Decimal("10.00"))
        before = public_state(eng, ["alice", "shop"], keys=("k",))
        with self.assertRaises(ValidationError):
            eng.release_hold("k", "H-1", 1, T0 + 2 * MIN, amount=LONG_INVALID)
        self.assertEqual(public_state(eng, ["alice", "shop"], keys=("k",)), before)

    def test_r3_numerically_equal_representations_replay(self):
        equivalents = [
            Decimal("10"), Decimal("10.0"), Decimal("10.00"), Decimal("1E+1"), Decimal("1.0E+1"),
            Decimal("0.1E+2"), Decimal("10." + "0" * 300), Decimal("10" + "0" * 260 + "E-260"),
        ]
        eng = self._engine()
        first = eng.capture_hold("k", "H-1", {"alice": 1, "shop": 0}, T0 + MIN, amount=Decimal("10.00"))
        for value in equivalents:
            with self.subTest(value=str(value)[:40]):
                rep = eng.capture_hold("k", "H-1", {"alice": 1, "shop": 0}, T0 + 2 * MIN, amount=value)
                self.assertTrue(rep.replayed)
                self.assertEqual(rep.entry, first.entry)
        # A numerically different valid value conflicts.
        with self.assertRaises(IdempotencyConflictError):
            eng.capture_hold("k", "H-1", {"alice": 1, "shop": 0}, T0 + 2 * MIN, amount=Decimal("10.01"))
        self.assertEqual(len(eng.get_ledger()), 1)

    def test_r3_invalid_amounts_always_raise_validation_and_never_store(self):
        invalid = [
            LONG_INVALID,
            Decimal("10." + "0" * 300 + "5"),
            Decimal("1" * 260 + "E-250"),  # > 250 significant digits, 250 fractional digits
            Decimal("10.001"),  # beyond USD precision but within KWD scale
            Decimal("-10.00"),
            Decimal("0"),
            Decimal("-0"),
            Decimal("0E-5"),
            Decimal("1E+100"),
        ]
        for op in ("capture", "release"):
            eng = self._engine()
            if op == "capture":
                eng.capture_hold("k", "H-1", {"alice": 1, "shop": 0}, T0 + MIN, amount=Decimal("10.00"))
            else:
                eng.release_hold("k", "H-1", 1, T0 + MIN, amount=Decimal("10.00"))
            before = public_state(eng, ["alice", "shop"], keys=("k", "fresh"))
            for value in invalid:
                for key in ("k", "fresh"):
                    with self.subTest(op=op, key=key, value=str(value)[:40]):
                        with self.assertRaises(ValidationError):
                            if op == "capture":
                                eng.capture_hold(key, "H-1", {"alice": 1, "shop": 0}, T0 + 2 * MIN,
                                                 amount=value)
                            else:
                                eng.release_hold(key, "H-1", 1, T0 + 2 * MIN, amount=value)
                        self.assertEqual(public_state(eng, ["alice", "shop"], keys=("k", "fresh")), before)
                        self.assertIsNone(eng.get_idempotency_record("fresh"))

    def test_r3_jpy_hold_rejects_fractional_amount_before_replay(self):
        eng = WalletEngine()
        eng.create_account("alice", {"JPY": Decimal("100")})
        eng.create_account("shop")
        eng.create_hold("h", "alice", "shop", Decimal("50"), "JPY", 0, T0, T0 + timedelta(hours=1))
        eng.release_hold("k", "H-1", 1, T0 + MIN, amount=Decimal("10"))
        with self.assertRaises(ValidationError):
            eng.release_hold("k", "H-1", 1, T0 + 2 * MIN, amount=Decimal("10." + "0" * 255 + "1"))
        self.assertTrue(eng.release_hold("k", "H-1", 1, T0 + 2 * MIN, amount=Decimal("10.000")).replayed)


if __name__ == "__main__":
    unittest.main()
