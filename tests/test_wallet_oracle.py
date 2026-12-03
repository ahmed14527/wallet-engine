"""Independent shadow-oracle randomized testing: 4 seeds x 1,500 operations = 6,000 operations.

``ShadowWallet`` is a reference model written from the public specification only. It
never reads engine state to compute expectations and it shares no code with the engine:

* money is held as integers of minor units (cents, yen, fils), not Decimal;
* exchange rates are ``fractions.Fraction``; rounding is an explicit integer
  round-half-even, so conversions are computed by a different algorithm than the
  engine's Decimal quantize;
* idempotency keys, hold lifecycles, lazy expiration, daily-limit reservation and
  conservation, versions, statuses and the ledger are tracked in the model's own state.

For every generated request the model first PREDICTS the outcome: success with the exact
results, an idempotent replay, or the exact exception class (precedence included). The
request is then executed against the engine and the actual outcome is compared. Unexpected
exceptions fail the test; nothing is swallowed. After EVERY operation the complete public
engine state (all accounts, all holds, daily usage on every touched local day, the full
ledger tail, idempotency records) is compared against the model, and structural
invariants are checked on the engine's own snapshots.

Intentional limitations (documented, not hidden):
* concurrency is covered by tests/test_wallet_concurrency.py, not by this sequential model;
* magnitudes stay far below 10^100 (overflow paths are covered by focused regression tests);
* the model checks fingerprint equivalence observationally (replay vs conflict), not the
  engine's private fingerprint tuple layout.
"""

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from fractions import Fraction
import importlib
import io
import os
import random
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
AccountStatus = wallet.AccountStatus
HoldStatus = wallet.HoldStatus
LedgerEntryType = wallet.LedgerEntryType
W = wallet

T0 = datetime(2026, 3, 7, 18, 0, 0, tzinfo=timezone.utc)  # spans the US DST change
CCYS = [Currency.USD, Currency.EUR, Currency.GBP, Currency.JPY, Currency.KWD]
SCALE = {Currency.USD: 2, Currency.EUR: 2, Currency.GBP: 2, Currency.JPY: 0, Currency.KWD: 3}
BASE = Currency.USD
TTL = timedelta(minutes=30)
SEEDS = (42, 1337, 20261201, 20261203)
STEPS = 1500


def _eastern():
    ab = b"EST\0"
    block = b"TZif2" + b"\0" * 15 + struct.pack(">6l", 0, 0, 0, 0, 1, 4) + struct.pack(">lBB", -18000, 0, 0) + ab
    return zoneinfo.ZoneInfo.from_file(io.BytesIO(block + block + b"\nEST5EDT,M3.2.0,M11.1.0\n"), key="T/E")


ZONES = {
    42: timezone.utc,
    1337: timezone(timedelta(hours=5, minutes=30)),
    20261201: _eastern(),
    20261203: timezone(timedelta(hours=-8)),
}


# ---------------------------------------------------------------------------
# Independent arithmetic (integers of minor units, Fraction rates)
# ---------------------------------------------------------------------------


def rhe(q):
    """Round a non-negative Fraction to the nearest integer, ties to even."""
    f = q.numerator // q.denominator
    r = q - f
    if r > Fraction(1, 2) or (r == Fraction(1, 2) and f % 2 == 1):
        f += 1
    return f


def convert(minor, src, tgt, rate):
    return rhe(Fraction(minor, 10 ** SCALE[src]) * rate * 10 ** SCALE[tgt])


def to_dec(minor, ccy):
    return Decimal(minor).scaleb(-SCALE[ccy])


def minor_of(value, ccy):
    """Exact minor units of a Decimal, or None when it has excess precision."""
    q = Fraction(value) * 10 ** SCALE[ccy]
    return q.numerator if q.denominator == 1 else None


def frac_digits(value):
    q = Fraction(value)
    n = 0
    while q.denominator != 1:
        q *= 10
        n += 1
    return n


def invoke(eng, name, args):
    if name == "create_hold":
        return eng.create_hold(*args[:8], target_currency=args[8])
    if name in ("capture_hold", "release_hold"):
        return getattr(eng, name)(*args[:4], amount=args[4])
    return getattr(eng, name)(*args)


class Expect:
    def __init__(self, kind, payload=None):
        self.kind, self.payload = kind, payload  # "ok" | "replay" | "error"


def err(exc):
    return Expect("error", exc)


# ---------------------------------------------------------------------------
# Shadow model
# ---------------------------------------------------------------------------


class ShadowWallet:
    def __init__(self, tz):
        self.tz = tz
        self.accounts = {}
        self.rates = {}  # (src, tgt) -> (Fraction, Decimal)
        self.holds = {}
        self.order = []  # hold ids in creation order
        self.ledger = []
        self.records = {}  # key -> dict(fp, op, created, expires, meta)

    # -- helpers -----------------------------------------------------------------
    def day(self, ts):
        return ts.astimezone(self.tz).date()

    def new_account(self, aid, balances, limit):
        self.accounts[aid] = dict(
            bal={c: balances.get(c, 0) for c in CCYS}, held={c: 0 for c in CCYS},
            limit=limit, usage={}, version=0, status=AccountStatus.ACTIVE,
        )

    def limit_value(self, h, x):
        if x == 0 or h["dla"] == 0:
            return 0
        if x == h["S"]:
            return h["dla"]
        return max(convert(x, h["sc"], BASE, h["dl_rate"]), 1)

    def settle_value(self, h, x):
        if x == h["S"]:
            return h["target"]
        if h["sc"] == h["tc"]:
            return x
        return convert(x, h["sc"], h["tc"], h["rate"])

    def idem(self, key, fp, ts):
        rec = self.records.get(key)
        if rec is None:
            return None
        if ts < rec["created"]:
            return err(W.ValidationError)
        if ts < rec["expires"]:
            return Expect("replay", key) if rec["fp"] == fp else err(W.IdempotencyConflictError)
        return None

    def store(self, key, fp, op, ts, meta):
        self.records[key] = dict(fp=fp, op=op, created=ts, expires=ts + TTL, meta=meta)

    def due_holds(self, aids, ts, skip=None):
        return [self.holds[i] for i in self.order
                if self.holds[i]["status"] is HoldStatus.ACTIVE and self.holds[i]["frm"] in aids
                and self.holds[i]["expires"] <= ts and i != skip]

    def virtual_expire(self, held, usage, holds):
        """Apply expiry of `holds` to scratch held/usage maps (keyed by account)."""
        for h in holds:
            held[h["frm"]][h["sc"]] -= h["rem"]
            u = usage[h["frm"]]
            u[h["day"]] = u.get(h["day"], 0) - h["rem_dl"]

    def commit_expire(self, h, ts):
        a = self.accounts[h["frm"]]
        a["held"][h["sc"]] -= h["rem"]
        a["usage"][h["day"]] = a["usage"].get(h["day"], 0) - h["rem_dl"]
        h.update(status=HoldStatus.EXPIRED, resolved=ts, rem=0, rem_dl=0)

    @staticmethod
    def ts_ok(ts):
        return isinstance(ts, datetime) and ts.tzinfo is not None and ts.utcoffset() is not None

    def check_ccy(self, c):
        if not isinstance(c, str):
            return W.ValidationError
        if c not in {x.value for x in CCYS}:
            return W.UnsupportedCurrencyError
        return None

    # -- operations --------------------------------------------------------------
    def execute_transfers(self, key, legs, versions, ts):
        if not self.ts_ok(ts):
            return err(W.ValidationError)
        norm = []
        for leg in legs:
            if leg["from"] == leg["to"]:
                return err(W.ValidationError)
            for field in ("currency", "target_currency"):
                bad = self.check_ccy(leg[field])
                if bad:
                    return err(bad)
            sc, tc = Currency(leg["currency"]), Currency(leg["target_currency"])
            m = minor_of(leg["amount"], sc)
            if m is None or m <= 0:
                return err(W.ValidationError)
            norm.append((leg["from"], leg["to"], m, sc, tc))
        parts = {x for n in norm for x in n[:2]}
        if set(versions) != parts:
            return err(W.ValidationError)
        ts = ts.astimezone(timezone.utc)
        fp = ("T", tuple(norm), tuple(sorted(versions.items())))
        r = self.idem(key, fp, ts)
        if r:
            return r
        for aid in sorted(parts):
            if aid not in self.accounts:
                return err(W.AccountNotFoundError)
        for aid in parts:
            if self.accounts[aid]["version"] != versions[aid]:
                return err(W.VersionConflictError)
        for frm, to, *_ in norm:
            if AccountStatus.CLOSED in (self.accounts[frm]["status"], self.accounts[to]["status"]):
                return err(W.AccountStatusError)
            if self.accounts[frm]["status"] is AccountStatus.FROZEN:
                return err(W.AccountStatusError)
        resolved = []
        for frm, to, m, sc, tc in norm:
            if sc == tc:
                rate_f, rate_d, tm = Fraction(1), Decimal("1"), m
            else:
                if (sc, tc) not in self.rates:
                    return err(W.ExchangeRateNotFoundError)
                rate_f, rate_d = self.rates[(sc, tc)]
                tm = convert(m, sc, tc, rate_f)
                if tm <= 0:
                    return err(W.ValidationError)
            limited = self.accounts[frm]["limit"] is not None
            if sc == BASE:
                base_m = m
            elif (sc, BASE) in self.rates:
                base_m = convert(m, sc, BASE, self.rates[(sc, BASE)][0])
                if limited and base_m <= 0:
                    return err(W.ValidationError)
            elif limited:
                return err(W.ExchangeRateNotFoundError)
            else:
                base_m = None
            resolved.append((frm, to, m, sc, tc, rate_d, tm, base_m))
        held = {a: dict(self.accounts[a]["held"]) for a in parts}
        usage = {a: dict(self.accounts[a]["usage"]) for a in parts}
        bal = {a: dict(self.accounts[a]["bal"]) for a in parts}
        due = self.due_holds(parts, ts)
        self.virtual_expire(held, usage, due)
        entries = []
        for frm, to, m, sc, tc, rate_d, tm, _ in resolved:
            if bal[frm][sc] - held[frm][sc] < m:
                return err(W.InsufficientFundsError)
            bal[frm][sc] -= m
            bal[to][tc] += tm
            entries.append((frm, to, sc, tc, m, tm, rate_d, bal[frm][sc], bal[to][tc]))
        d = self.day(ts)
        for frm, *rest in resolved:
            base_m = rest[-1]
            if base_m is None:
                continue
            usage[frm][d] = usage[frm].get(d, 0) + base_m
            lim = self.accounts[frm]["limit"]
            if lim is not None and usage[frm][d] > lim:
                return err(W.DailyLimitExceededError)
        # commit
        for h in due:
            h.update(status=HoldStatus.EXPIRED, resolved=ts, rem=0, rem_dl=0)
        for a in parts:
            acct = self.accounts[a]
            acct.update(bal=bal[a], held=held[a], usage=usage[a], version=acct["version"] + 1)
        new_entries = []
        for frm, to, sc, tc, m, tm, rate_d, fba, tba in entries:
            e = dict(number=len(self.ledger) + 1, type=LedgerEntryType.TRANSFER, ts=ts, frm=frm, to=to,
                     sc=sc, tc=tc, sa=m, ta=tm, rate=rate_d, fba=fba, tba=tba, hold=None)
            self.ledger.append(e)
            new_entries.append(e)
        self.store(key, fp, "execute_transfers", ts, {"accounts": tuple(sorted(parts)), "leg_count": len(norm)})
        return Expect("ok", dict(entries=new_entries, accounts=sorted(parts), expired=due))

    def create_hold(self, key, frm, to, amount, ccy, ver, ts, exp, tgt):
        if frm == to:
            return err(W.ValidationError)
        for c in (ccy, tgt):
            bad = self.check_ccy(c)
            if bad:
                return err(bad)
        sc, tc = Currency(ccy), Currency(tgt)
        m = minor_of(amount, sc)
        if m is None or m <= 0 or not self.ts_ok(ts) or not self.ts_ok(exp):
            return err(W.ValidationError)
        ts, exp = ts.astimezone(timezone.utc), exp.astimezone(timezone.utc)
        fp = ("H", frm, to, m, sc, tc, ver, exp)
        rec = self.records.get(key)
        if rec is not None:
            if ts < rec["created"]:
                return err(W.ValidationError)
            if ts < rec["expires"] and rec["fp"] == fp:
                return Expect("replay", key)
        if exp <= ts:
            return err(W.ValidationError)
        if rec is not None and ts < rec["expires"]:
            return err(W.IdempotencyConflictError)
        if frm not in self.accounts or to not in self.accounts:
            return err(W.AccountNotFoundError)
        s, r = self.accounts[frm], self.accounts[to]
        if s["version"] != ver:
            return err(W.VersionConflictError)
        if s["status"] is not AccountStatus.ACTIVE or r["status"] is AccountStatus.CLOSED:
            return err(W.AccountStatusError)
        if sc == tc:
            rate_f, rate_d, tm = Fraction(1), Decimal("1"), m
        else:
            if (sc, tc) not in self.rates:
                return err(W.ExchangeRateNotFoundError)
            rate_f, rate_d = self.rates[(sc, tc)]
            tm = convert(m, sc, tc, rate_f)
            if tm <= 0:
                return err(W.ValidationError)
        limited = s["limit"] is not None
        if sc == BASE:
            dla, dl_rate = m, Fraction(1)
        elif (sc, BASE) in self.rates:
            dl_rate = self.rates[(sc, BASE)][0]
            dla = convert(m, sc, BASE, dl_rate)
            if limited and dla <= 0:
                return err(W.ValidationError)
        elif limited:
            return err(W.ExchangeRateNotFoundError)
        else:
            dla, dl_rate = 0, None
        held = {frm: dict(s["held"])}
        usage = {frm: dict(s["usage"])}
        due = self.due_holds({frm}, ts)
        self.virtual_expire(held, usage, due)
        if s["bal"][sc] - held[frm][sc] < m:
            return err(W.InsufficientFundsError)
        d = self.day(ts)
        if dla:
            usage[frm][d] = usage[frm].get(d, 0) + dla
        if limited and usage[frm].get(d, 0) > s["limit"]:
            return err(W.DailyLimitExceededError)
        for h in due:
            h.update(status=HoldStatus.EXPIRED, resolved=ts, rem=0, rem_dl=0)
        held[frm][sc] += m
        s.update(held=held[frm], usage=usage[frm], version=s["version"] + 1)
        hid = f"H-{len(self.order) + 1}"
        h = dict(seq=len(self.order) + 1, id=hid, frm=frm, to=to, sc=sc, tc=tc, S=m, target=tm,
                 rate_d=rate_d, rate=rate_f, dla=dla, dl_rate=dl_rate, day=d, created=ts, expires=exp,
                 rem=m, cap=0, rel=0, cap_tgt=0, cap_dl=0, rem_dl=dla, status=HoldStatus.ACTIVE,
                 resolved=None)
        self.holds[hid] = h
        self.order.append(hid)
        self.store(key, fp, "create_hold", ts, {"hold_id": hid, "from_account": frm, "to_account": to})
        return Expect("ok", dict(hold=h, account=frm, expired=due))

    def _amount_stage(self, amount, hid):
        """Static amount shape + hold-currency precision (both precede idempotency)."""
        if amount is None:
            return None, None
        if amount <= 0 or frac_digits(amount) > 3:
            return err(W.ValidationError), None
        h = self.holds.get(hid)
        if h is not None and minor_of(amount, h["sc"]) is None:
            return err(W.ValidationError), None
        return None, Fraction(amount)

    def capture_hold(self, key, hid, versions, ts, amount):
        if not versions or not self.ts_ok(ts):
            return err(W.ValidationError)
        e, fa = self._amount_stage(amount, hid)
        if e:
            return e
        ts = ts.astimezone(timezone.utc)
        fp = ("C", hid, tuple(sorted(versions.items())), fa)
        r = self.idem(key, fp, ts)
        if r:
            return r
        h = self.holds.get(hid)
        if h is None:
            return err(W.HoldNotFoundError)
        if ts < h["created"] or set(versions) != {h["frm"], h["to"]}:
            return err(W.ValidationError)
        if h["status"] is HoldStatus.EXPIRED:
            return err(W.HoldExpiredError)
        if h["status"] is not HoldStatus.ACTIVE:
            return err(W.HoldStateError)
        if h["expires"] <= ts:
            return err(W.HoldExpiredError)
        cap = h["rem"] if amount is None else minor_of(amount, h["sc"])
        if cap > h["rem"]:
            return err(W.ValidationError)
        new_cap = h["cap"] + cap
        new_tgt = self.settle_value(h, new_cap)
        ct = new_tgt - h["cap_tgt"]
        if ct <= 0:
            return err(W.ValidationError)
        s, rcv = self.accounts[h["frm"]], self.accounts[h["to"]]
        if s["version"] != versions[h["frm"]] or rcv["version"] != versions[h["to"]]:
            return err(W.VersionConflictError)
        if s["status"] is not AccountStatus.ACTIVE or rcv["status"] is AccountStatus.CLOSED:
            return err(W.AccountStatusError)
        due = self.due_holds({h["frm"], h["to"]}, ts, skip=hid)
        for d in due:
            self.commit_expire(d, ts)
        contribution = h["cap_dl"] + h["rem_dl"]
        new_cap_dl = self.limit_value(h, new_cap)
        s["held"][h["sc"]] -= cap
        s["bal"][h["sc"]] -= cap
        rcv["bal"][h["tc"]] += ct
        s["version"] += 1
        rcv["version"] += 1
        h.update(cap=new_cap, rem=h["rem"] - cap, cap_tgt=new_tgt, cap_dl=new_cap_dl,
                 rem_dl=contribution - new_cap_dl)
        if h["rem"] == 0:
            h.update(status=HoldStatus.CAPTURED, resolved=ts)
        e = dict(number=len(self.ledger) + 1, type=LedgerEntryType.HOLD_CAPTURE, ts=ts, frm=h["frm"], to=h["to"],
                 sc=h["sc"], tc=h["tc"], sa=cap, ta=ct, rate=h["rate_d"], fba=s["bal"][h["sc"]],
                 tba=rcv["bal"][h["tc"]], hold=hid)
        self.ledger.append(e)
        parts = tuple(sorted((h["frm"], h["to"])))
        self.store(key, fp, "capture_hold", ts, {"hold_id": hid, "accounts": parts, "amount": (cap, h["sc"])})
        return Expect("ok", dict(hold=h, entry=e, accounts=list(parts), expired=due))

    def release_hold(self, key, hid, ver, ts, amount):
        if not self.ts_ok(ts):
            return err(W.ValidationError)
        e, fa = self._amount_stage(amount, hid)
        if e:
            return e
        ts = ts.astimezone(timezone.utc)
        fp = ("R", hid, ver, fa)
        r = self.idem(key, fp, ts)
        if r:
            return r
        h = self.holds.get(hid)
        if h is None:
            return err(W.HoldNotFoundError)
        if ts < h["created"]:
            return err(W.ValidationError)
        if h["status"] is HoldStatus.EXPIRED:
            return err(W.HoldExpiredError)
        if h["status"] is not HoldStatus.ACTIVE:
            return err(W.HoldStateError)
        if h["expires"] <= ts:
            return err(W.HoldExpiredError)
        rel = h["rem"] if amount is None else minor_of(amount, h["sc"])
        if rel > h["rem"]:
            return err(W.ValidationError)
        s = self.accounts[h["frm"]]
        if s["version"] != ver:
            return err(W.VersionConflictError)
        if s["status"] is AccountStatus.CLOSED:
            return err(W.AccountStatusError)
        due = self.due_holds({h["frm"]}, ts, skip=hid)
        for d in due:
            self.commit_expire(d, ts)
        old_contrib = h["cap_dl"] + h["rem_dl"]
        new_rem = h["rem"] - rel
        new_contrib = self.limit_value(h, h["cap"] + new_rem)
        s["held"][h["sc"]] -= rel
        s["usage"][h["day"]] = s["usage"].get(h["day"], 0) - (old_contrib - new_contrib)
        s["version"] += 1
        h.update(rel=h["rel"] + rel, rem=new_rem, rem_dl=new_contrib - h["cap_dl"])
        if new_rem == 0:
            h.update(status=HoldStatus.RELEASED, resolved=ts)
        self.store(key, fp, "release_hold", ts, {"hold_id": hid, "from_account": h["frm"], "amount": (rel, h["sc"])})
        return Expect("ok", dict(hold=h, account=h["frm"], expired=due))

    def expire_holds(self, as_of):
        as_of = as_of.astimezone(timezone.utc)
        due = self.due_holds(set(self.accounts), as_of)
        for h in due:
            self.commit_expire(h, as_of)
        for aid in {h["frm"] for h in due}:
            self.accounts[aid]["version"] += 1
        return Expect("ok", dict(expired=due))

    def set_account_status(self, aid, status, ver):
        if aid not in self.accounts:
            return err(W.AccountNotFoundError)
        a = self.accounts[aid]
        if a["version"] != ver:
            return err(W.VersionConflictError)
        if a["status"] is AccountStatus.CLOSED:
            return Expect("ok", aid) if status is AccountStatus.CLOSED else err(W.AccountStatusError)
        if status is AccountStatus.CLOSED and (any(a["bal"].values()) or any(a["held"].values())):
            return err(W.AccountStatusError)
        if status is not a["status"]:
            a.update(status=status, version=ver + 1)
        return Expect("ok", aid)

    def set_daily_limit(self, aid, limit, ver):
        limit = None if limit is None else minor_of(limit, BASE)
        if aid not in self.accounts:
            return err(W.AccountNotFoundError)
        a = self.accounts[aid]
        if a["version"] != ver:
            return err(W.VersionConflictError)
        if a["status"] is AccountStatus.CLOSED:
            return err(W.AccountStatusError)
        if a["limit"] != limit:
            a.update(limit=limit, version=ver + 1)
        return Expect("ok", aid)


# ---------------------------------------------------------------------------
# Harness
# ---------------------------------------------------------------------------


class ShadowOracleRandomizedTests(unittest.TestCase):
    maxDiff = None

    # -- comparisons ---------------------------------------------------------------
    def money(self, actual, minor, ccy):
        self.assertIsInstance(actual, Decimal)
        self.assertEqual(actual, to_dec(minor, ccy))
        self.assertEqual(actual.as_tuple().exponent, -SCALE[ccy])

    def cmp_account(self, snap, model, aid):
        a = model.accounts[aid]
        self.assertEqual(snap.account_id, aid)
        self.assertEqual(snap.version, a["version"], aid)
        self.assertIs(snap.status, a["status"])
        self.assertEqual(snap.daily_limit, None if a["limit"] is None else to_dec(a["limit"], BASE))
        for c in CCYS:
            self.money(snap.balances[c], a["bal"][c], c)
            self.money(snap.held_balances[c], a["held"][c], c)
            self.money(snap.available_balances[c], a["bal"][c] - a["held"][c], c)

    def cmp_hold(self, snap, h):
        self.assertEqual(snap.hold_id, h["id"])
        self.assertEqual((snap.from_account, snap.to_account), (h["frm"], h["to"]))
        self.assertEqual((snap.source_currency, snap.target_currency), (h["sc"], h["tc"]))
        self.assertIs(snap.status, h["status"], h["id"])
        self.assertEqual(snap.resolved_at, h["resolved"])
        self.assertEqual((snap.created_at, snap.expires_at), (h["created"], h["expires"]))
        self.assertEqual(snap.exchange_rate, h["rate_d"])
        self.assertEqual(snap.daily_limit_day, h["day"])
        self.assertIs(snap.daily_limit_currency, BASE)
        for field, key, ccy in (
            ("source_amount", "S", h["sc"]), ("remaining_amount", "rem", h["sc"]),
            ("captured_amount", "cap", h["sc"]), ("released_amount", "rel", h["sc"]),
            ("target_amount", "target", h["tc"]), ("captured_target_amount", "cap_tgt", h["tc"]),
            ("daily_limit_amount", "dla", BASE), ("captured_daily_limit_amount", "cap_dl", BASE),
            ("remaining_daily_limit_amount", "rem_dl", BASE),
        ):
            self.money(getattr(snap, field), h[key], ccy)

    def cmp_entry(self, entry, e):
        self.assertEqual(entry.number, e["number"])
        self.assertIs(entry.entry_type, e["type"])
        self.assertEqual(entry.timestamp, e["ts"])
        self.assertEqual((entry.from_account, entry.to_account, entry.hold_id), (e["frm"], e["to"], e["hold"]))
        self.assertEqual((entry.source_currency, entry.target_currency), (e["sc"], e["tc"]))
        self.money(entry.source_amount, e["sa"], e["sc"])
        self.money(entry.target_amount, e["ta"], e["tc"])
        self.assertEqual(entry.exchange_rate, e["rate"])
        self.money(entry.from_balance_after, e["fba"], e["sc"])
        self.money(entry.to_balance_after, e["tba"], e["tc"])

    def check_everything(self, eng, model, days, ledger_seen):
        """Full comparison + structural invariants, executed after every operation."""
        snaps = {aid: eng.get_account(aid) for aid in model.accounts}
        for aid, snap in snaps.items():
            self.cmp_account(snap, model, aid)
        holds = eng.get_holds()
        self.assertEqual([h.hold_id for h in holds], model.order)
        held = {(a, c): Decimal(0) for a in model.accounts for c in CCYS}
        contrib = {}
        for snap in holds:
            h = model.holds[snap.hold_id]
            self.cmp_hold(snap, h)
            if snap.status is HoldStatus.ACTIVE:
                held[(snap.from_account, snap.source_currency)] += snap.remaining_amount
                self.assertEqual(snap.captured_amount + snap.released_amount + snap.remaining_amount,
                                 snap.source_amount)
            else:
                self.assertEqual(snap.remaining_amount, 0)
                self.assertEqual(snap.remaining_daily_limit_amount, 0)
                self.assertLessEqual(snap.captured_amount + snap.released_amount, snap.source_amount)
            self.assertLessEqual(snap.captured_target_amount, snap.target_amount)
            self.assertLessEqual(snap.captured_daily_limit_amount + snap.remaining_daily_limit_amount,
                                 snap.daily_limit_amount)
            k = (snap.from_account, snap.daily_limit_day)
            contrib[k] = contrib.get(k, 0) + snap.captured_daily_limit_amount + snap.remaining_daily_limit_amount
        for aid, snap in snaps.items():
            for c in CCYS:
                self.assertEqual(snap.held_balances[c], held[(aid, c)])
                self.assertGreaterEqual(snap.available_balances[c], 0)
                self.assertGreaterEqual(snap.balances[c], 0)
        for aid in model.accounts:
            for d in days:
                probe = datetime(d.year, d.month, d.day, 12, tzinfo=model.tz)
                usage = eng.get_daily_usage(aid, probe)
                self.money(usage, model.accounts[aid]["usage"].get(d, 0), BASE)
                self.assertGreaterEqual(usage, contrib.get((aid, d), 0))
        ledger = eng.get_ledger()
        self.assertEqual(len(ledger), len(model.ledger))
        for entry in ledger[ledger_seen:]:
            self.cmp_entry(entry, model.ledger[entry.number - 1])
        for key, rec in model.records.items():
            actual = eng.get_idempotency_record(key)
            self.assertIsNotNone(actual, key)
            self.assertEqual((actual.operation, actual.created_at, actual.expires_at),
                             (rec["op"], rec["created"], rec["expires"]))
            meta = dict(rec["meta"])
            if "amount" in meta:
                meta["amount"] = to_dec(*meta["amount"])
            self.assertEqual(dict(actual.metadata), meta)
        return len(ledger)

    # -- the randomized run -----------------------------------------------------
    def run_seed(self, seed):
        rng = random.Random(seed)
        tz = ZONES[seed]
        eng = W.WalletEngine(base_currency=BASE, idempotency_ttl=TTL, daily_limit_tz=tz)
        model = ShadowWallet(tz)
        receipts = {}
        counts = {"ok": 0, "replay": 0, "error": 0, "operations": 0}
        names = ["a", "b", "c", "d", "e"]
        for aid in names:
            bal = {c: rng.choice([0, rng.randint(1, 10 ** (SCALE[c] + 4))]) for c in CCYS}
            limit = rng.choice([None, 1000, 20000, 100000, 500000])
            eng.create_account(aid, {c: to_dec(m, c) for c, m in bal.items()},
                               daily_limit=None if limit is None else to_dec(limit, BASE))
            model.new_account(aid, bal, limit)
        palette = [Decimal(x) for x in ("0.006", "0.0049", "0.0067", "0.5", "0.92", "1.1", "1.27",
                                        "3.255", "3.2575", "150", "160.5", "0.31", "0.0021")]
        now = T0

        def set_rate(src, tgt, rate):
            eng.set_exchange_rate(src, tgt, rate, now)
            model.rates[(src, tgt)] = (Fraction(rate), rate)

        for s in CCYS:
            for t in CCYS:
                if s != t and rng.random() < 0.9:
                    set_rate(s, t, rng.choice(palette))
        days = {model.day(now)}
        ledger_seen = 0
        committed = []

        def amount_for(ccy, hi=None):
            top = hi if hi is not None else 10 ** (SCALE[ccy] + 2)
            return to_dec(rng.randint(1, max(1, top)), ccy)

        def version(aid):
            v = model.accounts[aid]["version"] if aid in model.accounts else 0
            return v + rng.choice([-1, 1]) if wrong_version and v > 0 else v

        def alt(value):  # numerically equal, different textual representation
            text = str(value)
            zeros = "0" * rng.randint(1, 300)
            padded = text + zeros if "." in text else text + "." + zeros
            return rng.choice([value, Decimal(padded), Decimal(f"{value:E}")])

        for step in range(STEPS):
            now = now + rng.choices(
                [timedelta(0), timedelta(seconds=1), timedelta(seconds=40), timedelta(minutes=3),
                 timedelta(minutes=12), timedelta(minutes=50), timedelta(hours=3), timedelta(hours=7)],
                weights=[3, 3, 3, 3, 2, 1, 0.4, 0.3],
            )[0]
            wrong_version = rng.random() < 0.05
            days.add(model.day(now))
            ts = now
            if rng.random() < 0.03:
                ts = now - timedelta(minutes=rng.choice([1, 20, 90]))  # out-of-order timestamp
            elif rng.random() < 0.01:
                ts = now.replace(tzinfo=None)  # naive timestamp
            if isinstance(ts, datetime) and ts.tzinfo is not None:
                ts = ts.astimezone(rng.choice([timezone.utc, timezone(timedelta(hours=2)), tz]))
            op = rng.choices(
                ["transfer", "hold", "capture", "release", "expire", "rate", "limit", "status",
                 "replay", "conflict", "account"],
                weights=[5, 5, 4, 3, 1, 1, 1, 0.6, 4, 0.7, 0.2],
            )[0]
            key = f"k{seed}-{step}"
            live = [model.holds[i] for i in model.order
                    if model.holds[i]["status"] is HoldStatus.ACTIVE and model.holds[i]["expires"] > now]
            if op in ("capture", "release") and not live and rng.random() < 0.9:
                op = "hold"
            if op == "transfer":
                legs = []
                for _ in range(rng.choice([1, 1, 2, 3])):
                    frm, to = rng.sample(list(model.accounts) + (["ghost"] if rng.random() < 0.03 else []), 2)
                    sc = rng.choice(CCYS)
                    tc = rng.choice([sc, sc] + CCYS)
                    avail = (model.accounts[frm]["bal"][sc] - model.accounts[frm]["held"][sc]) if frm in model.accounts else 0
                    amt = amount_for(sc, avail if rng.random() < 0.6 and avail > 0 else None)
                    if rng.random() < 0.02:
                        amt = amt + Decimal(1).scaleb(-(SCALE[sc] + 1))  # excess precision
                    leg = {"from": frm, "to": to, "amount": amt, "currency": sc.value, "target_currency": tc.value}
                    if rng.random() < 0.01:
                        leg["currency"] = rng.choice(["XYZ", "usd"])
                    legs.append(leg)
                parts = {x for leg in legs for x in (leg["from"], leg["to"])}
                vers = {p: version(p) for p in parts}
                call = ("execute_transfers", (key, legs, vers, ts))
            elif op == "hold":
                frm, to = rng.sample(list(model.accounts), 2)
                sc = rng.choice(CCYS)
                tc = rng.choice([sc] + CCYS)
                avail = model.accounts[frm]["bal"][sc] - model.accounts[frm]["held"][sc]
                amt = amount_for(sc, avail if rng.random() < 0.7 and avail > 0 else None)
                exp = (ts if isinstance(ts, datetime) else now) + rng.choices(
                    [timedelta(minutes=2), timedelta(minutes=10), timedelta(minutes=30), timedelta(hours=2),
                     timedelta(hours=10), timedelta(0)],
                    weights=[2, 3, 3, 2, 1, 0.3],
                )[0]
                call = ("create_hold", (key, frm, to, amt, sc.value, version(frm), ts, exp, tc.value))
            elif op in ("capture", "release"):
                pool = live
                if not pool or rng.random() < 0.05:
                    pool = [model.holds[i] for i in model.order] or [None]
                h = rng.choice(pool)
                hid = h["id"] if h else "H-404"
                amount = None
                if h and h["rem"] > 1 and rng.random() < 0.7:
                    amount = to_dec(rng.randint(1, h["rem"] - 1), h["sc"])
                if h and rng.random() < 0.03:
                    amount = to_dec(h["rem"] + 1, h["sc"])
                if h and rng.random() < 0.03:
                    amount = Decimal(rng.randint(1, 99)).scaleb(-(SCALE[h["sc"]] + 1))
                if h and op == "capture":
                    vers = {h["frm"]: version(h["frm"]), h["to"]: version(h["to"])}
                    call = ("capture_hold", (key, hid, vers, ts, amount))
                elif h:
                    call = ("release_hold", (key, hid, version(h["frm"]), ts, amount))
                else:
                    call = ("release_hold", (key, hid, 0, ts, amount))
            elif op == "expire":
                if not isinstance(ts, datetime) or ts.tzinfo is None:
                    ts = now
                call = ("expire_holds", (ts,))
            elif op == "rate":
                s, t = rng.sample(CCYS, 2)
                set_rate(s, t, rng.choice(palette))
                call = None
            elif op == "limit":
                aid = rng.choice(list(model.accounts))
                lim = rng.choices([None, 1, 1000, 20000, 100000, 500000], weights=[2, 0.3, 1, 2, 2, 2])[0]
                call = ("set_daily_limit", (aid, None if lim is None else to_dec(lim, BASE), version(aid)))
            elif op == "status":
                aid = rng.choice(list(model.accounts))
                st = rng.choices([AccountStatus.ACTIVE, AccountStatus.FROZEN, AccountStatus.CLOSED],
                                 weights=[6, 1, 0.5])[0]
                call = ("set_account_status", (aid, st, version(aid)))
            elif op == "account":
                aid = rng.choice(["f", "g", "h"])
                if aid in model.accounts:
                    with self.assertRaises(W.AccountAlreadyExistsError):
                        eng.create_account(aid)
                else:
                    eng.create_account(aid, {"USD": Decimal("50.00"), "JPY": Decimal("5000")})
                    model.new_account(aid, {Currency.USD: 5000, Currency.JPY: 5000}, None)
                call = None
            elif op in ("replay", "conflict") and not committed:
                eng.expire_holds(now)
                model.expire_holds(now)
                call = None
            elif op in ("replay", "conflict"):
                name, args = rng.choice(committed[-12:] if rng.random() < 0.85 else committed)
                args = list(args)
                args[6 if name == "create_hold" else 3] = ts
                if name in ("capture_hold", "release_hold") and args[4] is not None:
                    args[4] = alt(args[4])
                if op == "conflict":
                    if name == "execute_transfers":
                        legs = [dict(leg) for leg in args[1]]
                        legs[0]["amount"] = legs[0]["amount"] + Decimal(1).scaleb(-SCALE[Currency(legs[0]["currency"])])
                        args[1] = legs
                    elif name == "create_hold":
                        args[3] = args[3] + Decimal(1).scaleb(-SCALE[Currency(args[4])])
                    elif name == "capture_hold":
                        args[2] = {k: v + 1 for k, v in args[2].items()}
                    else:
                        args[2] = args[2] + 1
                call = (name, tuple(args))
            if call is not None:
                name, args = call
                expect = getattr(model, name)(*args)  # prediction BEFORE execution
                counts[expect.kind] += 1
                if expect.kind == "error":
                    with self.assertRaises(W.WalletError) as ctx:
                        invoke(eng, name, args)
                    self.assertIs(type(ctx.exception), expect.payload,
                                  f"seed={seed} step={step} {name}: {ctx.exception!r}")
                else:
                    result = invoke(eng, name, args)
                    self.verify_result(name, args, result, expect, model, receipts, committed)
            counts["operations"] += 1
            ledger_seen = self.check_everything(eng, model, days, ledger_seen)
        return counts

    def verify_result(self, name, args, result, expect, model, receipts, committed):
        if expect.kind == "replay":
            self.assertTrue(result.replayed)
            self.assertEqual(result, replace(receipts[expect.payload], replayed=True))
            return
        p = expect.payload
        if name in ("execute_transfers", "create_hold", "capture_hold", "release_hold"):
            self.assertFalse(result.replayed)
            receipts[args[0]] = result
            committed.append((name, args))
        if name == "execute_transfers":
            self.assertEqual(len(result.entries), len(p["entries"]))
            for entry, e in zip(result.entries, p["entries"]):
                self.cmp_entry(entry, e)
            self.assertEqual([s.account_id for s in result.accounts], p["accounts"])
            for s in result.accounts:
                self.cmp_account(s, model, s.account_id)
        elif name == "create_hold":
            self.cmp_hold(result.hold, p["hold"])
            self.cmp_account(result.account, model, p["account"])
        elif name == "capture_hold":
            self.cmp_hold(result.hold, p["hold"])
            self.cmp_entry(result.entry, p["entry"])
            for s in result.accounts:
                self.cmp_account(s, model, s.account_id)
        elif name == "release_hold":
            self.cmp_hold(result.hold, p["hold"])
            self.cmp_account(result.account, model, p["account"])
        elif name == "expire_holds":
            self.assertEqual([h.hold_id for h in result], [h["id"] for h in p["expired"]])
            for snap, h in zip(result, p["expired"]):
                self.cmp_hold(snap, h)
        else:
            self.cmp_account(result, model, args[0])

    def test_shadow_oracle_6000_operations_full_state_after_every_step(self):
        totals = {"ok": 0, "replay": 0, "error": 0, "operations": 0}
        for seed in SEEDS:
            with self.subTest(seed=seed):
                counts = self.run_seed(seed)
                for k in totals:
                    totals[k] += counts[k]
                self.assertEqual(counts["operations"], STEPS)
                # Every outcome class is exercised for every seed.
                self.assertTrue(all(counts[k] > 0 for k in counts), counts)
        self.assertEqual(totals["operations"], len(SEEDS) * STEPS)
        if os.environ.get("ORACLE_REPORT"):
            print(f"[oracle] seeds={SEEDS} totals={totals}", file=sys.stderr)


if __name__ == "__main__":
    unittest.main()
