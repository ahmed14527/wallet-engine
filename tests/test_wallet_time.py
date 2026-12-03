"""Lazy (on-demand) expiration semantics and IANA-zone / DST daily-limit accounting.

The DST tests use a real ``zoneinfo.ZoneInfo`` built from an embedded TZif blob that
carries the POSIX rule ``EST5EDT,M3.2.0,M11.1.0`` (the current US Eastern rule), so they
run deterministically on any machine, with or without a system tz database. When the
system database is available, the same assertions also run against
``ZoneInfo("America/New_York")``.
"""

from datetime import date, datetime, timedelta, timezone, tzinfo
from decimal import Decimal
import importlib
import io
import os
import struct
import sys
import unittest
import zoneinfo

sys.path.insert(
    0,
    os.path.join(os.path.dirname(__file__), "..", os.environ.get("IMPL", "solution")),
)
wallet = importlib.import_module("wallet")

Currency = wallet.Currency
HoldStatus = wallet.HoldStatus
WalletEngine = wallet.WalletEngine
ValidationError = wallet.ValidationError
InsufficientFundsError = wallet.InsufficientFundsError
DailyLimitExceededError = wallet.DailyLimitExceededError
HoldExpiredError = wallet.HoldExpiredError

T0 = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
US = timedelta(microseconds=1)
UTC = timezone.utc


def _tzif_with_rule(std_offset_seconds, abbr, posix_rule):
    """Minimal TZif v2 file: no explicit transitions, rule given by the POSIX footer."""
    ab = abbr.encode() + b"\0"

    def block():
        header = b"TZif2" + b"\0" * 15 + struct.pack(">6l", 0, 0, 0, 0, 1, len(ab))
        return header + struct.pack(">lBB", std_offset_seconds, 0, 0) + ab

    return block() + block() + b"\n" + posix_rule.encode() + b"\n"


EASTERN = zoneinfo.ZoneInfo.from_file(
    io.BytesIO(_tzif_with_rule(-5 * 3600, "EST", "EST5EDT,M3.2.0,M11.1.0")), key="Test/Eastern"
)


def _system_new_york():
    try:
        return zoneinfo.ZoneInfo("America/New_York")
    except (zoneinfo.ZoneInfoNotFoundError, ValueError, OSError):
        return None


def utc(*args):
    return datetime(*args, tzinfo=UTC)


class LazyExpirationTests(unittest.TestCase):
    def _engine(self):
        eng = WalletEngine()
        eng.create_account("a", {"USD": Decimal("100.00")}, daily_limit=Decimal("100.00"))
        eng.create_account("b")
        self.exp = T0 + timedelta(minutes=10)
        eng.create_hold("h", "a", "b", Decimal("80.00"), "USD", 0, T0, self.exp)
        return eng

    def test_transfer_at_exact_expiry_lazily_expires_and_commits_once(self):
        eng = self._engine()
        rec = eng.execute_transfers(
            "t", [{"from": "a", "to": "b", "amount": Decimal("50.00"), "currency": "USD"}],
            {"a": 1, "b": 0}, self.exp,
        )
        hold = eng.get_hold("H-1")
        self.assertEqual(hold.status, HoldStatus.EXPIRED)
        self.assertEqual(hold.resolved_at, self.exp)
        self.assertEqual(hold.remaining_amount, Decimal("0.00"))
        a = eng.get_account("a")
        self.assertEqual(a.version, 2)  # one bump for the whole commit
        self.assertEqual(a.held_balances[Currency.USD], Decimal("0.00"))
        self.assertEqual(rec.accounts[0].held_balances[Currency.USD], Decimal("0.00"))
        self.assertEqual(eng.get_daily_usage("a", T0), Decimal("50.00"))  # 80 refunded, 50 spent
        self.assertEqual(eng.expire_holds(self.exp + timedelta(days=1)), ())

    def test_one_microsecond_before_expiry_hold_still_reserves(self):
        eng = self._engine()
        with self.assertRaises(InsufficientFundsError):
            eng.execute_transfers(
                "t", [{"from": "a", "to": "b", "amount": Decimal("50.00"), "currency": "USD"}],
                {"a": 1, "b": 0}, self.exp - US,
            )
        self.assertEqual(eng.get_hold("H-1").status, HoldStatus.ACTIVE)

    def test_failed_operation_rolls_back_its_lazy_expiration(self):
        eng = self._engine()
        before = (eng.get_account("a"), eng.get_holds(), eng.get_daily_usage("a", T0))
        with self.assertRaises(InsufficientFundsError):
            eng.execute_transfers(
                "t", [{"from": "a", "to": "b", "amount": Decimal("100.01"), "currency": "USD"}],
                {"a": 1, "b": 0}, self.exp,
            )
        self.assertEqual((eng.get_account("a"), eng.get_holds(), eng.get_daily_usage("a", T0)), before)
        self.assertEqual(eng.get_hold("H-1").status, HoldStatus.ACTIVE)
        with self.assertRaises(wallet.VersionConflictError):  # version check precedes expiry
            eng.create_hold("x", "a", "b", Decimal("1.00"), "USD", 0, self.exp, self.exp + US)
        self.assertEqual(eng.get_hold("H-1").status, HoldStatus.ACTIVE)

    def test_idempotent_replay_never_triggers_expiration(self):
        eng = WalletEngine(idempotency_ttl=timedelta(hours=2))
        eng.create_account("a", {"USD": Decimal("100.00")})
        eng.create_account("b")
        legs = [{"from": "a", "to": "b", "amount": Decimal("5.00"), "currency": "USD"}]
        eng.execute_transfers("t", legs, {"a": 0, "b": 0}, T0)
        eng.create_hold("h", "a", "b", Decimal("10.00"), "USD", 1, T0, T0 + timedelta(minutes=5))
        rep = eng.execute_transfers("t", legs, {"a": 0, "b": 0}, T0 + timedelta(hours=1))
        self.assertTrue(rep.replayed)
        self.assertEqual(eng.get_hold("H-1").status, HoldStatus.ACTIVE)
        self.assertEqual(eng.get_account("a").version, 2)

    def test_create_capture_and_release_expire_sibling_holds(self):
        eng = WalletEngine()
        eng.create_account("a", {"USD": Decimal("100.00")})
        eng.create_account("b", {"USD": Decimal("10.00")})
        short = T0 + timedelta(minutes=1)
        long = T0 + timedelta(hours=1)
        eng.create_hold("h1", "a", "b", Decimal("60.00"), "USD", 0, T0, short)    # H-1 short
        eng.create_hold("h2", "a", "b", Decimal("30.00"), "USD", 1, T0, long)     # H-2 long
        eng.create_hold("h3", "b", "a", Decimal("10.00"), "USD", 0, T0, short)    # H-3 short (b)
        # create_hold at `short`: a's due H-1 expires inside the same commit.
        r = eng.create_hold("h4", "a", "b", Decimal("69.00"), "USD", 2, short, long)
        self.assertEqual(r.account.version, 3)
        self.assertEqual(eng.get_hold("H-1").status, HoldStatus.EXPIRED)
        self.assertEqual(eng.get_hold("H-3").status, HoldStatus.ACTIVE)  # b not involved
        # capture of H-2 involves a and b: b's due H-3 expires in the same commit.
        c = eng.capture_hold("c", "H-2", {"a": 3, "b": 1}, short, amount=Decimal("5.00"))
        self.assertEqual(eng.get_hold("H-3").status, HoldStatus.EXPIRED)
        self.assertEqual(eng.get_hold("H-3").resolved_at, short)
        self.assertEqual([s.version for s in c.accounts], [4, 2])
        self.assertEqual(eng.get_account("b").held_balances[Currency.USD], Decimal("0.00"))
        # capturing a due hold fails with HoldExpiredError and commits nothing.
        eng.create_hold("h5", "a", "b", Decimal("1.00"), "USD", 4, short, short + US)
        before = (eng.get_account("a"), eng.get_holds())
        with self.assertRaises(HoldExpiredError):
            eng.capture_hold("c2", "H-5", {"a": 5, "b": 2}, short + US)
        self.assertEqual((eng.get_account("a"), eng.get_holds()), before)
        # release of H-4 at H-5's expiry expires H-5 as part of the release.
        rel = eng.release_hold("r", "H-4", 5, short + US, amount=Decimal("1.00"))
        self.assertEqual(rel.account.version, 6)
        self.assertEqual(eng.get_hold("H-5").status, HoldStatus.EXPIRED)
        snap = eng.get_account("a")
        self.assertEqual(snap.held_balances[Currency.USD], Decimal("93.00"))  # 25 (H-2) + 68 (H-4)

    def test_receiver_side_holds_expire_when_account_participates(self):
        eng = WalletEngine()
        eng.create_account("a", {"USD": Decimal("10.00")})
        eng.create_account("b", {"USD": Decimal("10.00")})
        eng.create_hold("h", "b", "a", Decimal("10.00"), "USD", 0, T0, T0 + timedelta(minutes=1))
        eng.execute_transfers(
            "t", [{"from": "a", "to": "b", "amount": Decimal("1.00"), "currency": "USD"}],
            {"a": 0, "b": 1}, T0 + timedelta(minutes=1),
        )
        self.assertEqual(eng.get_hold("H-1").status, HoldStatus.EXPIRED)
        self.assertEqual(eng.get_account("b").version, 2)
        self.assertEqual(eng.get_account("b").available_balances[Currency.USD], Decimal("11.00"))

    def test_lazy_cross_day_expiry_refunds_original_day_only(self):
        eng = WalletEngine()
        eng.create_account("a", {"USD": Decimal("300.00")}, daily_limit=Decimal("100.00"))
        eng.create_account("b")
        day1 = utc(2026, 6, 1, 23, 50)
        day2 = utc(2026, 6, 2, 0, 5)
        eng.create_hold("h", "a", "b", Decimal("90.00"), "USD", 0, day1, utc(2026, 6, 1, 23, 59))
        eng.create_hold("h2", "a", "b", Decimal("100.00"), "USD", 1, day2, day2 + timedelta(hours=1))
        self.assertEqual(eng.get_daily_usage("a", day1), Decimal("0.00"))
        self.assertEqual(eng.get_daily_usage("a", day2), Decimal("100.00"))
        self.assertEqual(eng.get_hold("H-1").resolved_at, day2)


class TimezoneAndDstTests(unittest.TestCase):
    def zones(self):
        zones = [("embedded", EASTERN)]
        ny = _system_new_york()
        if ny is not None:
            zones.append(("system", ny))
        return zones

    def test_daily_limit_tz_accepts_timezone_and_zoneinfo_only(self):
        self.assertIs(WalletEngine(daily_limit_tz=EASTERN).daily_limit_tz, EASTERN)
        fixed = timezone(timedelta(hours=-3))
        self.assertIs(WalletEngine(daily_limit_tz=fixed).daily_limit_tz, fixed)

        class Custom(tzinfo):
            def utcoffset(self, dt):
                return timedelta(0)

            def dst(self, dt):
                return timedelta(0)

        for bad in ("America/New_York", None, 0, Custom()):
            with self.subTest(bad=bad):
                with self.assertRaises(ValidationError):
                    WalletEngine(daily_limit_tz=bad)

    def test_spring_forward_23_hour_day(self):
        for label, zone in self.zones():
            with self.subTest(zone=label):
                eng = WalletEngine(daily_limit_tz=zone)
                eng.create_account("a", {"USD": Decimal("1000.00")}, daily_limit=Decimal("100.00"))
                eng.create_account("b")
                start = utc(2026, 3, 8, 5, 0)       # 00:00 EST, Sunday 2026-03-08
                end = utc(2026, 3, 9, 4, 0)         # 00:00 EDT, next local midnight
                self.assertEqual(end - start, timedelta(hours=23))
                spends = [(start - US, "50.00"), (start, "60.00"), (end - US, "40.00"), (end, "70.00")]
                ver = 0
                for i, (ts, amt) in enumerate(spends):
                    eng.execute_transfers(
                        f"s{i}", [{"from": "a", "to": "b", "amount": Decimal(amt), "currency": "USD"}],
                        {"a": ver, "b": ver}, ts,
                    )
                    ver += 1
                self.assertEqual(eng.get_daily_usage("a", start - US), Decimal("50.00"))
                self.assertEqual(eng.get_daily_usage("a", start), Decimal("100.00"))
                self.assertEqual(eng.get_daily_usage("a", utc(2026, 3, 8, 7, 0)), Decimal("100.00"))
                self.assertEqual(eng.get_daily_usage("a", end), Decimal("70.00"))
                with self.assertRaises(DailyLimitExceededError):
                    eng.execute_transfers(
                        "over", [{"from": "a", "to": "b", "amount": Decimal("0.01"), "currency": "USD"}],
                        {"a": ver, "b": ver}, end - timedelta(hours=1),
                    )

    def test_fall_back_25_hour_day_and_ambiguous_hour(self):
        for label, zone in self.zones():
            with self.subTest(zone=label):
                eng = WalletEngine(daily_limit_tz=zone)
                eng.create_account("a", {"USD": Decimal("1000.00")}, daily_limit=Decimal("100.00"))
                eng.create_account("b")
                start = utc(2026, 11, 1, 4, 0)     # 00:00 EDT, Sunday 2026-11-01
                end = utc(2026, 11, 2, 5, 0)       # 00:00 EST
                self.assertEqual(end - start, timedelta(hours=25))
                first_1am = utc(2026, 11, 1, 5, 30)    # 01:30 EDT (fold=0)
                second_1am = utc(2026, 11, 1, 6, 30)   # 01:30 EST (fold=1)
                for i, ts in enumerate((start, first_1am, second_1am, end - US)):
                    eng.execute_transfers(
                        f"f{i}", [{"from": "a", "to": "b", "amount": Decimal("25.00"), "currency": "USD"}],
                        {"a": i, "b": i}, ts,
                    )
                self.assertEqual(eng.get_daily_usage("a", start), Decimal("100.00"))
                self.assertEqual(eng.get_daily_usage("a", end), Decimal("0.00"))
                self.assertEqual(eng.get_daily_usage("a", start - US), Decimal("0.00"))
                # Same instant expressed with a different offset maps to the same local day.
                self.assertEqual(
                    eng.get_daily_usage("a", second_1am.astimezone(timezone(timedelta(hours=9)))),
                    Decimal("100.00"),
                )

    def test_hold_across_dst_midnight_refunds_its_local_creation_day(self):
        for label, zone in self.zones():
            with self.subTest(zone=label):
                eng = WalletEngine(daily_limit_tz=zone)
                eng.create_account("a", {"USD": Decimal("500.00")}, daily_limit=Decimal("100.00"))
                eng.create_account("b")
                created = utc(2026, 3, 9, 3, 30)    # 23:30 EDT on local 2026-03-08
                expires = utc(2026, 3, 9, 4, 30)    # 00:30 EDT on local 2026-03-09
                h = eng.create_hold("h", "a", "b", Decimal("80.00"), "USD", 0, created, expires)
                self.assertEqual(h.hold.daily_limit_day, date(2026, 3, 8))
                eng.release_hold("r", "H-1", 1, utc(2026, 3, 9, 4, 0), amount=Decimal("30.00"))
                self.assertEqual(eng.get_daily_usage("a", created), Decimal("50.00"))
                self.assertEqual(eng.get_daily_usage("a", expires), Decimal("0.00"))
                eng.execute_transfers(
                    "next", [{"from": "a", "to": "b", "amount": Decimal("100.00"), "currency": "USD"}],
                    {"a": 2, "b": 0}, expires,
                )
                self.assertEqual(eng.get_hold("H-1").status, HoldStatus.EXPIRED)
                self.assertEqual(eng.get_daily_usage("a", created), Decimal("0.00"))
                self.assertEqual(eng.get_daily_usage("a", expires), Decimal("100.00"))

    def test_fixed_offset_zone_has_no_dst(self):
        eng = WalletEngine(daily_limit_tz=timezone(timedelta(hours=-5)))
        eng.create_account("a", {"USD": Decimal("100.00")})
        eng.create_account("b")
        eng.execute_transfers(
            "x", [{"from": "a", "to": "b", "amount": Decimal("10.00"), "currency": "USD"}],
            {"a": 0, "b": 0}, utc(2026, 7, 1, 4, 30),   # 23:30 on 2026-06-30 at UTC-5
        )
        self.assertEqual(eng.get_daily_usage("a", utc(2026, 6, 30, 5, 0)), Decimal("10.00"))
        self.assertEqual(eng.get_daily_usage("a", utc(2026, 7, 1, 5, 0)), Decimal("0.00"))


if __name__ == "__main__":
    unittest.main()
