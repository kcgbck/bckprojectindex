"""Plan and measure deadline-based official attachment checks."""

import argparse
from collections import Counter
from datetime import datetime, timedelta, timezone
from math import ceil, lcm
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
from time import monotonic, sleep
from urllib.request import BaseHandler, build_opener

from collect_law_attachments import OfficialRedirect, Transfer, download, official_sequence


SLOT_LIMIT = 96
ROTATION_WORKERS = 4
DAYS = (7, 30)
KST = timezone(timedelta(hours=9))


def interval(row):
    return 7 if row["kind"] in ("pdf", "office") or (
        row["kind"] == "image" and any(owner.get("kind") == "본문" for owner in row["owners"])) else 30


def targets(index, candidates, now, limit):
    groups = {days: [] for days in DAYS}
    for seq in sorted(candidates):
        groups[interval(index[seq])].append(seq)
    counts = {days: len(groups[days]) for days in DAYS}
    due = {days: [] for days in DAYS}
    waiting = Counter()
    unknown = Counter()
    overdue = Counter()
    day = now.astimezone(KST).date().toordinal()
    never_checked = datetime.min.replace(tzinfo=timezone.utc)
    for days, group in groups.items():
        for position, seq in enumerate(group):
            record = index[seq].get("verification", {})
            verified = record.get("last_verified_at")
            if not verified:
                unknown[days] += 1
            elif datetime.fromisoformat(verified) + timedelta(days=days) < now:
                overdue[days] += 1
            value = record.get("next_check_at")
            when = datetime.fromisoformat(value) if value else None
            if when is not None and when <= now:
                due[days].append((when, seq))
            elif when is None:
                # Stagger first checks so starting today does not create a future deadline spike.
                if counts[days] <= SLOT_LIMIT or position % days == day % days:
                    due[days].append((never_checked, seq))
                else:
                    waiting[days] += 1
    for queue in due.values():
        queue.sort()
    demand = {days: counts[days] * (210 // days) for days in DAYS}
    reserved = round(limit * demand[7] / sum(demand.values())) if sum(demand.values()) else 0
    if limit >= 2 and all(due.values()):
        reserved = min(limit - 1, max(1, reserved))
    weekly = min(reserved, len(due[7]))
    monthly = min(limit - weekly, len(due[30]))
    weekly = min(limit - monthly, len(due[7]))
    weekly_files = iter(seq for _, seq in due[7][:weekly])
    monthly_files = iter(seq for _, seq in due[30][:monthly])
    total = weekly + monthly
    selected = [next(monthly_files if (i + 1) * monthly // total > i * monthly // total else weekly_files)
                for i in range(total)]
    stats = {days: {"total": counts[days], "due": len(due[days]) + waiting[days],
                    "eligible_now": len(due[days]), "cohort_waiting": waiting[days], "unknown_age": unknown[days],
                    "overdue_verified": overdue[days], "selected": amount}
             for days, amount in ((7, weekly), (30, monthly))}
    return selected, stats


def capacity(counts, slots_per_day=1):
    horizon = lcm(*DAYS)
    checks = sum(counts[days] * (horizon // days) for days in DAYS)
    average_min = ceil(checks / horizon)
    daily_peak = sum(ceil(counts[days] / days) for days in DAYS)
    return {"cycle_days": horizon, "minimum_average_daily_checks": average_min,
            "balanced_daily_peak_checks": daily_peak, "balanced_slots_per_day": ceil(daily_peak / SLOT_LIMIT),
            "modeled_slots_per_day": slots_per_day,
            "minimum_shortfall_over_cycle": max(0, checks - slots_per_day * SLOT_LIMIT * horizon)}


class RequestDeferred(Exception):
    pass


class IdentityRedirect(OfficialRedirect):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if official_sequence(req.full_url) != official_sequence(newurl):
            raise ValueError("Official attachment redirect identity mismatch")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class RequestBudget(BaseHandler):
    """Apply a shared cap before each HTTP request, including redirect hops."""

    handler_order = 100

    def __init__(self, limit=SLOT_LIMIT, spacing=1.0, seconds=180):
        if not 0 <= limit <= SLOT_LIMIT or spacing < 0:
            raise ValueError("Invalid attachment request budget")
        self.limit = limit
        self.spacing = spacing
        self.requests = Counter()
        self.lock = Lock()
        self.next_request = 0.0
        self.deadline = monotonic() + seconds
        self.stop_status = None
        self.retry_after = None

    def https_request(self, request):
        seq = official_sequence(request.full_url)
        while True:
            with self.lock:
                now = monotonic()
                if self.stop_status or sum(self.requests.values()) >= self.limit or now >= self.deadline:
                    raise RequestDeferred()
                wait = self.next_request - now
                if wait <= 0:
                    self.next_request = now + self.spacing
                    self.requests[seq] += 1
                    return request
            sleep(min(wait, self.deadline - now))

    def https_response(self, request, response):
        if response.code in (403, 429, 503):
            with self.lock:
                if self.stop_status is None:
                    self.stop_status = response.code
                    value = response.headers.get("Retry-After", "")
                    self.retry_after = int(value) if value.isdecimal() and len(value) <= 9 else None
        return response

    def fetch(self, url, maximum):
        try:
            return download(url, maximum, opener=build_opener(IdentityRedirect(), self), attempts=1)
        except RequestDeferred:
            return Transfer("BUDGET_DEFERRED", None, 0, 0)


def audit(index, now, limit=SLOT_LIMIT):
    from law_revision_refresh import OBSERVATION_BYTES, OBSERVATION_SECONDS, receive_changed

    selected, stats = targets(index, set(index), now, limit)
    meter = RequestBudget(limit, seconds=OBSERVATION_SECONDS)
    started = monotonic()
    with TemporaryDirectory() as scratch:
        evidence, received = receive_changed(Path(scratch) / "rotation.sqlite3", index, selected, meter.fetch,
                                             budget=OBSERVATION_BYTES, seconds=OBSERVATION_SECONDS, workers=ROTATION_WORKERS, ordered=True)
    for days in DAYS:
        keys = [seq for seq in selected if interval(index[seq]) == days]
        verified = sum(evidence[seq]["status"] == "COLLECTED" for seq in keys)
        attempted = sum(bool(meter.requests[seq]) for seq in keys)
        stats[days].update(attempted=attempted, verified=verified,
                           failed=attempted - verified, unresolved_due=stats[days]["due"] - verified)
    return {"as_of": now.isoformat(), "request_cap": meter.limit, "http_requests": sum(meter.requests.values()),
            "min_request_spacing_seconds": meter.spacing, "max_in_flight": ROTATION_WORKERS,
            "throttle_status": meter.stop_status,
            "retry_after_seconds": meter.retry_after, "received_bytes": received,
            "elapsed_seconds": round(monotonic() - started, 3), "tiers": stats,
            "statuses": dict(Counter(row["status"] for row in evidence.values())),
            "failure_reasons": dict(Counter(row["failure_detail"] for row in evidence.values()
                                            if row.get("failure_detail"))),
            "observations": evidence,
            "capacity": capacity({days: stats[days]["total"] for days in DAYS})}


def main():
    from law_publication_state import previous_observations
    from law_release_package import encoded, file_record, read_json, require

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot", required=True, type=Path)
    parser.add_argument("--report", required=True, type=Path)
    args = parser.parse_args()
    root = args.snapshot
    pointer = read_json(root / "latest.json")
    manifest = read_json(root / "manifest.json")
    require(pointer["manifest_sha256"] == file_record(root / "manifest.json")["sha256"]
            and pointer["snapshot_id"] == manifest["snapshot_id"], "Pinned attachment pointer is invalid")
    require(file_record(root / "attachments.json") == manifest["files"]["attachments.json"],
            "Pinned attachment index is invalid")
    index = previous_observations(root, manifest, read_json(root / "attachments.json")["attachments"])
    report = audit(index, datetime.now(timezone.utc))
    with args.report.open("xb") as output:
        output.write(encoded(report))


if __name__ == "__main__":
    main()
