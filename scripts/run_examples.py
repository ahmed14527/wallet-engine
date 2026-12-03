"""Execute every worked example in PROMPT.md against the implementation selected by IMPL.

Each ```python block runs in a fresh namespace with ``wallet`` imported from
$IMPL (default: solution). Any failed ``assert`` or unexpected exception fails the run.
"""

from __future__ import annotations

import importlib
import os
from pathlib import Path
import re
import sys
import traceback

ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    impl = os.environ.get("IMPL", "solution")
    sys.path.insert(0, str((ROOT / impl).resolve()))
    importlib.import_module("wallet")
    text = (ROOT / "PROMPT.md").read_text(encoding="utf-8")
    sections = re.split(r"^### (Example [^\n]*)$", text, flags=re.MULTILINE)
    examples = []
    for title, body in zip(sections[1::2], sections[2::2]):
        for block in re.findall(r"```python\n(.*?)```", body, flags=re.DOTALL):
            examples.append((title.strip(), block))
    failed = 0
    for title, code in examples:
        asserts = len(re.findall(r"^\s*assert ", code, flags=re.MULTILINE))
        try:
            exec(compile(code, title, "exec"), {"__name__": "__example__"})
            print(f"[PASS] {title} ({asserts} assertions)")
        except Exception:  # report and continue so every example is exercised
            failed += 1
            print(f"[FAIL] {title}")
            traceback.print_exc()
    print(f"\n{len(examples) - failed}/{len(examples)} worked examples passed (IMPL={impl})")
    return 1 if failed or not examples else 0


if __name__ == "__main__":
    raise SystemExit(main())
