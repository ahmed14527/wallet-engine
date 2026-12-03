"""Regenerate mutants/m1..m8 from solution/wallet.py.

Each mutant applies exactly one intentional behavioural defect as a literal text
substitution that must match exactly once in the reference solution. Running this
script after any change to the reference keeps every mutant in sync with it.
"""

from __future__ import annotations

from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]

MUTANTS: dict[str, tuple[str, str, str]] = {
    "m1": (
        "Expiration boundary uses < instead of <= (hold not yet expired at expires_at)",
        "    return hold.expires_at <= as_of\n",
        "    return hold.expires_at < as_of  # MUTANT m1\n",
    ),
    "m2": (
        "FX conversion rounds ROUND_HALF_UP instead of ROUND_HALF_EVEN",
        "        result = raw.quantize(quant, rounding=_ROUND_HALF_EVEN)\n",
        "        result = raw.quantize(quant, rounding=__import__('decimal').ROUND_HALF_UP)  # MUTANT m2\n",
    ),
    "m3": (
        "capture_hold settles at the live exchange rate instead of the hold's snapshot",
        "                new_captured_tgt = _hold_settlement_value(hold, new_captured)\n",
        "                new_captured_tgt = (  # MUTANT m3: settles at the live rate\n"
        "                    new_captured if src_ccy is tgt_ccy else _convert_amount(\n"
        "                        new_captured,\n"
        "                        self._rates_view().get((src_ccy, tgt_ccy), (hold.exchange_rate,))[0],\n"
        "                        tgt_ccy,\n"
        "                    )\n"
        "                )\n",
    ),
    "m4": (
        "Expiration refunds daily usage to the expiry timestamp's day, not hold.daily_limit_day",
        "            self.usage[aid], hold.daily_limit_day, hold.remaining_daily_limit_amount, self.base\n",
        "            self.usage[aid], as_of.date(), hold.remaining_daily_limit_amount, self.base  # MUTANT m4\n",
    ),
    "m5": (
        "Idempotency TTL boundary uses <= instead of < (key still active at expires_at)",
        "        if ts_utc < record.expires_at:\n            if record.request_fingerprint != fingerprint:\n",
        "        if ts_utc <= record.expires_at:  # MUTANT m5\n            if record.request_fingerprint != fingerprint:\n",
    ),
    "m6": (
        "Transfers check total balance, so funds reserved by active holds can be spent",
        "                    available = _decimal_sub(\n"
        "                        draft.bal[leg.from_account][leg.currency],\n"
        "                        draft.held[leg.from_account][leg.currency],\n"
        "                        leg.currency,\n"
        "                    )\n",
        "                    available = draft.bal[leg.from_account][leg.currency]  # MUTANT m6\n",
    ),
    "m7": (
        "capture_hold adds captured daily-limit value to usage again (double counting)",
        "                new_remaining_dl = _decimal_sub(contribution, new_captured_dl, base)\n",
        "                new_remaining_dl = _decimal_sub(contribution, new_captured_dl, base)\n"
        "                _add_usage(draft.usage[hold.from_account], self._calendar_day(ts_utc),  # MUTANT m7\n"
        "                           _decimal_sub(new_captured_dl, hold.captured_daily_limit_amount, base), base)\n",
    ),
    "m8": (
        "execute_transfers publishes each leg before later legs are validated (non-atomic)",
        "                    draft.bal[leg.to_account][leg.target_currency] = _decimal_add(\n"
        "                        draft.bal[leg.to_account][leg.target_currency],\n"
        "                        target_amount,\n"
        "                        leg.target_currency,\n"
        "                    )\n",
        "                    draft.bal[leg.to_account][leg.target_currency] = _decimal_add(\n"
        "                        draft.bal[leg.to_account][leg.target_currency],\n"
        "                        target_amount,\n"
        "                        leg.target_currency,\n"
        "                    )\n"
        "                    with self._meta:  # MUTANT m8: live state mutated mid-validation\n"
        "                        self._accounts.update(\n"
        "                            {a: _replace(s, balances=MappingProxyType(dict(draft.bal[a])))\n"
        "                             for a, s in states.items()})\n",
    ),
}


def main() -> int:
    source = (ROOT / "solution" / "wallet.py").read_text(encoding="utf-8")
    for name, (description, old, new) in MUTANTS.items():
        count = source.count(old)
        if count != 1:
            print(f"[ERROR] {name}: anchor matched {count} times ({description})")
            return 1
        target = ROOT / "mutants" / name / "wallet.py"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(source.replace(old, new), encoding="utf-8", newline="\n")
        print(f"[BUILT] {name}: {description}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
