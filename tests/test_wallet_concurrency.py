"""Concurrency tests with bounded joins (a deadlock fails the test instead of hanging it).

All outcomes asserted here are timing-independent: whatever the interleaving, the
financial result must satisfy the stated contract.
"""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import importlib
import os
import sys
import threading
import unittest

sys.path.insert(
    0,
    os.path.join(os.path.dirname(__file__), "..", os.environ.get("IMPL", "solution")),
)
wallet = importlib.import_module("wallet")

Currency = wallet.Currency
HoldStatus = wallet.HoldStatus
WalletEngine = wallet.WalletEngine
WalletError = wallet.WalletError
VersionConflictError = wallet.VersionConflictError
InsufficientFundsError = wallet.InsufficientFundsError

T0 = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
JOIN_TIMEOUT = 30.0


def run_threads(test, targets):
    """Start all targets behind a barrier; fail (not hang) if any thread does not finish."""
    barrier = threading.Barrier(len(targets), timeout=JOIN_TIMEOUT)
    results = [None] * len(targets)
    errors = []

    def wrap(i, fn):
        try:
            barrier.wait()
            results[i] = fn()
        except BaseException as exc:  # surfaced below
            errors.append(exc)

    threads = [threading.Thread(target=wrap, args=(i, fn), daemon=True) for i, fn in enumerate(targets)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(JOIN_TIMEOUT)
    test.assertFalse(any(t.is_alive() for t in threads), "thread did not finish: possible deadlock")
    if errors:
        raise errors[0]
    return results


def with_retry(eng, fn, attempts=100_000):
    """Retry on VersionConflictError with freshly read versions; return the outcome label."""
    for _ in range(attempts):
        try:
            fn()
            return "ok"
        except VersionConflictError:
            continue
        except WalletError as exc:
            return type(exc).__name__
    return "gave_up"


def assert_consistent(test, eng, account_ids):
    holds = eng.get_holds()
    held = {(a, c): Decimal(0) for a in account_ids for c in Currency}
    for h in holds:
        if h.status is HoldStatus.ACTIVE:
            held[(h.from_account, h.source_currency)] += h.remaining_amount
            test.assertEqual(h.captured_amount + h.released_amount + h.remaining_amount, h.source_amount)
        else:
            test.assertEqual(h.remaining_amount, 0)
    replay = {a: dict(eng.get_account(a).balances) for a in account_ids}
    initial = {a: dict(v) for a, v in replay.items()}
    for e in reversed(eng.get_ledger()):
        initial[e.from_account][e.source_currency] += e.source_amount
        initial[e.to_account][e.target_currency] -= e.target_amount
    running = initial
    for e in eng.get_ledger():
        running[e.from_account][e.source_currency] -= e.source_amount
        running[e.to_account][e.target_currency] += e.target_amount
        test.assertEqual(running[e.from_account][e.source_currency], e.from_balance_after)
        test.assertEqual(running[e.to_account][e.target_currency], e.to_balance_after)
    test.assertEqual([e.number for e in eng.get_ledger()], list(range(1, len(eng.get_ledger()) + 1)))
    for a in account_ids:
        snap = eng.get_account(a)
        for c in Currency:
            test.assertGreaterEqual(snap.balances[c], 0)
            test.assertEqual(snap.held_balances[c], held[(a, c)])
            test.assertGreaterEqual(snap.available_balances[c], 0)
            test.assertEqual(running[a][c], snap.balances[c])


class ConcurrencyContractTests(unittest.TestCase):
    def test_simultaneous_debits_cannot_overspend(self):
        eng = WalletEngine()
        eng.create_account("src", {"USD": Decimal("100.00")})
        for i in range(12):
            eng.create_account(f"dst{i}")

        def make(i):
            def go():
                return with_retry(eng, lambda: eng.execute_transfers(
                    f"d{i}",
                    [{"from": "src", "to": f"dst{i}", "amount": Decimal("15.00"), "currency": "USD"}],
                    {"src": eng.get_account("src").version, f"dst{i}": 0},
                    T0,
                ))
            return go

        results = run_threads(self, [make(i) for i in range(12)])
        self.assertEqual(results.count("ok"), 6)
        self.assertEqual(results.count("InsufficientFundsError"), 6)
        self.assertEqual(eng.get_account("src").balances[Currency.USD], Decimal("10.00"))
        assert_consistent(self, eng, ["src"] + [f"dst{i}" for i in range(12)])

    def test_simultaneous_hold_creation_cannot_over_reserve(self):
        eng = WalletEngine()
        eng.create_account("src", {"EUR": Decimal("50.00")})
        eng.create_account("shop")

        def make(i):
            return lambda: with_retry(eng, lambda: eng.create_hold(
                f"h{i}", "src", "shop", Decimal("7.00"), "EUR", eng.get_account("src").version,
                T0, T0 + timedelta(hours=1),
            ))

        results = run_threads(self, [make(i) for i in range(10)])
        self.assertEqual(results.count("ok"), 7)
        snap = eng.get_account("src")
        self.assertEqual(snap.held_balances[Currency.EUR], Decimal("49.00"))
        self.assertEqual(snap.available_balances[Currency.EUR], Decimal("1.00"))
        self.assertEqual(sorted(h.hold_id for h in eng.get_holds()),
                         sorted(f"H-{i}" for i in range(1, 8)))
        assert_consistent(self, eng, ["src", "shop"])

    def test_same_expected_version_admits_exactly_one_writer(self):
        for trial in range(15):
            eng = WalletEngine()
            eng.create_account("a", {"USD": Decimal("100.00")})
            eng.create_account("b")

            def attempt(i):
                def go():
                    try:
                        eng.execute_transfers(
                            f"v{i}",
                            [{"from": "a", "to": "b", "amount": Decimal("1.00"), "currency": "USD"}],
                            {"a": 0, "b": 0},
                            T0,
                        )
                        return "ok"
                    except VersionConflictError:
                        return "conflict"
                return go

            results = run_threads(self, [attempt(i) for i in range(6)])
            self.assertEqual(results.count("ok"), 1)
            self.assertEqual(results.count("conflict"), 5)
            self.assertEqual(eng.get_account("a").version, 1)

    def test_opposing_and_cyclic_multi_account_batches_do_not_deadlock(self):
        eng = WalletEngine()
        names = ["a", "b", "c", "d"]
        for n in names:
            eng.create_account(n, {"USD": Decimal("1000.00")})
        routes = [("a", "b"), ("b", "a"), ("b", "c"), ("c", "a"), ("d", "a"), ("a", "d"), ("c", "d")]

        def worker(w):
            def go():
                done = []
                for i in range(60):
                    frm, to = routes[(w + i) % len(routes)]
                    third = names[(w + i + 2) % 4]
                    legs = [{"from": frm, "to": to, "amount": Decimal("1.00"), "currency": "USD"}]
                    if third not in (frm, to):
                        legs.append({"from": to, "to": third, "amount": Decimal("0.50"), "currency": "USD"})
                    parts = {x for leg in legs for x in (leg["from"], leg["to"])}
                    outcome = with_retry(eng, lambda: eng.execute_transfers(
                        f"w{w}-{i}", legs, {p: eng.get_account(p).version for p in parts}, T0,
                    ))
                    done.append(outcome)
                return done

            return go

        results = run_threads(self, [worker(w) for w in range(8)])
        flat = [o for r in results for o in r]
        self.assertEqual(flat.count("ok"), 8 * 60, sorted(set(flat)))
        total = sum(eng.get_account(n).balances[Currency.USD] for n in names)
        self.assertEqual(total, Decimal("4000.00"))
        assert_consistent(self, eng, names)

    def test_duplicate_idempotent_capture_executes_once(self):
        eng = WalletEngine()
        eng.create_account("a", {"USD": Decimal("100.00")})
        eng.create_account("b")
        eng.create_hold("h", "a", "b", Decimal("40.00"), "USD", 0, T0, T0 + timedelta(hours=1))

        def cap():
            return eng.capture_hold("dup", "H-1", {"a": 1, "b": 0}, T0 + timedelta(minutes=1),
                                    amount=Decimal("15.00"))

        receipts = run_threads(self, [cap] * 10)
        self.assertEqual(sum(not r.replayed for r in receipts), 1)
        self.assertEqual(len({r.entry for r in receipts}), 1)
        self.assertEqual(len(eng.get_ledger()), 1)
        self.assertEqual(eng.get_hold("H-1").remaining_amount, Decimal("25.00"))

    def test_capture_racing_release_is_exclusive(self):
        for trial in range(25):
            eng = WalletEngine()
            eng.create_account("a", {"USD": Decimal("100.00")})
            eng.create_account("b")
            eng.create_hold("h", "a", "b", Decimal("40.00"), "USD", 0, T0, T0 + timedelta(hours=1))
            ts = T0 + timedelta(minutes=1)

            def cap():
                try:
                    eng.capture_hold("c", "H-1", {"a": 1, "b": 0}, ts)
                    return "captured"
                except (wallet.HoldStateError, VersionConflictError):
                    return "lost"

            def rel():
                try:
                    eng.release_hold("r", "H-1", 1, ts)
                    return "released"
                except (wallet.HoldStateError, VersionConflictError):
                    return "lost"

            res = run_threads(self, [cap, rel])
            self.assertEqual(res.count("lost"), 1)
            hold = eng.get_hold("H-1")
            a = eng.get_account("a")
            if "captured" in res:
                self.assertEqual(hold.status, HoldStatus.CAPTURED)
                self.assertEqual(a.balances[Currency.USD], Decimal("60.00"))
            else:
                self.assertEqual(hold.status, HoldStatus.RELEASED)
                self.assertEqual(a.balances[Currency.USD], Decimal("100.00"))
            self.assertEqual(a.held_balances[Currency.USD], Decimal("0.00"))
            self.assertEqual(a.version, 2)

    def test_capture_racing_global_and_lazy_expiration(self):
        for trial in range(25):
            eng = WalletEngine()
            eng.create_account("a", {"USD": Decimal("100.00")})
            eng.create_account("b")
            eng.create_account("c")
            exp = T0 + timedelta(minutes=5)
            eng.create_hold("h", "a", "b", Decimal("40.00"), "USD", 0, T0, exp)

            def cap():
                try:
                    eng.capture_hold("cap", "H-1", {"a": 1, "b": 0}, exp - timedelta(microseconds=1))
                    return "captured"
                except (wallet.HoldStateError, VersionConflictError):
                    return "lost"

            def sweep():
                return "expired" if eng.expire_holds(exp) else "noop"

            def lazy():  # a's own transfer at exp lazily expires H-1 if still ACTIVE
                return with_retry(eng, lambda: eng.execute_transfers(
                    "lazy", [{"from": "a", "to": "c", "amount": Decimal("1.00"), "currency": "USD"}],
                    {"a": eng.get_account("a").version, "c": 0}, exp,
                ))

            res = run_threads(self, [cap, sweep, lazy])
            hold = eng.get_hold("H-1")
            a = eng.get_account("a")
            self.assertEqual(res[2], "ok")
            if res[0] == "captured":
                self.assertEqual(hold.status, HoldStatus.CAPTURED)
                self.assertEqual(res[1], "noop")
                self.assertEqual(a.balances[Currency.USD], Decimal("59.00"))
            else:
                self.assertEqual(hold.status, HoldStatus.EXPIRED)
                self.assertEqual(a.balances[Currency.USD], Decimal("99.00"))
            self.assertEqual(a.held_balances[Currency.USD], Decimal("0.00"))
            assert_consistent(self, eng, ["a", "b", "c"])

    def test_failed_concurrent_operations_leave_consistent_state(self):
        eng = WalletEngine()
        names = ["a", "b", "c"]
        for n in names:
            eng.create_account(n, {"USD": Decimal("30.00"), "EUR": Decimal("5.00")},
                               daily_limit=Decimal("40.00"))
        eng.set_exchange_rate("EUR", "USD", Decimal("1.1"), T0)

        def worker(w):
            def go():
                outcomes = []
                for i in range(40):
                    frm, to = names[(w + i) % 3], names[(w + i + 1) % 3]
                    amount = Decimal("9.00") if i % 3 else Decimal("31.00")  # some must fail
                    legs = [
                        {"from": frm, "to": to, "amount": Decimal("1.00"), "currency": "EUR",
                         "target_currency": "USD"},
                        {"from": frm, "to": to, "amount": amount, "currency": "USD"},
                    ]
                    outcomes.append(with_retry(eng, lambda: eng.execute_transfers(
                        f"f{w}-{i}", legs,
                        {frm: eng.get_account(frm).version, to: eng.get_account(to).version}, T0,
                    )))
                    ver = eng.get_account(frm).version
                    try:
                        eng.create_hold(f"fh{w}-{i}", frm, to, Decimal("6.00"), "USD", ver, T0,
                                        T0 + timedelta(hours=1))
                    except WalletError:
                        pass
                return outcomes
            return go

        results = run_threads(self, [worker(w) for w in range(6)])
        flat = [o for r in results for o in r]
        self.assertNotIn("gave_up", flat)
        self.assertTrue({"InsufficientFundsError", "DailyLimitExceededError"} & set(flat))
        assert_consistent(self, eng, names)
        for n in names:
            self.assertLessEqual(eng.get_daily_usage(n, T0), Decimal("40.00"))


if __name__ == "__main__":
    unittest.main()
