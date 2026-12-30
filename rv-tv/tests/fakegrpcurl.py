#!/usr/bin/env python3
"""Stand-in for grpcurl, used by test_starlink.py: prints the saved dish replies (tests/fixtures/dish-*.json, real
answers from 2026-12-30 with the device ids blanked). FAKE_DISH=down makes it fail like an unreachable dish."""
import os
import sys
from pathlib import Path

fx = Path(__file__).resolve().parent / "fixtures"
args = sys.argv[1:]
if os.environ.get("FAKE_DISH") == "down":
    sys.stderr.write("Failed to dial target host \"192.168.100.1:9200\": context deadline exceeded\n")
    sys.exit(1)
req = args[args.index("-d") + 1] if "-d" in args else ""
if "get_status" in req:
    sys.stdout.write((fx / "dish-status.json").read_text())
elif "get_history" in req:
    sys.stdout.write((fx / "dish-history.json").read_text())
else:
    sys.stderr.write("unknown request %r\n" % req)
    sys.exit(1)
