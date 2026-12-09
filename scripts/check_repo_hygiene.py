#!/usr/bin/env python3
"""Generic public repository hygiene checker (zero personal literals).

Checks the public portfolio-review repository for:
  1. Stray build/OS/runtime artifacts (.DS_Store, Thumbs.db, __pycache__, *.pyc, workspace/)
  2. Unexpected data files (*.csv, *.xml, *.xlsx, *.xls, *.pdf outside whitelisted demo fixtures)
  3. Generic account-ID or local home-directory path leaks
  4. Internal jargon or excluded-feature wording in public docs/templates

Exit code 0 if clean, 1 if any violations are found.
"""
from __future__ import annotations

import os
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

WHITELISTED_DATA_FILES = {
    "examples/demo_ibkr_flex.xml",
    "examples/demo_prices.csv",
    "examples/docs/decision_ledger.csv",
}

FORBIDDEN_DATA_EXTS = {".csv", ".xml", ".xlsx", ".xls", ".pdf"}
FORBIDDEN_NAMES = {".DS_Store", "Thumbs.db"}
FORBIDDEN_DIRS = {"__pycache__", "workspace"}

RE_IBKR_ACCT = re.compile(r"\bU\d{7,9}\b")
RE_SYNTHETIC_ACCT = re.compile(r"^U0{4,}\d+$")
RE_HOME_PATH = re.compile(r"(?:/Users/[A-Za-z0-9._-]+/|/home/[A-Za-z0-9._-]+/|C:\\Users\\[A-Za-z0-9._-]+\\)")

PUBLIC_JARGON_PATTERNS = [
    ("French cost-basis acronym", re.compile(r"\bCUMP\b")),
    ("Internal methodology label", re.compile(r"Pure Freeze B1", re.IGNORECASE)),
    ("Internal audit-round phrasing", re.compile(r"13 audit rounds", re.IGNORECASE)),
    ("Internal guardrail code", re.compile(r"\bG(?:[1-9]|10)\b")),
    ("Excluded chess feature mention", re.compile(r"\bchess\b", re.IGNORECASE)),
]

PUBLIC_DOC_PREFIXES = (
    "README.md",
    "AGENTS.md",
    "CLAUDE.md",
    "pyproject.toml",
    ".claude-plugin/",
    "skills/",
    "src/portfolio_review/__init__.py",
    "src/portfolio_review/render/templates/",
    "examples/docs/",
)


def is_public_doc(rel: str) -> bool:
    return any(rel == p or rel.startswith(p) for p in PUBLIC_DOC_PREFIXES)


def main() -> int:
    violations: list[str] = []
    files_scanned = 0

    for dirpath, dirnames, filenames in os.walk(REPO_ROOT):
        # Skip .git when running inside a git checkout
        if ".git" in dirnames:
            dirnames.remove(".git")

        rel_dir = Path(dirpath).relative_to(REPO_ROOT)

        for d in list(dirnames):
            if d in FORBIDDEN_DIRS:
                rel = (rel_dir / d).as_posix()
                violations.append(f"[FORBIDDEN DIR] {rel}")
                dirnames.remove(d)

        for fn in filenames:
            full = Path(dirpath) / fn
            rel = full.relative_to(REPO_ROOT).as_posix()

            if fn in FORBIDDEN_NAMES or fn.endswith((".pyc", ".pyo")):
                violations.append(f"[FORBIDDEN FILE] {rel}")
                continue

            ext = full.suffix.lower()
            if ext in FORBIDDEN_DATA_EXTS and rel not in WHITELISTED_DATA_FILES:
                violations.append(f"[UNWHITELISTED DATA FILE] {rel}")

            if rel == "scripts/check_repo_hygiene.py":
                continue

            try:
                text = full.read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                continue

            files_scanned += 1

            for m in RE_IBKR_ACCT.finditer(text):
                token = m.group(0)
                if RE_SYNTHETIC_ACCT.match(token) and (
                    rel.startswith("tests/") or rel.startswith("examples/")
                ):
                    continue
                violations.append(f"[ACCOUNT ID PATTERN] {rel}: matched {token!r}")

            for m in RE_HOME_PATH.finditer(text):
                violations.append(f"[HOME PATH LEAK] {rel}: matched {m.group(0)!r}")

            if is_public_doc(rel):
                for label, rx in PUBLIC_JARGON_PATTERNS:
                    m = rx.search(text)
                    if m:
                        violations.append(f"[PUBLIC DOC LINT - {label}] {rel}: matched {m.group(0)!r}")

    if violations:
        print(f"REPO HYGIENE CHECK FAILED ({len(violations)} violation(s) across {files_scanned} files):")
        for v in violations:
            print(f"  - {v}")
        return 1

    print(f"REPO HYGIENE CHECK PASSED: {files_scanned} files scanned, 0 violations.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
