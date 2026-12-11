"""Check confidential values and report staleness without reading unpinned data."""
import argparse
from datetime import datetime, timezone
import os
from pathlib import Path
from urllib.parse import quote, quote_plus

from law_release_package import read_json, require


def verify_no_secret(payload, secret):
    require(secret, "Missing credential for publication leak check")
    patterns = {value.encode("utf-8") for value in (secret, quote(secret, safe=""), quote_plus(secret))}
    for path in payload.rglob("*"):
        if path.is_file():
            data = path.read_bytes()
            require(not any(value in data for value in patterns), "Confidential value in candidate publication")


def report_age(snapshot, now=None):
    clock = now or datetime.now(timezone.utc)
    manifest = read_json(snapshot / "manifest.json")
    status = snapshot / "status.json"
    if not status.exists():
        status = snapshot / "run-status.json"
    observed = read_json(status)["checked_at"] if status.exists() else manifest.get("captured_at")
    if observed is None:
        return "::warning::Last successful law observation time is unknown."
    age = (clock - datetime.fromisoformat(observed)).total_seconds() / 3600
    return ("::warning::" if age > 36 else "") + f"Last successful law observation {observed} ({age:.1f} hours ago)."


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("age", "secrets"))
    parser.add_argument("path", type=Path)
    args = parser.parse_args()
    try:
        if args.mode == "age":
            print(report_age(args.path))
        else:
            verify_no_secret(args.path, os.environ.get("LAW_API_KEY"))
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
