# Portfolio Review — AI Agent Instructions

This repository provides a local, deterministic Python engine and Universal AI Agent Skill for counterfactual portfolio analysis.

Follow the full workflow in **`skills/portfolio-review/SKILL.md`**.

## Quick Rules for Coding Agents (Codex, Cursor, Gemini CLI / Antigravity, OpenCode, Claude Code)
1. **Zero LLM arithmetic:** Never compute portfolio returns, counterfactual deltas, or cost basis in prose. Always run `python -m portfolio_review` (using `python3` on macOS/Linux or `py -3` / `python` on Windows, with `PYTHONPATH=src` if not installed via `pip install -e .`).
2. **Local workspace:** Always place user statements, `ledger.json`, `symbols.json`, caches, and generated HTML reports in `./workspace/` (gitignored) in the user's current working directory.
3. **Unsupported brokers:** Inspect a small sample of the user's CSV/TSV/XLSX export, read `skills/portfolio-review/references/ledger-schema.md`, write a repeatable converter `workspace/convert_<broker>.py`, and iterate until `python -m portfolio_review validate workspace/ledger.json` passes with 0 errors.
4. **Tests:** Run the zero-dependency stdlib test suite with:
   ```bash
   PYTHONPATH=src python3 -m unittest discover -s tests -v
   ```
