# Money-workflow golden set

Offline fixture scoreboard for Pergamon's non-API access layer. It covers three
workflows and six fixed-host sources:

| Workflow | Sources | Fixtures |
| --- | --- | --- |
| Growth signals | Texas TDLR active licenses; Texas Comptroller franchise tax status | `tdlr_carrier.html`, `texas_comptroller_tesla.json` |
| Counterparty risk | FMCSA SAFER carrier snapshot; trade.gov Consolidated Screening List | `fmcsa_264184.html`, `csl_subset.csv` |
| Property risk | FEMA NFHL flood zone lookup; NOAA NCEI Storm Events | `fema_miami.json`, `storm_georgia.csv` |

Run `uv run --frozen python scripts/acceptance/money/evaluate.py`. It replays the
captured fixtures through the real adapters with a mocked HTTP transport,
compares the 42 labeled records and 120 expected fields, and fails below 95%
field precision or 100% evidence coverage. The live equivalents are in
`docs/verification/adapters-20261214T185141972155.jsonl`.
