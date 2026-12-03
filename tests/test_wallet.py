"""Preserved 43 core deterministic unit tests for wallet.py (adapted to V2 API)."""

import copy
from dataclasses import FrozenInstanceError
from datetime import datetime, timezone
from decimal import Decimal
import importlib
import os
import sys
import unittest

sys.path.insert(
    0,
    os.path.join(os.path.dirname(__file__), "..", os.environ.get("IMPL", "solution")),
)
wallet = importlib.import_module("wallet")

AccountAlreadyExistsError = wallet.AccountAlreadyExistsError
AccountNotFoundError = wallet.AccountNotFoundError
AccountSnapshot = wallet.AccountSnapshot
AccountStatus = wallet.AccountStatus
AccountStatusError = wallet.AccountStatusError
BatchReceipt = wallet.BatchReceipt
Currency = wallet.Currency
IdempotencyConflictError = wallet.IdempotencyConflictError
InsufficientFundsError = wallet.InsufficientFundsError
LedgerEntry = wallet.LedgerEntry
LedgerEntryType = wallet.LedgerEntryType
ValidationError = wallet.ValidationError
VersionConflictError = wallet.VersionConflictError
WalletEngine = wallet.WalletEngine

T0 = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)


def _zero_map(**overrides):
    base = {
        Currency.USD: Decimal("0.00"),
        Currency.EUR: Decimal("0.00"),
        Currency.GBP: Decimal("0.00"),
        Currency.JPY: Decimal("0"),
        Currency.KWD: Decimal("0.000"),
    }
    for k, v in overrides.items():
        base[Currency(k)] = v
    return base


def _snap(account_id, usd="0.00", version=0, status=AccountStatus.ACTIVE, daily_limit=None):
    bal = _zero_map(USD=Decimal(usd))
    held = _zero_map()
    return AccountSnapshot(
        account_id=account_id,
        balances=bal,
        held_balances=held,
        available_balances=bal,
        daily_limit=daily_limit,
        version=version,
        status=status,
    )


def _usd_entry(number, frm, to, amount, from_after, to_after, ts=T0):
    amt = Decimal(amount)
    return LedgerEntry(
        number=number,
        entry_type=LedgerEntryType.TRANSFER,
        timestamp=ts,
        from_account=frm,
        to_account=to,
        source_currency=Currency.USD,
        target_currency=Currency.USD,
        source_amount=amt,
        target_amount=amt,
        exchange_rate=Decimal("1"),
        from_balance_after=Decimal(from_after),
        to_balance_after=Decimal(to_after),
        hold_id=None,
    )


def _versions_of(engine, legs):
    return {
        acct: engine.get_account(acct).version
        for leg in legs
        for acct in (leg["from"], leg["to"])
    }


class WalletEngineTest(unittest.TestCase):
    def _make_engine(self):
        eng = WalletEngine()
        eng.create_account("ahmed", {"USD": Decimal("100.00")})
        eng.create_account("sara")
        eng.create_account("kareem")
        return eng

    # ------------------------------------------------------------ creation & reads

    def test_create_account_defaults_and_empty_ledger(self):
        eng = WalletEngine()
        snap = eng.create_account("ahmed")
        self.assertEqual(snap, _snap("ahmed", "0.00", 0, AccountStatus.ACTIVE))
        self.assertEqual(eng.get_ledger(), ())

    def test_create_account_positive_balance_and_interior_whitespace(self):
        eng = WalletEngine()
        snap = eng.create_account("main account", {"USD": Decimal("250.00")})
        self.assertEqual(
            snap,
            _snap("main account", "250.00", 0, AccountStatus.ACTIVE),
        )
        self.assertEqual(eng.get_account("main account"), snap)
        self.assertEqual(eng.get_ledger(), ())

    def test_duplicate_account_rejected_and_subclasses_validation_error(self):
        eng = self._make_engine()
        with self.assertRaises(AccountAlreadyExistsError):
            eng.create_account("ahmed")
        with self.assertRaises(ValidationError):
            eng.create_account("ahmed")
        self.assertEqual(
            eng.get_account("ahmed"),
            _snap("ahmed", "100.00", 0, AccountStatus.ACTIVE),
        )

    def test_create_account_validation_precedes_duplicate(self):
        eng = self._make_engine()
        with self.assertRaises(ValidationError) as ctx:
            eng.create_account("ahmed", {"USD": Decimal("-5.00")})
        self.assertIs(type(ctx.exception), ValidationError)

    def test_create_account_rejects_bad_initial_balance(self):
        eng = WalletEngine()
        for bad in (
            Decimal("-1.00"),
            Decimal("-100"),
            Decimal("1.001"),
            Decimal("NaN"),
            Decimal("Infinity"),
            100,
            True,
            False,
            2.5,
            "100",
            None,
        ):
            with self.assertRaises(ValidationError):
                eng.create_account("x", {"USD": bad})

    def test_create_account_rejects_bad_account_id(self):
        eng = WalletEngine()
        for bad in ("", "   ", " ahmed", "ahmed ", "\tahmed", "ahmed\n", 7, None):
            with self.assertRaises(ValidationError):
                eng.create_account(bad)

    def test_get_account_validates_id_and_not_found(self):
        eng = self._make_engine()
        for bad in ("", " ahmed", "ahmed ", 123, None, ["unhashable"]):
            with self.assertRaises(ValidationError):
                eng.get_account(bad)
        with self.assertRaises(AccountNotFoundError):
            eng.get_account("ghost")

    # ------------------------------------------------------------ happy path & batches

    def test_simple_transfer_updates_state_and_ledger(self):
        eng = self._make_engine()
        receipt = eng.execute_transfers(
            "k1",
            [{"from": "ahmed", "to": "sara", "amount": Decimal("40.00"), "currency": "USD"}],
            {"ahmed": 0, "sara": 0},
            T0,
        )
        self.assertEqual(
            receipt,
            BatchReceipt(
                idempotency_key="k1",
                replayed=False,
                timestamp=T0,
                entries=(_usd_entry(1, "ahmed", "sara", "40.00", "60.00", "40.00"),),
                accounts=(
                    _snap("ahmed", "60.00", 1, AccountStatus.ACTIVE),
                    _snap("sara", "40.00", 1, AccountStatus.ACTIVE),
                ),
            ),
        )
        self.assertEqual(eng.get_account("ahmed").balances[Currency.USD], Decimal("60.00"))
        self.assertEqual(eng.get_account("sara").balances[Currency.USD], Decimal("40.00"))

    def test_exact_drain_to_zero_succeeds(self):
        eng = self._make_engine()
        receipt = eng.execute_transfers(
            "drain-1",
            [{"from": "ahmed", "to": "sara", "amount": Decimal("100.00"), "currency": "USD"}],
            {"ahmed": 0, "sara": 0},
            T0,
        )
        self.assertEqual(
            receipt.entries[0],
            _usd_entry(1, "ahmed", "sara", "100.00", "0.00", "100.00"),
        )
        self.assertEqual(eng.get_account("ahmed").balances[Currency.USD], Decimal("0.00"))
        self.assertEqual(eng.get_account("sara").balances[Currency.USD], Decimal("100.00"))

    def test_chain_executes_in_order_and_keeps_post_leg_balances_and_sorted_accounts(self):
        eng = self._make_engine()
        legs = [
            {"from": "ahmed", "to": "sara", "amount": Decimal("100.00"), "currency": "USD"},
            {"from": "sara", "to": "kareem", "amount": Decimal("80.00"), "currency": "USD"},
        ]
        receipt = eng.execute_transfers("k1", legs, {"sara": 0, "kareem": 0, "ahmed": 0}, T0)
        self.assertEqual(
            receipt.entries,
            (
                _usd_entry(1, "ahmed", "sara", "100.00", "0.00", "100.00"),
                _usd_entry(2, "sara", "kareem", "80.00", "20.00", "80.00"),
            ),
        )
        self.assertEqual(
            tuple(a.account_id for a in receipt.accounts),
            ("ahmed", "kareem", "sara"),
        )
        self.assertEqual(eng.get_ledger(), receipt.entries)

    def test_version_bumped_once_per_participating_account_across_multiple_legs(self):
        eng = self._make_engine()
        legs = [
            {"from": "ahmed", "to": "sara", "amount": Decimal("10.00"), "currency": "USD"},
            {"from": "sara", "to": "ahmed", "amount": Decimal("5.00"), "currency": "USD"},
            {"from": "ahmed", "to": "kareem", "amount": Decimal("5.00"), "currency": "USD"},
        ]
        eng.execute_transfers("k1", legs, _versions_of(eng, legs), T0)
        self.assertEqual(
            {a: eng.get_account(a).version for a in ("ahmed", "sara", "kareem")},
            {"ahmed": 1, "sara": 1, "kareem": 1},
        )

    def test_ledger_numbers_continue_across_batches_failures_and_replays(self):
        eng = self._make_engine()
        eng.execute_transfers(
            "k1",
            [{"from": "ahmed", "to": "sara", "amount": Decimal("10.00"), "currency": "USD"}],
            {"ahmed": 0, "sara": 0},
            T0,
        )
        with self.assertRaises(InsufficientFundsError):
            eng.execute_transfers(
                "k-fail",
                [{"from": "ahmed", "to": "sara", "amount": Decimal("999.00"), "currency": "USD"}],
                {"ahmed": 1, "sara": 1},
                T0,
            )
        eng.execute_transfers(
            "k1",
            [{"from": "ahmed", "to": "sara", "amount": Decimal("10.00"), "currency": "USD"}],
            {"ahmed": 0, "sara": 0},
            T0,
        )
        eng.execute_transfers(
            "k2",
            [
                {"from": "ahmed", "to": "sara", "amount": Decimal("10.00"), "currency": "USD"},
                {"from": "sara", "to": "kareem", "amount": Decimal("5.00"), "currency": "USD"},
            ],
            {"ahmed": 1, "sara": 1, "kareem": 0},
            T0,
        )
        self.assertEqual([e.number for e in eng.get_ledger()], [1, 2, 3])

    # ------------------------------------------------------------ atomicity

    def test_failed_later_leg_rolls_back_earlier_legs_completely(self):
        eng = self._make_engine()
        legs = [
            {"from": "ahmed", "to": "sara", "amount": Decimal("60.00"), "currency": "USD"},
            {"from": "sara", "to": "kareem", "amount": Decimal("90.00"), "currency": "USD"},
        ]
        with self.assertRaises(InsufficientFundsError):
            eng.execute_transfers("k1", legs, _versions_of(eng, legs), T0)
        self.assertEqual(eng.get_account("ahmed"), _snap("ahmed", "100.00", 0, AccountStatus.ACTIVE))
        self.assertEqual(eng.get_account("sara"), _snap("sara", "0.00", 0, AccountStatus.ACTIVE))
        self.assertEqual(eng.get_account("kareem"), _snap("kareem", "0.00", 0, AccountStatus.ACTIVE))
        self.assertEqual(eng.get_ledger(), ())

        # Next committed batch still begins at ledger number 1.
        r = eng.execute_transfers(
            "k1",
            [{"from": "ahmed", "to": "sara", "amount": Decimal("10.00"), "currency": "USD"}],
            {"ahmed": 0, "sara": 0},
            T0,
        )
        self.assertEqual(r.entries[0].number, 1)

    def test_balances_checked_leg_by_leg_not_netted(self):
        eng = WalletEngine()
        eng.create_account("poor", {"USD": Decimal("50.00")})
        eng.create_account("rich", {"USD": Decimal("100.00")})
        legs = [
            {"from": "poor", "to": "rich", "amount": Decimal("100.00"), "currency": "USD"},
            {"from": "rich", "to": "poor", "amount": Decimal("100.00"), "currency": "USD"},
        ]
        with self.assertRaises(InsufficientFundsError):
            eng.execute_transfers("k1", legs, {"poor": 0, "rich": 0}, T0)
        self.assertEqual(eng.get_account("poor").balances[Currency.USD], Decimal("50.00"))
        self.assertEqual(eng.get_account("rich").balances[Currency.USD], Decimal("100.00"))
        self.assertEqual(eng.get_ledger(), ())

    # ------------------------------------------------------------ error precedence

    def test_precedence_validation_before_idempotency_conflict(self):
        eng = self._make_engine()
        eng.execute_transfers(
            "k1",
            [{"from": "ahmed", "to": "sara", "amount": Decimal("10.00"), "currency": "USD"}],
            {"ahmed": 0, "sara": 0},
            T0,
        )
        with self.assertRaises(ValidationError):
            eng.execute_transfers(
                "k1",
                [{"from": "ahmed", "to": "sara", "amount": Decimal("-10.00"), "currency": "USD"}],
                {"ahmed": 0, "sara": 0},
                T0,
            )
        with self.assertRaises(ValidationError):
            eng.execute_transfers(
                "k1",
                [{"from": "ahmed", "to": "sara", "amount": Decimal("10.00"), "currency": "USD"}],
                {"ahmed": 0},
                T0,
            )

    def test_precedence_idempotency_conflict_before_account_not_found(self):
        eng = self._make_engine()
        eng.execute_transfers(
            "k1",
            [{"from": "ahmed", "to": "sara", "amount": Decimal("10.00"), "currency": "USD"}],
            {"ahmed": 0, "sara": 0},
            T0,
        )
        with self.assertRaises(IdempotencyConflictError):
            eng.execute_transfers(
                "k1",
                [{"from": "ahmed", "to": "ghost", "amount": Decimal("10.00"), "currency": "USD"}],
                {"ahmed": 99, "ghost": 0},
                T0,
            )

    def test_precedence_account_not_found_before_version_conflict(self):
        eng = self._make_engine()
        legs = [
            {"from": "ahmed", "to": "sara", "amount": Decimal("10.00"), "currency": "USD"},
            {"from": "sara", "to": "ghost", "amount": Decimal("5.00"), "currency": "USD"},
        ]
        # ahmed has stale version 99, ghost does not exist -> AccountNotFoundError wins.
        with self.assertRaises(AccountNotFoundError):
            eng.execute_transfers("k1", legs, {"ahmed": 99, "sara": 0, "ghost": 0}, T0)

    def test_precedence_version_conflict_before_account_status(self):
        eng = self._make_engine()
        eng.set_account_status("kareem", AccountStatus.CLOSED, 0)
        legs = [
            {"from": "ahmed", "to": "kareem", "amount": Decimal("10.00"), "currency": "USD"},
            {"from": "ahmed", "to": "sara", "amount": Decimal("10.00"), "currency": "USD"},
        ]
        # kareem is CLOSED, sara has stale version 5 -> VersionConflictError wins.
        with self.assertRaises(VersionConflictError):
            eng.execute_transfers("k1", legs, {"ahmed": 0, "kareem": 1, "sara": 5}, T0)

    def test_precedence_account_status_before_insufficient_funds(self):
        eng = self._make_engine()
        eng.execute_transfers(
            "setup",
            [{"from": "ahmed", "to": "kareem", "amount": Decimal("10.00"), "currency": "USD"}],
            {"ahmed": 0, "kareem": 0},
            T0,
        )
        eng.set_account_status("kareem", "FROZEN", 1)
        legs = [
            {"from": "ahmed", "to": "sara", "amount": Decimal("999.00"), "currency": "USD"},
            {"from": "kareem", "to": "sara", "amount": Decimal("5.00"), "currency": "USD"},
        ]
        with self.assertRaises(AccountStatusError):
            eng.execute_transfers("k2", legs, _versions_of(eng, legs), T0)

    def test_stale_version_rejected_in_batch(self):
        eng = self._make_engine()
        eng.execute_transfers(
            "k1",
            [{"from": "ahmed", "to": "sara", "amount": Decimal("10.00"), "currency": "USD"}],
            {"ahmed": 0, "sara": 0},
            T0,
        )
        with self.assertRaises(VersionConflictError):
            eng.execute_transfers(
                "k2",
                [{"from": "ahmed", "to": "sara", "amount": Decimal("10.00"), "currency": "USD"}],
                {"ahmed": 0, "sara": 0},
                T0,
            )

    # ------------------------------------------------------------ idempotency

    def test_exact_replay_returns_original_receipt_without_reexecuting(self):
        eng = self._make_engine()
        legs = [{"from": "ahmed", "to": "sara", "amount": Decimal("40.00"), "currency": "USD"}]
        versions = {"ahmed": 0, "sara": 0}
        first = eng.execute_transfers("k1", legs, versions, T0)
        again = eng.execute_transfers("k1", copy.deepcopy(legs), dict(versions), T0)

        self.assertFalse(first.replayed)
        self.assertTrue(again.replayed)
        self.assertEqual(again.entries, first.entries)
        self.assertEqual(again.accounts, first.accounts)
        self.assertEqual(eng.get_account("ahmed").balances[Currency.USD], Decimal("60.00"))
        self.assertEqual(len(eng.get_ledger()), 1)

    def test_replay_ignores_tuple_vs_list_and_expected_versions_key_order(self):
        eng = self._make_engine()
        first = eng.execute_transfers(
            "k1",
            [{"from": "ahmed", "to": "sara", "amount": Decimal("25.00"), "currency": "USD"}],
            {"sara": 0, "ahmed": 0},
            T0,
        )
        again = eng.execute_transfers(
            "k1",
            ({"from": "ahmed", "to": "sara", "amount": Decimal("25.00"), "currency": "USD"},),
            {"ahmed": 0, "sara": 0},
            T0,
        )
        self.assertTrue(again.replayed)
        self.assertEqual(again.entries, first.entries)
        self.assertEqual(again.accounts, first.accounts)

    def test_replay_returns_historical_snapshots_even_after_freeze_and_close(self):
        eng = self._make_engine()
        legs = [{"from": "ahmed", "to": "sara", "amount": Decimal("100.00"), "currency": "USD"}]
        versions = {"ahmed": 0, "sara": 0}
        first = eng.execute_transfers("k1", legs, versions, T0)

        # Mutate accounts afterwards: close ahmed (balance 0), freeze sara.
        eng.set_account_status("ahmed", AccountStatus.CLOSED, 1)
        eng.set_account_status("sara", AccountStatus.FROZEN, 1)

        again = eng.execute_transfers("k1", legs, versions, T0)
        self.assertTrue(again.replayed)
        self.assertEqual(again.entries, first.entries)
        self.assertEqual(
            again.accounts,
            (
                _snap("ahmed", "0.00", 1, AccountStatus.ACTIVE),
                _snap("sara", "100.00", 1, AccountStatus.ACTIVE),
            ),
        )
        self.assertEqual(
            eng.get_account("ahmed"),
            _snap("ahmed", "0.00", 2, AccountStatus.CLOSED),
        )

    def test_same_key_different_amount_order_or_versions_conflicts(self):
        eng = self._make_engine()
        eng.execute_transfers(
            "k1",
            [
                {"from": "ahmed", "to": "sara", "amount": Decimal("40.00"), "currency": "USD"},
                {"from": "sara", "to": "ahmed", "amount": Decimal("10.00"), "currency": "USD"},
            ],
            {"ahmed": 0, "sara": 0},
            T0,
        )
        # Different amount
        with self.assertRaises(IdempotencyConflictError):
            eng.execute_transfers(
                "k1",
                [
                    {"from": "ahmed", "to": "sara", "amount": Decimal("41.00"), "currency": "USD"},
                    {"from": "sara", "to": "ahmed", "amount": Decimal("10.00"), "currency": "USD"},
                ],
                {"ahmed": 0, "sara": 0},
                T0,
            )
        # Different leg order
        with self.assertRaises(IdempotencyConflictError):
            eng.execute_transfers(
                "k1",
                [
                    {"from": "sara", "to": "ahmed", "amount": Decimal("10.00"), "currency": "USD"},
                    {"from": "ahmed", "to": "sara", "amount": Decimal("40.00"), "currency": "USD"},
                ],
                {"ahmed": 0, "sara": 0},
                T0,
            )
        # Different expected_versions
        with self.assertRaises(IdempotencyConflictError):
            eng.execute_transfers(
                "k1",
                [
                    {"from": "ahmed", "to": "sara", "amount": Decimal("40.00"), "currency": "USD"},
                    {"from": "sara", "to": "ahmed", "amount": Decimal("10.00"), "currency": "USD"},
                ],
                {"ahmed": 1, "sara": 1},
                T0,
            )

    def test_failed_validation_and_business_requests_do_not_reserve_key(self):
        eng = self._make_engine()
        eng.set_account_status("ahmed", AccountStatus.FROZEN, 0)

        with self.assertRaises(ValidationError):
            eng.execute_transfers("k1", [], {}, T0)
        with self.assertRaises(AccountNotFoundError):
            eng.execute_transfers(
                "k1",
                [{"from": "ahmed", "to": "ghost", "amount": Decimal("5.00"), "currency": "USD"}],
                {"ahmed": 1, "ghost": 0},
                T0,
            )
        with self.assertRaises(VersionConflictError):
            eng.execute_transfers(
                "k1",
                [{"from": "ahmed", "to": "sara", "amount": Decimal("5.00"), "currency": "USD"}],
                {"ahmed": 0, "sara": 0},
                T0,
            )
        with self.assertRaises(AccountStatusError):
            eng.execute_transfers(
                "k1",
                [{"from": "ahmed", "to": "sara", "amount": Decimal("5.00"), "currency": "USD"}],
                {"ahmed": 1, "sara": 0},
                T0,
            )
        eng.set_account_status("ahmed", AccountStatus.ACTIVE, 1)
        with self.assertRaises(InsufficientFundsError):
            eng.execute_transfers(
                "k1",
                [{"from": "ahmed", "to": "sara", "amount": Decimal("999.00"), "currency": "USD"}],
                {"ahmed": 2, "sara": 0},
                T0,
            )

        receipt = eng.execute_transfers(
            "k1",
            [{"from": "ahmed", "to": "sara", "amount": Decimal("50.00"), "currency": "USD"}],
            {"ahmed": 2, "sara": 0},
            T0,
        )
        self.assertFalse(receipt.replayed)
        self.assertEqual(eng.get_account("sara").balances[Currency.USD], Decimal("50.00"))

    def test_fingerprint_has_no_delimiter_collision(self):
        eng = WalletEngine()
        for name in ("a:b", "c", "a", "b:c"):
            eng.create_account(name, {"USD": Decimal("100.00")})
        eng.execute_transfers(
            "delim",
            [{"from": "a:b", "to": "c", "amount": Decimal("10.00"), "currency": "USD"}],
            {"a:b": 0, "c": 0},
            T0,
        )
        with self.assertRaises(IdempotencyConflictError):
            eng.execute_transfers(
                "delim",
                [{"from": "a", "to": "b:c", "amount": Decimal("10.00"), "currency": "USD"}],
                {"a": 0, "b:c": 0},
                T0,
            )

    # ------------------------------------------------------------ lifecycle

    def test_frozen_account_can_receive_but_cannot_send(self):
        eng = self._make_engine()
        eng.set_account_status("sara", AccountStatus.FROZEN, 0)
        eng.execute_transfers(
            "k1",
            [{"from": "ahmed", "to": "sara", "amount": Decimal("10.00"), "currency": "USD"}],
            {"ahmed": 0, "sara": 1},
            T0,
        )
        self.assertEqual(eng.get_account("sara"), _snap("sara", "10.00", 2, AccountStatus.FROZEN))
        with self.assertRaises(AccountStatusError):
            eng.execute_transfers(
                "k2",
                [{"from": "sara", "to": "ahmed", "amount": Decimal("5.00"), "currency": "USD"}],
                {"sara": 2, "ahmed": 1},
                T0,
            )

    def test_closed_account_blocks_both_directions(self):
        eng = self._make_engine()
        eng.set_account_status("sara", AccountStatus.CLOSED, 0)
        for key, legs in (
            (
                "to-closed",
                [{"from": "ahmed", "to": "sara", "amount": Decimal("5.00"), "currency": "USD"}],
            ),
            (
                "from-closed",
                [{"from": "sara", "to": "ahmed", "amount": Decimal("5.00"), "currency": "USD"}],
            ),
        ):
            with self.assertRaises(AccountStatusError):
                eng.execute_transfers(key, legs, {"ahmed": 0, "sara": 1}, T0)
        self.assertEqual(eng.get_ledger(), ())

    def test_status_transitions_active_frozen_closed_and_frozen_to_closed(self):
        eng = self._make_engine()
        s1 = eng.set_account_status("sara", "FROZEN", 0)
        self.assertEqual(s1, _snap("sara", "0.00", 1, AccountStatus.FROZEN))

        s2 = eng.set_account_status("sara", AccountStatus.ACTIVE, 1)
        self.assertEqual(s2, _snap("sara", "0.00", 2, AccountStatus.ACTIVE))

        s3 = eng.set_account_status("sara", AccountStatus.FROZEN, 2)
        self.assertEqual(s3, _snap("sara", "0.00", 3, AccountStatus.FROZEN))

        s4 = eng.set_account_status("sara", AccountStatus.CLOSED, 3)
        self.assertEqual(s4, _snap("sara", "0.00", 4, AccountStatus.CLOSED))

    def test_close_requires_zero_balance_for_active_and_frozen(self):
        eng = self._make_engine()
        with self.assertRaises(AccountStatusError):
            eng.set_account_status("ahmed", AccountStatus.CLOSED, 0)
        eng.set_account_status("ahmed", AccountStatus.FROZEN, 0)
        with self.assertRaises(AccountStatusError):
            eng.set_account_status("ahmed", AccountStatus.CLOSED, 1)
        self.assertEqual(eng.get_account("ahmed"), _snap("ahmed", "100.00", 1, AccountStatus.FROZEN))

    def test_closed_account_cannot_reopen(self):
        eng = self._make_engine()
        eng.set_account_status("sara", AccountStatus.CLOSED, 0)
        for target in (AccountStatus.ACTIVE, AccountStatus.FROZEN, "ACTIVE", "FROZEN"):
            with self.assertRaises(AccountStatusError):
                eng.set_account_status("sara", target, 1)
        self.assertEqual(eng.get_account("sara"), _snap("sara", "0.00", 1, AccountStatus.CLOSED))

    def test_same_status_noops_do_not_bump_version(self):
        eng = self._make_engine()
        self.assertEqual(
            eng.set_account_status("sara", AccountStatus.ACTIVE, 0),
            _snap("sara", "0.00", 0, AccountStatus.ACTIVE),
        )
        eng.set_account_status("sara", AccountStatus.FROZEN, 0)
        self.assertEqual(
            eng.set_account_status("sara", "FROZEN", 1),
            _snap("sara", "0.00", 1, AccountStatus.FROZEN),
        )
        eng.set_account_status("sara", AccountStatus.CLOSED, 1)
        self.assertEqual(
            eng.set_account_status("sara", AccountStatus.CLOSED, 2),
            _snap("sara", "0.00", 2, AccountStatus.CLOSED),
        )

    def test_stale_version_precedes_noop_and_nonzero_close(self):
        eng = self._make_engine()
        eng.set_account_status("sara", AccountStatus.FROZEN, 0)
        with self.assertRaises(VersionConflictError):
            eng.set_account_status("sara", AccountStatus.FROZEN, 0)

        eng.set_account_status("sara", AccountStatus.CLOSED, 1)
        with self.assertRaises(VersionConflictError):
            eng.set_account_status("sara", AccountStatus.CLOSED, 1)

        # ahmed has balance 100; stale version 5 must beat AccountStatusError.
        with self.assertRaises(VersionConflictError):
            eng.set_account_status("ahmed", AccountStatus.CLOSED, 5)

    def test_set_status_validation_and_unknown_account(self):
        eng = self._make_engine()
        with self.assertRaises(ValidationError):
            eng.set_account_status(" ahmed", AccountStatus.FROZEN, 0)
        with self.assertRaises(ValidationError):
            eng.set_account_status("ahmed", AccountStatus.FROZEN, False)
        with self.assertRaises(ValidationError):
            eng.set_account_status("ahmed", AccountStatus.FROZEN, -1)
        for bad_status in ("BROKEN", "frozen", 123, None, ["ACTIVE"]):
            with self.assertRaises(ValidationError):
                eng.set_account_status("ahmed", bad_status, 0)
        with self.assertRaises(AccountNotFoundError):
            eng.set_account_status("ghost", AccountStatus.FROZEN, 0)

    # ------------------------------------------------------------ input validation

    def test_batch_rejects_bad_amounts(self):
        eng = self._make_engine()
        for bad in (
            Decimal("0"),
            Decimal("-5.00"),
            Decimal("1.234"),
            Decimal("NaN"),
            Decimal("Infinity"),
            5,
            True,
            False,
            10.0,
            "50",
            None,
        ):
            with self.assertRaises(ValidationError):
                eng.execute_transfers(
                    "k1",
                    [{"from": "ahmed", "to": "sara", "amount": bad, "currency": "USD"}],
                    {"ahmed": 0, "sara": 0},
                    T0,
                )

    def test_batch_rejects_self_transfer(self):
        eng = self._make_engine()
        with self.assertRaises(ValidationError):
            eng.execute_transfers(
                "k1",
                [{"from": "ahmed", "to": "ahmed", "amount": Decimal("5.00"), "currency": "USD"}],
                {"ahmed": 0},
                T0,
            )

    def test_batch_rejects_malformed_transfers_and_containers(self):
        eng = self._make_engine()
        leg = {"from": "ahmed", "to": "sara", "amount": Decimal("5.00"), "currency": "USD"}
        bad_batches = [
            [],
            (),
            (x for x in [leg]),
            "ab",
            None,
            [("ahmed", "sara", Decimal("5.00"), "USD")],
            [{"from": "ahmed", "to": "sara", "amount": Decimal("5.00")}],
            [
                {
                    "from": "ahmed",
                    "to": "sara",
                    "amount": Decimal("5.00"),
                    "currency": "USD",
                    "memo": "extra",
                }
            ],
            [{"from": " ahmed", "to": "sara", "amount": Decimal("5.00"), "currency": "USD"}],
            [{"from": "ahmed", "to": "sara ", "amount": Decimal("5.00"), "currency": "USD"}],
        ]
        for bad in bad_batches:
            with self.assertRaises(ValidationError):
                eng.execute_transfers("k1", bad, {"ahmed": 0, "sara": 0}, T0)

    def test_batch_rejects_bad_expected_versions(self):
        eng = self._make_engine()
        legs = [{"from": "ahmed", "to": "sara", "amount": Decimal("5.00"), "currency": "USD"}]
        bad_versions = [
            [("ahmed", 0), ("sara", 0)],
            None,
            {"ahmed": 0},
            {"ahmed": 0, "sara": 0, "kareem": 0},
            {"ahmed": True, "sara": 0},
            {"ahmed": -1, "sara": 0},
            {"ahmed": 0.0, "sara": 0},
            {"ahmed": "0", "sara": 0},
        ]
        for bad in bad_versions:
            with self.assertRaises(ValidationError):
                eng.execute_transfers("k1", legs, bad, T0)

    def test_batch_rejects_bad_idempotency_key(self):
        eng = self._make_engine()
        legs = [{"from": "ahmed", "to": "sara", "amount": Decimal("5.00"), "currency": "USD"}]
        for bad_key in ("", "  ", " k1", "k1 ", 5, None):
            with self.assertRaises(ValidationError):
                eng.execute_transfers(bad_key, legs, {"ahmed": 0, "sara": 0}, T0)

    # ------------------------------------------------------------ immutability & invariants

    def test_caller_inputs_never_mutated_and_post_call_mutations_isolated(self):
        eng = self._make_engine()
        legs = [{"from": "ahmed", "to": "sara", "amount": Decimal("40.00"), "currency": "USD"}]
        versions = {"ahmed": 0, "sara": 0}
        legs_before, versions_before = copy.deepcopy(legs), dict(versions)

        r1 = eng.execute_transfers("k1", legs, versions, T0)
        self.assertEqual(legs, legs_before)
        self.assertEqual(versions, versions_before)

        # Mutate caller objects after commit; must not corrupt stored fingerprint.
        legs[0]["amount"] = Decimal("999.00")
        legs.append({"from": "sara", "to": "kareem", "amount": Decimal("1.00"), "currency": "USD"})
        versions["ahmed"] = 42

        r2 = eng.execute_transfers(
            "k1",
            [{"from": "ahmed", "to": "sara", "amount": Decimal("40.00"), "currency": "USD"}],
            {"ahmed": 0, "sara": 0},
            T0,
        )
        self.assertTrue(r2.replayed)
        self.assertEqual(r2.entries, r1.entries)

        # Failing call must also leave caller inputs untouched.
        fail_legs = [
            {"from": "ahmed", "to": "sara", "amount": Decimal("9999.00"), "currency": "USD"}
        ]
        fail_vers = {"ahmed": 1, "sara": 1}
        with self.assertRaises(InsufficientFundsError):
            eng.execute_transfers("k-fail", fail_legs, fail_vers, T0)
        self.assertEqual(
            fail_legs,
            [{"from": "ahmed", "to": "sara", "amount": Decimal("9999.00"), "currency": "USD"}],
        )
        self.assertEqual(fail_vers, {"ahmed": 1, "sara": 1})

    def test_outputs_are_deeply_immutable(self):
        eng = self._make_engine()
        receipt = eng.execute_transfers(
            "k1",
            [{"from": "ahmed", "to": "sara", "amount": Decimal("40.00"), "currency": "USD"}],
            {"ahmed": 0, "sara": 0},
            T0,
        )
        snap = eng.get_account("ahmed")
        ledger = eng.get_ledger()

        self.assertIsInstance(ledger, tuple)
        self.assertIsInstance(receipt.entries, tuple)
        self.assertIsInstance(receipt.accounts, tuple)

        with self.assertRaises(FrozenInstanceError):
            snap.version = 99
        with self.assertRaises(TypeError):
            snap.balances[Currency.USD] = Decimal("0.00")
        with self.assertRaises(TypeError):
            snap.held_balances[Currency.USD] = Decimal("0.00")
        with self.assertRaises(TypeError):
            snap.available_balances[Currency.USD] = Decimal("0.00")
        with self.assertRaises(FrozenInstanceError):
            receipt.replayed = True
        with self.assertRaises(FrozenInstanceError):
            receipt.entries[0].source_amount = Decimal("0.00")
        with self.assertRaises(AttributeError):
            ledger.append(receipt.entries[0])

    def test_accounting_invariants_conservation_and_ledger_reconciliation(self):
        eng = WalletEngine()
        initial = {
            "a": Decimal("500.00"),
            "b": Decimal("250.00"),
            "c": Decimal("0.00"),
            "d": Decimal("75.00"),
        }
        for aid, bal in initial.items():
            eng.create_account(aid, {"USD": bal})

        eng.execute_transfers(
            "tx-1",
            [
                {"from": "a", "to": "c", "amount": Decimal("300.00"), "currency": "USD"},
                {"from": "c", "to": "b", "amount": Decimal("125.00"), "currency": "USD"},
                {"from": "b", "to": "d", "amount": Decimal("75.00"), "currency": "USD"},
            ],
            {"a": 0, "b": 0, "c": 0, "d": 0},
            T0,
        )
        eng.execute_transfers(
            "tx-2",
            [
                {"from": "d", "to": "a", "amount": Decimal("150.00"), "currency": "USD"},
                {"from": "a", "to": "b", "amount": Decimal("50.00"), "currency": "USD"},
            ],
            {"d": 1, "a": 1, "b": 1},
            T0,
        )
        # Replay tx-1 and attempt a failing batch; neither may alter balances.
        eng.execute_transfers(
            "tx-1",
            [
                {"from": "a", "to": "c", "amount": Decimal("300.00"), "currency": "USD"},
                {"from": "c", "to": "b", "amount": Decimal("125.00"), "currency": "USD"},
                {"from": "b", "to": "d", "amount": Decimal("75.00"), "currency": "USD"},
            ],
            {"a": 0, "b": 0, "c": 0, "d": 0},
            T0,
        )
        with self.assertRaises(InsufficientFundsError):
            eng.execute_transfers(
                "tx-3",
                [{"from": "d", "to": "a", "amount": Decimal("1.00"), "currency": "USD"}],
                {"d": 2, "a": 2},
                T0,
            )

        reconciled = dict(initial)
        for entry in eng.get_ledger():
            reconciled[entry.from_account] -= entry.source_amount
            reconciled[entry.to_account] += entry.target_amount
            self.assertEqual(reconciled[entry.from_account], entry.from_balance_after)
            self.assertEqual(reconciled[entry.to_account], entry.to_balance_after)
            self.assertGreaterEqual(reconciled[entry.from_account], Decimal("0.00"))

        current = {aid: eng.get_account(aid).balances[Currency.USD] for aid in initial}
        self.assertEqual(current, reconciled)
        self.assertEqual(sum(current.values()), sum(initial.values()))

    def test_large_integer_amounts_keep_exact_precision(self):
        eng = WalletEngine()
        big = Decimal("1000000000000000003.00")
        amt = Decimal("1000000000000000001.00")
        eng.create_account("whale", {"USD": big})
        eng.create_account("vault")

        receipt = eng.execute_transfers(
            "big-1",
            [{"from": "whale", "to": "vault", "amount": amt, "currency": "USD"}],
            {"whale": 0, "vault": 0},
            T0,
        )
        self.assertEqual(receipt.entries[0].from_balance_after, Decimal("2.00"))
        self.assertEqual(receipt.entries[0].to_balance_after, amt)
        self.assertEqual(eng.get_account("whale").balances[Currency.USD], Decimal("2.00"))
        self.assertEqual(eng.get_account("vault").balances[Currency.USD], amt)


if __name__ == "__main__":
    unittest.main()
