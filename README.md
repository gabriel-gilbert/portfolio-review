# Portfolio Review

A local performance review of your own broker export. Portfolio Review replays every trade and measures what your decisions added or cost compared with not trading, holding the Nasdaq-100 or S&P 500, a risk-free rate, or cash. It then breaks down your return (stock selection, leverage, financing), risk and drawdown, correlations, exposure, P&L and trading habits.

It runs entirely on your computer: a zero-dependency Python CLI (Python 3.10+, standard library only), also packaged as a Claude Code plugin and as an agent skill for Codex CLI, Cursor, Gemini CLI / Antigravity and OpenCode. Interactive Brokers exports and a generic CSV are supported out of the box; other brokers go through an agent-written converter that is checked before any report is built.

**[Live demo](https://gabriel-gilbert.github.io/portfolio-review/)** (fictional account, real 2025 market data) · [Install](#install) · [What's in the reports](#whats-in-the-reports) · [Privacy](#privacy--methodology-disclosures) · Retrospective analytics, not financial advice.

[![Decision analysis report: key figures and the waterfall of what each type of decision added or cost against the Nasdaq-100](examples/docs/img/decision-analysis.png)](https://gabriel-gilbert.github.io/portfolio-review/1_decision_analysis.html)

---

## What's in the reports

Two interactive HTML reports and a CSV ledger, written to a local folder. Every figure comes from the Python engine and passes automated accounting checks (reconciliation with your statement, exact sums across every view) before the reports are written.

**The screenshots below are examples: a few sections out of two much longer reports.** To see everything, with hover details and the switch between Nasdaq-100, S&P 500, risk-free and cash, **[open the live demo](https://gabriel-gilbert.github.io/portfolio-review/)** (fictional account, real 2025 market data). Click any screenshot to open that section in the demo.

<table>
<tr>
<td colspan="2" valign="top">
<a href="https://gabriel-gilbert.github.io/portfolio-review/1_decision_analysis.html"><img src="examples/docs/img/counterfactual-path.png" alt="Counterfactual path: for each day, where the account would have finished if trading had stopped that day, against the live gap to the Nasdaq-100"></a>
<br><b>Counterfactual path: trading vs. stopping</b><br>
For every day of the period: where you would have finished against the index if you had stopped trading that day (blue), next to your live gap to the index on that day (amber, dashed). Where the blue line sits above its Dec 31 end point, the trades made afterwards cost money; where it sits below, they added value.
</td>
</tr>
<tr>
<td width="50%" valign="top">
<a href="https://gabriel-gilbert.github.io/portfolio-review/2_deep_dive.html#sec1"><img src="examples/docs/img/vs-benchmark.png" alt="Account value compared with the same deposits invested in the Nasdaq-100"></a>
<br><b>You vs. the index</b><br>
Your account next to the same deposits invested in the Nasdaq-100 or S&amp;P 500 on the day they arrived.
</td>
<td width="50%" valign="top">
<a href="https://gabriel-gilbert.github.io/portfolio-review/2_deep_dive.html#sec2"><img src="examples/docs/img/return-bridge-risk.png" alt="Return bridge and risk and drawdown table"></a>
<br><b>Return bridge and risk</b><br>
Benchmark + stock selection + leverage + financing = your return, with volatility, max drawdown, Sharpe and Sortino.
</td>
</tr>
<tr>
<td width="50%" valign="top">
<a href="https://gabriel-gilbert.github.io/portfolio-review/2_deep_dive.html#sec3"><img src="examples/docs/img/correlations.png" alt="Correlation heatmap of current holdings grouped by theme"></a>
<br><b>Correlations</b><br>
How your holdings move together, grouped by theme, with the effective number of independent bets.
</td>
<td width="50%" valign="top">
<a href="https://gabriel-gilbert.github.io/portfolio-review/2_deep_dive.html#sec4"><img src="examples/docs/img/pnl.png" alt="Profit and loss by theme and by stock"></a>
<br><b>Where the money was made</b><br>
Period P&amp;L by theme, location and stock, including options, dividends, margin interest and fees.
</td>
</tr>
<tr>
<td width="50%" valign="top">
<a href="https://gabriel-gilbert.github.io/portfolio-review/2_deep_dive.html#sec5"><img src="examples/docs/img/exposure.png" alt="Gross, net and effective exposure over time"></a>
<br><b>Exposure and leverage over time</b><br>
Gross, net and effective exposure, plus rolling volatility against the benchmark.
</td>
<td width="50%" valign="top">
<a href="https://gabriel-gilbert.github.io/portfolio-review/2_deep_dive.html#sec6"><img src="examples/docs/img/trading-habits.png" alt="Trading habits: holding periods, outcomes after selling, costs"></a>
<br><b>Trading habits</b><br>
Holding periods, win rate, what happened after you sold, and trading and financing costs.
</td>
</tr>
</table>

**Not shown above, also in the reports:** whether your decisions improve over time (phases and rolling efficiency), decision quality by leverage level, an option exit-timing audit, decision impact per stock, rolling volatility against the benchmark, and a full daily decision ledger (also exported as `decision_ledger.csv`). **[Explore all sections in the live demo →](https://gabriel-gilbert.github.io/portfolio-review/)**

---

## Install

### Claude Code (plugin)

Add the marketplace, then install the plugin:

```text
/plugin marketplace add gabriel-gilbert/portfolio-review
/plugin install portfolio-review@portfolio-review-marketplace
```

Put your broker statement in `./workspace/statements/` in your working folder and run **`/portfolio-review:portfolio-review`**. The agent imports and validates the statement, asks you once to confirm themes for your stocks, and writes the reports to `./workspace/reports/`.

To try a local clone without installing: `claude --plugin-dir /path/to/portfolio-review`.

### Python CLI (no AI agent needed for built-in formats)

```bash
git clone https://github.com/gabriel-gilbert/portfolio-review.git
cd portfolio-review

# 1. Place your IBKR Flex XML, IBKR Activity CSV (EN/FR), or Generic CSV in workspace/statements/
PYTHONPATH=src python3 -m portfolio_review import workspace/statements/my_statement.xml --out workspace/ledger.json

# 2. Validate cash, positions, corporate actions, and reconciliation
PYTHONPATH=src python3 -m portfolio_review validate workspace/ledger.json

# 3. Build both reports (fetches daily market closes & caches them in workspace/price_cache.json)
PYTHONPATH=src python3 -m portfolio_review build --ledger workspace/ledger.json
```

*(Optional: install once with `pip install -e .` to run `portfolio-review import|validate|build` without setting `PYTHONPATH`. On Windows use `py -3` or `python`.)*

### Codex CLI, Antigravity, Cursor, Gemini CLI, OpenCode (agent skill)

Install the zero-dependency Python package once so `python3 -m portfolio_review` works from any folder:

```bash
pip install -e /path/to/portfolio-review
# Or directly from GitHub:
# pip install git+https://github.com/gabriel-gilbert/portfolio-review.git
```

Then symlink the skill directory:

```bash
# Codex CLI (verify with `/skills`, invoke with `$portfolio-review`)
mkdir -p ~/.agents/skills
ln -sfn /path/to/portfolio-review/skills/portfolio-review ~/.agents/skills/portfolio-review

# Antigravity (agy)
mkdir -p ~/.gemini/config/skills
ln -sfn /path/to/portfolio-review/skills/portfolio-review ~/.gemini/config/skills/portfolio-review
```

*(Per-project shortcut: symlinking into `<project>/.agents/skills/portfolio-review` is auto-discovered by both Codex CLI and `agy`, or simply open this repo directly — `AGENTS.md` loads automatically across Codex, Cursor, Gemini CLI / Antigravity, and OpenCode.)*

### Other brokers

For any unsupported broker CSV/TSV/XLSX (Schwab, Fidelity, DEGIRO, Trading 212, Robinhood, Saxo, etc.), the agent writes a small local converter (`workspace/convert_<broker>.py`) and verifies it deterministically with `validate` before building anything.

---

## About the Demo

**[Open the live demo](https://gabriel-gilbert.github.io/portfolio-review/)**: both interactive reports, built from `examples/demo_ibkr_flex.xml`. Nothing to install. (Offline copy: `examples/docs/index.html`.)

- **Period:** Jan 3 – Dec 31, 2025, a completed past year (reports generated in Dec 2026).
- **Account:** fictional USD margin account (made-up trades and deposits).
- **Market data:** real. 10:30 a.m. ET fill prices and daily closes, dividends, Netflix's 10-for-1 split (Nov 17, 2025) and Fed Funds-based margin interest. `examples/demo_prices.csv` uses split-adjusted closes (Yahoo Finance convention).
- **Estimated:** only the NVDA option premiums (Black-Scholes), because historical option quotes aren't publicly available.

Rebuild the demo locally in a few seconds (completely offline, no network required):

```bash
# macOS / Linux (on Windows use `py -3` or `python` and set PYTHONPATH=src)
PYTHONPATH=src python3 -m portfolio_review import examples/demo_ibkr_flex.xml --out workspace/demo_ledger.json
PYTHONPATH=src python3 -m portfolio_review build \
  --ledger workspace/demo_ledger.json \
  --symbols examples/demo_symbols.json \
  --prices examples/demo_prices.csv \
  --skip-fetch \
  --out workspace/reports/demo
```

---

## How It Works

### Report files

- `1_decision_analysis.html` + `decision_ledger.csv`: counterfactual decision analysis.
- `2_deep_dive.html`: return bridge, risk, correlations, P&L, exposure and trading habits.
- `0_info.md`: run summary and methodology disclosures (option estimates, risk-free source, warnings).

### Methodology

1. **Counterfactual Decision Analysis (`1_decision_analysis.html`)**
   - **Portfolio-Freeze Counterfactual:** Evaluates every active trading day against 4 live-switchable base-currency benchmarks (**Nasdaq-100**, **S&P 500**, **Risk-Free**, and **Cash 0%**).
   - **Exact 1× Equity vs. Margin Separation:** Positive free cash is benchmarked at 1× in your base currency (zero foreign-FX drift); debt-funded trades above 1× are evaluated against calibrated margin debit rates with short-sale proceeds locked as collateral.
   - **Order-Independent Shapley Carry & Zero-Drift Rounding:** Every hero tile, waterfall bar, monthly bar, phase card, per-symbol footer, and daily 7-bucket ledger row (`Buys + Sales + Shorts + Options + Intraday + FX + Fees`) sums with **exact 0-unit rounding drift**.
   - **Option Exit-Timing Audit:** Pro-rata Weighted Average Cost option matching with early-exit vs. hold-to-expiry comparison.
2. **Deep Dive & Return Bridge (`2_deep_dive.html`)**
   - **Milestone-Exact Carino Return Bridge:** Cleanly decomposes `Benchmark + 1× Stock Selection + Leverage + Financing = Actual Return`.
   - **Risk & Drawdown Profile:** Weekday-to-weekday compounded CAGR Sharpe, standard Sortino vs. your base-currency risk-free series, and max drawdown.
   - **Interactive Stock Correlation Heatmap:** Period (`Start` / `3M` / `6M` / `1Y`), Weekly/Daily, and `Base` / `Local` / `USD` toggles with Effective Independent Bets (`N_eff`).
   - **P&L & Closed-Trade Habits:** Period P&L by theme, location, and stock; gross/net/effective exposure over time; Weighted Average Cost (default) or `--cost-basis fifo` closed-trade holding-period breakdown and post-sale outcome audit.

---

## Supported Scope (v0.1)

| Category | Supported in v0.1 | Deferred / Out of Scope |
|---|---|---|
| **Built-in Adapters** | IBKR Flex XML (any UI language), IBKR Activity CSV (EN/FR), Generic 10-column CSV (+ `--overlay` post-statement fills) | Named Schwab / Fidelity / DEGIRO / Trading 212 / Robinhood adapters — PRs with **redacted real exports** welcome! |
| **Other Brokers** | Any CSV/TSV/XLSX via AI-agent converter checked by `validate` (supports `full_ledger` and honest `trade_only` modes) | PDF statements |
| **Asset Classes** | Stocks, ETFs, ADRs/GDRs, Leveraged ETPs, Equity/Index Options | Spot Crypto (24/7 weekend trading), Futures, CFDs, Bonds |
| **Currencies & RF Benchmarks** | Any ISO-4217 base currency (`USD`, `EUR`, `GBP`, `CAD`, `AUD`, `HKD`, `CHF`, `JPY`, etc.), minor-unit normalization (`GBp`/`GBX`, `ZAc`, `ILA`), automatic USD FX triangulation; live daily TR overnight/T-Bill ETFs for `USD` (`SGOV`), `EUR` (`XEON.DE`), `GBP` (`CSH2.L`), `CAD` (`CMR.TO`), `AUD` (`AAA.AX`), `HKD` (`3053.HK`), and overridable policy-rate RF fallback for other currencies | — |
| **Market Data** | Yahoo Finance public chart endpoint (cached locally) OR user-supplied offline CSV/JSON via `--prices` | Paid market-data APIs |

---

## Privacy & Methodology Disclosures

- **Local execution:** Your brokerage statements, quantities, cash balances, trade prices, and P&L never leave your machine.
- **Market price lookups:** By default, historical closes are fetched directly from Yahoo Finance's public chart endpoint using only **ticker symbols and date ranges** — meaning Yahoo can see which tickers you held or traded (never your quantities, cash, or returns). For 100% air-gapped operation, supply your own prices CSV/JSON via `--prices <file> --skip-fetch`.
- **Option marks between trades:** Because Yahoo Finance does not serve historical option chains, daily option valuations between broker trade dates are Black-Scholes estimates calibrated to the nearest trade mark's implied volatility (disclosed plainly in `0_info.md`).
- **Risk-free benchmark rates:** For `USD`, `EUR`, `GBP`, `CAD`, `AUD`, and `HKD`, the risk-free curve uses live daily Total-Return (`adjclose`) overnight/T-Bill ETFs from Yahoo Finance. For other base currencies, a constant policy-rate fallback is used and disclosed in `0_info.md` — override `benchmarks.rf` via `--config workspace/config.json` for historical multi-year precision.
- **Maintenance note:** Because Yahoo Finance's undocumented chart endpoint and broker export headers occasionally change, this tool is designed to be low-maintenance and zero-server-cost with a swappable price provider (`--prices` CSV/JSON fallback).

---

## Running Tests

Zero third-party packages required (uses Python's built-in `unittest`):

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

---

## Disclaimer

*Retrospective educational analytics only — not financial, investment, or tax advice.*
