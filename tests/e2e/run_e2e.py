#!/usr/bin/env python3
"""
Tiered CLI Runner for iNew Zero-Mocking E2E Test Suite.

Usage:
    d:\\iNew\\.venv\\Scripts\\python.exe -B tests/e2e/run_e2e.py --tier all
    d:\\iNew\\.venv\\Scripts\\python.exe -B tests/e2e/run_e2e.py --tier 1 -v
    d:\\iNew\\.venv\\Scripts\\python.exe -B tests/e2e/run_e2e.py --tier 4 --pattern newsroom
"""
import os
import sys

# Clean-Room: Zero bytecode generation
sys.dont_write_bytecode = True
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

import argparse
import fnmatch
import time
import unittest
from pathlib import Path

E2E_DIR = Path(__file__).resolve().parent
REPO_ROOT = E2E_DIR.parent.parent

for p in (str(E2E_DIR), str(REPO_ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

from e2e_harness import find_forbidden_pyc  # noqa: E402

TIER_FILES = {
    "1": "test_tier1_features.py",
    "2": "test_tier2_boundaries.py",
    "3": "test_tier3_combinations.py",
    "4": "test_tier4_scenarios.py",
}


def _iter_test_cases(suite: unittest.TestSuite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from _iter_test_cases(item)
        else:
            yield item


def _filter_suite(suite: unittest.TestSuite, pattern: str) -> unittest.TestSuite:
    filtered = unittest.TestSuite()
    needle = pattern.lower()
    for case in _iter_test_cases(suite):
        cid = case.id()
        if needle in cid.lower() or fnmatch.fnmatch(cid.lower(), f"*{needle}*"):
            filtered.addTest(case)
    return filtered


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run iNew Zero-Mocking E2E tests.")
    parser.add_argument(
        "--tier",
        choices=["1", "2", "3", "4", "all"],
        default="all",
        help="Which E2E tier to execute (default: all).",
    )
    parser.add_argument(
        "--pattern",
        default=None,
        help="Optional substring or glob pattern to filter test IDs.",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Verbose unittest output (verbosity=2).",
    )
    args = parser.parse_args(argv)

    loader = unittest.TestLoader()
    if args.tier == "all":
        suite = loader.discover(
            start_dir=str(E2E_DIR),
            pattern="test_*.py",
            top_level_dir=str(E2E_DIR),
        )
    else:
        file_pattern = TIER_FILES[args.tier]
        target_file = E2E_DIR / file_pattern
        if not target_file.is_file():
            print(f"[ERROR] Tier {args.tier} test file not found: {target_file}", file=sys.stderr)
            return 1
        suite = loader.discover(
            start_dir=str(E2E_DIR),
            pattern=file_pattern,
            top_level_dir=str(E2E_DIR),
        )

    if args.pattern:
        suite = _filter_suite(suite, args.pattern)

    start = time.monotonic()
    runner = unittest.TextTestRunner(verbosity=2 if args.verbose else 1)
    result = runner.run(suite)
    elapsed = time.monotonic() - start

    forbidden_pyc = find_forbidden_pyc(REPO_ROOT)

    print("\n" + "=" * 70)
    print(f"E2E Summary (tier={args.tier}, pattern={args.pattern or '*'})")
    print(f"  Tests run : {result.testsRun}")
    print(f"  Failures  : {len(result.failures)}")
    print(f"  Errors    : {len(result.errors)}")
    print(f"  Skipped   : {len(result.skipped)}")
    print(f"  Duration  : {elapsed:.2f}s")
    print(f"  .pyc found: {len(forbidden_pyc)}")
    if forbidden_pyc:
        for p in forbidden_pyc[:20]:
            print(f"    [FORBIDDEN PYC] {p}")
    print("=" * 70)

    if result.testsRun == 0:
        print("[ERROR] Zero E2E tests were discovered/executed.", file=sys.stderr)
        return 1
    if not result.wasSuccessful():
        return 1
    if forbidden_pyc:
        print("[ERROR] Clean-room violation: forbidden .pyc files detected.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
