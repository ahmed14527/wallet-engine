# Running Wallet Engine V2

You only need Python 3.11+. No third-party packages, no virtual environment. Check your version:

```bash
python3 --version   # Linux / macOS
python --version    # Windows
```

## Quick Smoke Run on the Reference Implementation

```bash
PYTHONPATH=solution python3 -B -c "from decimal import Decimal; from wallet import WalletEngine; e = WalletEngine(); print(e.create_account('demo', {'USD': Decimal('100.00')}))"
```

```powershell
$env:PYTHONPATH="solution"; python -B -c "from decimal import Decimal; from wallet import WalletEngine; e = WalletEngine(); print(e.create_account('demo', {'USD': Decimal('100.00')}))"
```

## Running Tests

On Windows PowerShell, prefix with `$env:IMPL="solution";` instead of `IMPL=solution` and use `python` instead of `python3`.

- **The 43 original tests:**

```bash
IMPL=solution python3 -B -W error -m unittest tests/test_wallet.py -v
```

- **The 47 V2 tests (multi-currency, holds, partial capture/release, daily limits, idempotency TTL, precision/magnitude regressions, concurrency, and 6,000-step randomized invariants):**

```bash
IMPL=solution python3 -B -W error -m unittest tests/test_wallet_v2.py -v
```

- **Only the 6,000-step deterministic randomized invariant test:**

```bash
IMPL=solution python3 -B -W error -m unittest tests.test_wallet_v2.PropertyAndRandomizedInvariantTests -v
```

- **All 90 tests, with warnings treated as errors:**

```bash
IMPL=solution python3 -B -W error -m unittest discover -s tests -v
```

- **All 90 tests against the starter (all 90 must fail):**

```bash
IMPL=starter python3 -B -m unittest discover -s tests -v
```

## Mutation Testing

- **Run a single mutant (`m1` through `m8`):**

```bash
IMPL=mutants/m1 python3 -B -W error -m unittest discover -s tests -v
```

- **Run everything in one go (`solution` + `starter` + all 8 mutants):**

```bash
python3 -B scripts/run_mutants.py
```

## Extracting and Verifying the Final ZIP Independently

```bash
unzip AS-wallet-engine-20261203.zip -d /tmp/verify_wallet
cd /tmp/verify_wallet/AS-wallet-engine-20261203
IMPL=solution python3 -B -W error -m unittest discover -s tests -v
python3 -B scripts/run_mutants.py
```

```powershell
Expand-Archive -Path AS-wallet-engine-20261203.zip -DestinationPath $env:TEMP\verify_wallet -Force
Set-Location $env:TEMP\verify_wallet\AS-wallet-engine-20261203
$env:IMPL="solution"; python -B -W error -m unittest discover -s tests -v
python -B scripts/run_mutants.py
```
