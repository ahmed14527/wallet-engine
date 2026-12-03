# Running Wallet Engine V2

## Requirements

- Python **3.11+**, standard library only. No third-party packages or virtual environment are required.
- The IANA/DST tests build their zone from an embedded TZif rule, so no system tz database (`tzdata`) is needed. When one is present, the same DST tests also run against `ZoneInfo("America/New_York")`.
- On Windows, make sure `python` is a real interpreter and not the Microsoft Store alias in `...\WindowsApps\python.exe`, which may hang or be inaccessible from sandboxes. Find one with:

```powershell
where.exe python
Get-ChildItem C:\ -Filter python.exe -Recurse -Depth 3 -ErrorAction SilentlyContinue | Select-Object -ExpandProperty FullName
```

The verification below was recorded with `C:\opt\venv\Scripts\python.exe` (Python 3.11.9). Replace `python` with your interpreter path where needed. Every command runs from the project root.

## Test suites

All commands select the implementation with `IMPL` (`solution`, `starter`, or `mutants/mN`).

Linux / macOS:

```bash
IMPL=solution python3 -B -W error -m unittest tests/test_wallet.py -v              # 43 original tests
IMPL=solution python3 -B -W error -m unittest tests/test_wallet_v2.py -v           # 47 V2 tests
IMPL=solution python3 -B -W error -m unittest tests/test_wallet_regressions.py -v  # 14 regression tests (R1-R3)
IMPL=solution python3 -B -W error -m unittest tests/test_wallet_concurrency.py -v  # 8 concurrency tests
IMPL=solution python3 -B -W error -m unittest tests/test_wallet_time.py -v         # 12 lazy-expiry / DST tests
ORACLE_REPORT=1 IMPL=solution python3 -B -W error -m unittest tests/test_wallet_oracle.py -v  # 6,000-op oracle
IMPL=solution python3 -B -W error -m unittest discover -s tests                    # all 125 tests
```

Windows PowerShell:

```powershell
$env:IMPL="solution"; python -B -W error -m unittest discover -s tests
```

```powershell
$env:IMPL="solution"; $env:ORACLE_REPORT="1"; python -B -W error -m unittest tests/test_wallet_oracle.py -v
```

## Three consecutive full-suite runs (warnings as errors)

```powershell
$env:IMPL="solution"
1..3 | ForEach-Object {
    python -B -W error -m unittest discover -s tests
    if ($LASTEXITCODE -ne 0) { throw "Test run $_ failed" }
}
```

```bash
for i in 1 2 3; do IMPL=solution python3 -B -W error -m unittest discover -s tests || exit 1; done
```

## Starter verification (every test must fail, with no import/setup errors)

```bash
IMPL=starter python3 -B -m unittest discover -s tests
```

## Worked examples (executes every PROMPT.md example)

```bash
IMPL=solution python3 -B -W error scripts/run_examples.py
```

## Mutation testing

```bash
python3 -B scripts/build_mutants.py        # regenerate mutants/m1..m8 from solution/wallet.py
python3 -B -W error scripts/run_mutants.py # reference, starter and 8 mutants (about 4 minutes)
IMPL=mutants/m3 python3 -B -W error -m unittest discover -s tests   # one mutant by hand
```

`run_mutants.py` prints `[KILLED]`/`[SURVIVED]` per mutant and ends with `8/8 mutants killed for their intended defects` when every check holds.

## Clean extraction of the submission ZIP

```bash
mkdir -p /tmp/verify_wallet && unzip -q AS-wallet-engine-20261203.zip -d /tmp/verify_wallet
cd /tmp/verify_wallet/AS-wallet-engine-20261203
IMPL=solution python3 -B -W error -m unittest discover -s tests
python3 -B -W error scripts/run_mutants.py
python3 -B -W error scripts/run_examples.py
```

```powershell
Expand-Archive -Path AS-wallet-engine-20261203.zip -DestinationPath $env:TEMP\verify_wallet -Force
Set-Location $env:TEMP\verify_wallet\AS-wallet-engine-20261203
$env:IMPL="solution"; python -B -W error -m unittest discover -s tests
python -B -W error scripts/run_mutants.py
python -B -W error scripts/run_examples.py
```
