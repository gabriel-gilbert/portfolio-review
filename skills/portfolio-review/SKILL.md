---
name: portfolio-review
description: Local counterfactual portfolio decision analysis and return bridge from a user's broker export (IBKR Flex XML, IBKR Activity CSV, Generic CSV, or any CSV/TSV/XLSX export via a validated converter). Generates one interactive HTML report with zero rounding drift.
---

# Portfolio Review — Universal AI Agent Skill

Show a self-directed investor, day by day, whether their trades beat freezing their portfolio or simply holding the index — running **100% locally** on their own broker export.

## Core Principles

1. **Deterministic Python does 100% of the math:** Never compute portfolio returns, counterfactuals, cost basis, or reconciliation numbers in prose. Always run the Python engine (`python -m portfolio_review ...`).
2. **You sit in the loop ONLY for the messy last 5%:**
   - Writing a repeatable local converter (`workspace/convert_<broker>.py`) when the user provides an unsupported broker CSV/TSV/XLSX.
   - Resolving genuinely ambiguous non-US tickers or corporate actions.
   - Proposing stock themes, sectors, and geographic locations for user approval (saved once to `workspace/symbols.json`).
3. **Strict local workspace separation:**
   - ALWAYS store statements, `ledger.json`, `symbols.json`, price caches, and generated reports inside **`./workspace/` in the user's current working directory** — NEVER inside an installed plugin cache directory (e.g. `~/.claude/plugins/cache/...`).
   - Verify `./workspace/` is gitignored before copying or creating broker statement files if working inside a git repository.

---

## Finding Python & Package Path (Cross-Platform)

Before running commands, determine the working Python `>= 3.10` binary and module path:
- **macOS / Linux:** usually `python3`.
- **Windows:** usually `py -3` or `python` (do NOT assume `python3` exists on Windows).
- **Module path:**
  - If running from an installed Claude Code plugin without `pip install`, prefix commands with `PYTHONPATH="${CLAUDE_PLUGIN_ROOT}/src"` (PowerShell: `$env:PYTHONPATH = "$env:CLAUDE_PLUGIN_ROOT\src"`).
  - If running from a cloned repository root, prefix with `PYTHONPATH=src`.
  - If using Codex CLI, Antigravity (`agy`), Cursor, or OpenCode from outside the repository, install the package once with `pip install -e <path-to-portfolio-review>` so `<python> -m portfolio_review` works from any folder.

---

## Step-by-Step Workflow

### Step 1 — Locate the Broker Export
Ask the user where their broker statement is (or check `./workspace/statements/`).
- **Supported built-in formats (Tier 1):**
  - Interactive Brokers **Flex Query XML** (`*.xml`, language-independent — recommended)
  - Interactive Brokers **Activity Statement CSV** (`*.csv`, English or French)
  - **Generic 10-column CSV** (`date,kind,symbol,qty,price,proceeds,fee,currency,fx_rate,notes`)
- **Supported via agent converter (Tier 2):** Any CSV, TSV, or XLSX export from any other broker (Schwab, Fidelity, DEGIRO, Trading 212, Robinhood, Saxo, Questrade, Wealthsimple, etc.).
- **Out of scope in v0.1 (warn cleanly):** PDF statements, Spot Crypto (24/7 weekend trading), Futures, CFDs, and coupon-accruing Bonds.

If the user has not exported a file yet, share the relevant instructions from `references/broker-export-guide.md`.

### Step 2 — Import & Validate (`workspace/ledger.json`)
- **Tier 1 (built-in format):**
  ```bash
  PYTHONPATH=<src> <python> -m portfolio_review import workspace/statements/<file> --out workspace/ledger.json
  ```
  - Optional: pass `--overlay <manual_trades.csv|json>` for post-statement fills strictly after `reconciliation.as_of`.
  - Optional: pass `--base-currency <ISO>` to override base currency detection.

- **Tier 2 (any other broker CSV/TSV/XLSX):**
  1. Read `references/ledger-schema.md`.
  2. Inspect the user's file headers and a small sample of rows (never dump full private statements unnecessarily).
  3. Write a clean, repeatable local Python converter at `workspace/convert_<broker>.py` that outputs `workspace/ledger.json`.
     - If the export lacks deposits, cash balances, or ending NAV snapshots, set `"fidelity_mode": "trade_only"` honestly instead of fabricating cash flows.
     - Shift overnight/Sunday equity/FX executions to the next weekday trading session (never leave Saturday/Sunday trade dates).
     - Populate `opt_spec` and `multiplier` on every option position and option trade.
  4. Run the converter and validate deterministically:
     ```bash
     PYTHONPATH=<src> <python> -m portfolio_review validate workspace/ledger.json
     ```
  5. Fix any schema, sign, corporate-action, or reconciliation errors in `workspace/convert_<broker>.py` until `validate` exits `0` with zero errors.

### Step 3 — Resolve Tickers & Classify Holdings (Cached Locally)
1. Check if `workspace/symbols.json` exists.
2. Run a trial build or inspect the unique equity symbols in `workspace/ledger.json`:
   - Confirm non-US exchange tickers map cleanly to Yahoo Finance symbols (e.g. `.L`, `.DE`, `.PA`, `.AS`, `.HK`, `.KS`, `.T`, `.TO`, `.SW`). Note that London `.L` quotes in pence (`GBp`/`GBX`), `ZAc`, and `ILA` are normalized automatically by the engine.
   - If the user has a custom offline price CSV (`date,ticker,close[,adjclose,currency]`), pass `--prices <file>`.
3. **Check the Risk-Free benchmark for the account's base currency:**
   - Built-in live daily Total-Return overnight/T-Bill ETF presets automatically cover **USD** (`SGOV`), **EUR** (`XEON.DE`), **GBP** (`CSH2.L`), **CAD** (`CMR.TO`), **AUD** (`AAA.AX`), and **HKD** (`3053.HK`).
   - For any other base currency (`CHF`, `JPY`, `KRW`, `SGD`, `SEK`, `NOK`, etc.), the engine uses a static `policy_rate` fallback (disclosed in `0_info.md`). Ask or confirm the user's preferred local money-market ETF ticker or historical central-bank rate for their analysis period and save it in `workspace/config.json` (passing `--config workspace/config.json` in Step 4):
     ```json
     {"benchmarks": {"rf": {"mode": "policy_rate", "rate": 0.0125, "name": "Risk-Free (SARON)", "ticker_label": "1.25% CHF RF"}}}
     ```
4. For any unclassified symbols, propose a single compact table with **Display Name**, **Theme(s)**, **Detail**, **Location**, and (if applicable) **Leverage Factor** (e.g. `3.0` for 3× ETPs) and ask the user to confirm or tweak once. Save approved entries to `workspace/symbols.json`:
   ```json
   {
     "AAPL": {"name": "Apple", "themes": ["Consumer Tech"], "detail": "Devices / Services", "location": "USA"},
     "TQQQ": {"name": "3x Nasdaq-100 ETP", "themes": ["Index ETF"], "location": "USA", "leverage_factor": 3.0}
   }
   ```

### Step 4 — Build & Verify Reports
Run the deterministic build:
```bash
PYTHONPATH=<src> <python> -m portfolio_review build \
  --ledger workspace/ledger.json \
  --symbols workspace/symbols.json \
  --cache workspace/price_cache.json
```
Useful flags:
- `--cost-basis fifo` (default is `wac`, Weighted Average Cost)
- `--config workspace/config.json` (optional benchmark/RF, start-date, or phase overrides)
- `--start YYYY-MM-DD` / `--end YYYY-MM-DD`
- `--prices <csv_or_json>` (local price provider / Yahoo fallback)
- `--skip-fetch` (reuse local cache offline)

The build runs all automated accounting checks (reconciliation, exact 0-unit integer conservation across 4 counterfactuals, counterfactual invariance, cross-page parity, Carino return bridge additivity, zero-sign formatting lint, and embedded JavaScript syntax check) and writes to `workspace/reports/analysis_<YYYY-MM-DD>/`:
- `0_info.md` — Executive summary, reconciliation check, and data/methodology disclosures (including Black-Scholes inter-trade option valuation notice if options are present)
- `portfolio_review.html` — The whole interactive report in one self-contained file. It opens on a home page with two pages to choose from, and each page has a **Home** button to go back:
  - Page 1 — Counterfactual Decision Analysis
  - Page 2 — Deep Dive, Return Bridge, Risk Profile, Correlation Heatmap & Trading Habits
- `decision_ledger.csv` — Daily decision ledger behind Page 1

### Step 5 — Present Findings Clearly
Summarize the key takeaways from `0_info.md` (ending NAV, TWR vs. primary benchmark, Carino return bridge, active decision total & efficiency, and any reconciliation warnings or data disclosures) and give the user the exact path of `portfolio_review.html` to open in their browser. Remind them that only ticker symbols and date ranges were queried against Yahoo Finance (unless `--prices` / `--skip-fetch` was used), while all statement data remained local.
