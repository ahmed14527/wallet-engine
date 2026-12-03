"""Verify the reference solution, the starter, and all 8 mutants.

For every mutant this script checks, in order:
  1. the mutant differs from solution/wallet.py by exactly one marked hunk;
  2. the mutant imports cleanly (no SyntaxError/ImportError/NameError);
  3. its designated detecting tests PASS against the reference solution;
  4. the same designated tests FAIL against the mutant through assertion failures or
     domain WalletError outcomes, never through setup/import/attribute/type errors;
  5. the full suite (-W error) fails against the mutant.
A mutant counts as killed only when all five checks hold.
"""

from __future__ import annotations

import difflib
import os
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]

DETECTING_TESTS: dict[str, list[str]] = {
    "m1": [
        "tests.test_wallet_v2.HoldLifecycleTests.test_expiration_exact_boundaries_and_repeated_expiration",
        "tests.test_wallet_time.LazyExpirationTests.test_transfer_at_exact_expiry_lazily_expires_and_commits_once",
    ],
    "m2": [
        "tests.test_wallet_v2.MultiCurrencyAndExchangeRateTests.test_cross_currency_transfer_and_bankers_rounding_midpoints",
    ],
    "m3": [
        "tests.test_wallet_v2.CrossFeatureConsistencyTests.test_scenario_1_hold_captures_at_snapshotted_rate_after_rate_change",
    ],
    "m4": [
        "tests.test_wallet_v2.CrossFeatureConsistencyTests.test_scenario_4_expired_hold_processed_after_daily_boundary_does_not_corrupt_new_day",
        "tests.test_wallet_time.LazyExpirationTests.test_lazy_cross_day_expiry_refunds_original_day_only",
    ],
    "m5": [
        "tests.test_wallet_v2.IdempotencyExpirationTests.test_idempotency_record_contents_and_exact_expiration_boundary",
    ],
    "m6": [
        "tests.test_wallet_v2.HoldLifecycleTests.test_transfer_cannot_spend_held_funds",
    ],
    "m7": [
        "tests.test_wallet_v2.DailyLimitTests.test_capture_hold_does_not_double_count_daily_limit",
    ],
    "m8": [
        "tests.test_wallet.WalletEngineTest.test_failed_later_leg_rolls_back_earlier_legs_completely",
    ],
}

INVALID_KILL = re.compile(
    r"^(SyntaxError|ImportError|ModuleNotFoundError|NameError|AttributeError|TypeError|"
    r"IndentationError|UnboundLocalError|KeyError|RecursionError)\b",
    re.MULTILINE,
)


def run(impl: str, tests: list[str] | None, warnings_as_errors: bool = True) -> tuple[int, str]:
    env = os.environ.copy()
    env["IMPL"] = impl
    cmd = [sys.executable, "-B"]
    if warnings_as_errors:
        cmd += ["-W", "error"]
    cmd += ["-m", "unittest"]
    cmd += tests if tests else ["discover", "-s", "tests"]
    proc = subprocess.run(cmd, cwd=ROOT, env=env, capture_output=True, text=True, check=False)
    return proc.returncode, proc.stdout + proc.stderr


def summary(output: str) -> str:
    ran = re.search(r"^Ran (\d+) tests?", output, re.MULTILINE)
    tail = re.search(r"^(OK.*|FAILED \(.*\))$", output, re.MULTILINE)
    return f"{ran.group(1) if ran else '?'} tests, {tail.group(1) if tail else 'no result line'}"


def hunks(name: str) -> tuple[int, str]:
    ref = (ROOT / "solution" / "wallet.py").read_text(encoding="utf-8").splitlines()
    mut = (ROOT / "mutants" / name / "wallet.py").read_text(encoding="utf-8").splitlines()
    diff = list(difflib.unified_diff(ref, mut, "solution/wallet.py", f"mutants/{name}/wallet.py", n=0, lineterm=""))
    count = sum(1 for line in diff if line.startswith("@@"))
    return count, "\n".join(diff)


def main() -> int:
    ok = True
    code, out = run("solution", None)
    print(f"[{'PASS' if code == 0 else 'FAIL'}] solution full suite (-W error): {summary(out)}")
    ok &= code == 0

    code, out = run("starter", None, warnings_as_errors=False)
    errors = re.findall(r"^(?:FAIL|ERROR): ", out, re.MULTILINE)
    import_problem = bool(re.search(r"ImportError|ModuleNotFoundError|SyntaxError", out))
    starter_ok = code != 0 and errors and not import_problem
    print(f"[{'PASS' if starter_ok else 'FAIL'}] starter fails as expected: {summary(out)}")
    ok &= bool(starter_ok)

    killed = 0
    for name, tests in DETECTING_TESTS.items():
        impl = f"mutants/{name}"
        problems = []
        n_hunks, diff = hunks(name)
        if n_hunks != 1 or "MUTANT" not in diff:
            problems.append(f"expected exactly one marked hunk, found {n_hunks}")
        imp = subprocess.run(
            [sys.executable, "-B", "-W", "error", "-c", "import wallet"],
            cwd=ROOT / "mutants" / name, capture_output=True, text=True, check=False,
        )
        if imp.returncode != 0:
            problems.append("import failed: " + imp.stderr.strip().splitlines()[-1])
        code, out = run("solution", tests)
        if code != 0:
            problems.append("detecting tests fail on the reference solution")
        code, out = run(impl, tests)
        if code == 0:
            problems.append("detecting tests pass on the mutant")
        elif INVALID_KILL.search(out):
            problems.append("detecting tests fail for an invalid reason: " + INVALID_KILL.search(out).group(0))
        detecting = summary(out)
        code, full = run(impl, None)
        if code == 0:
            problems.append("full suite passes on the mutant")
        failing = sorted(set(re.findall(r"^(?:FAIL|ERROR): (test_\w+)", full, re.MULTILINE)))
        if problems:
            ok = False
            print(f"[SURVIVED] {name}: " + "; ".join(problems))
        else:
            killed += 1
            print(f"[KILLED] {name}: designated tests -> {detecting}; full suite -> {summary(full)}")
            print(f"          diff: {diff.splitlines()[2] if len(diff.splitlines()) > 2 else ''}")
            print(f"          failing tests ({len(failing)}): {', '.join(failing)}")
    print(f"\n{killed}/{len(DETECTING_TESTS)} mutants killed for their intended defects")
    return 0 if ok and killed == len(DETECTING_TESTS) else 1


if __name__ == "__main__":
    raise SystemExit(main())
