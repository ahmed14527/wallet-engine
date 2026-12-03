"""Run the full test suite against the reference solution, starter, and all 8 mutants."""

from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]


def run_impl(impl: str, warnings_as_errors: bool = True) -> tuple[int, str]:
    env = os.environ.copy()
    env["IMPL"] = impl
    cmd = [sys.executable, "-B"]
    if warnings_as_errors:
        cmd.extend(["-W", "error"])
    cmd.extend(["-m", "unittest", "discover", "-s", "tests", "-v"])
    proc = subprocess.run(
        cmd,
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    output = proc.stdout + proc.stderr
    return proc.returncode, output


def extract_failing_tests(output: str) -> list[str]:
    return re.findall(r"^(?:FAIL|ERROR): (test_\w+) ", output, flags=re.MULTILINE)


def main() -> int:
    ok = True

    code, out = run_impl("solution", warnings_as_errors=True)
    if code == 0:
        print("[PASS] solution (warnings as errors)")
    else:
        print("[FAIL] solution FAILED unexpectedly!")
        print(out)
        ok = False

    code, out = run_impl("starter", warnings_as_errors=False)
    failing = extract_failing_tests(out)
    if code != 0 and len(failing) > 0:
        print(f"[PASS] starter fails as expected ({len(failing)} failing/erroring tests)")
    else:
        print("[FAIL] starter did not fail as expected!")
        ok = False

    for i in range(1, 9):
        impl = f"mutants/m{i}"
        code, out = run_impl(impl, warnings_as_errors=True)
        failing = extract_failing_tests(out)
        if code != 0 and failing:
            print(f"[KILLED] {impl}: caught by {len(failing)} test(s): {', '.join(failing)}")
        else:
            print(f"[SURVIVED] {impl}: NOT caught by test suite!")
            ok = False

    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
