"""Exercise the C06 rotation and publication gates on a pinned snapshot with mock HTTP."""
from collections import Counter, defaultdict
from datetime import datetime, time, timedelta
from io import BytesIO
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from collect_law_attachments import official_sequence
from law_attachment_daily import KST, daily_ledger
from law_attachment_priority import build_report
from law_check_status import instant, query
from law_live_publication import prepare_live
from law_publication import VALIDATION_REF, git, publish, verify_public
from law_release_package import encoded, file_record, read_json, require
from law_revision_refresh import LINK, stamp_observation
from test_law_attachment_daily import Fixture, PDF
from verify_law_c04 import MANIFEST, PIN, verify as rehearse_failure


DAYS = 60
PERIOD = {"weekly": 7, "monthly": 30}
HWP = (bytes.fromhex("d0cf11e0a1b11ae1") + "FileHeader".encode("utf-16-le") + b"HWP Document File").ljust(512, b"\0")
PNG = b"\x89PNG\r\n\x1a\n\x00\x00\x00\x00IEND\xaeB\x60\x82"


class ScheduleFixture(Fixture):
    def __init__(self, index, first_error=None, redirect=None):
        super().__init__()
        self.index = index
        self.first_error = first_error
        self.redirect = redirect

    def https_open(self, request):
        seq = official_sequence(request.full_url)
        body = {"office": HWP, "image": PNG}.get(self.index[seq]["kind"], PDF)
        if not self.calls and self.first_error:
            response = (self.first_error, {"Retry-After": "7200"} if self.first_error == 429 else {}, b"")
        elif seq == self.redirect:
            response = (302, {"Location": LINK.replace("www.", "") + seq}, b"")
            self.redirect = None
        else:
            response = (200, {}, body)
        self.responses[seq] = response
        return super().https_open(request)


def simulate(root, snapshot, plan, stress):
    root.mkdir()
    ledger = root / "ledger.sqlite"
    index = read_json(snapshot / "attachments.json")["attachments"]
    groups = {name: [row["attachment_id"] for row in rows] for name, rows in plan["assignments"].items()}
    require(len(index) == 10613 and [len(group) for group in groups.values()] == [349, 793, 9471],
            "Unexpected C02 inventory")
    start = instant(plan["summary"]["as_of"]).date()
    schedule = {seq: (name, days, pos % days) for name, days in PERIOD.items()
                for pos, seq in enumerate(groups[name])}
    initial = {seq: instant(v) for seq in schedule
               if (v := index[seq].get("verification", {}).get("last_verified_at"))}
    last = dict(initial)
    successes = defaultdict(list)
    missed_first, missed_interval, pending_late = set(), set(), set()
    overdue_events = Counter()
    observed_gaps = {}
    inherited_delay = set()
    change_set = dict.fromkeys(groups["on_change"][:60], "simulated-revision")
    changes = {}
    calendar = []
    for day in range(DAYS):
        date = start + timedelta(days=day)
        full = datetime.combine(date, time(23), KST)
        error = None
        if stress:
            if day == 8:
                changes.update(change_set)
            if day == 20:
                error = 429
            if day == 35:
                error = 500
        usage = Counter()
        last_deferred = 0
        for offset in (0, 35):
            now = full + timedelta(minutes=offset)
            redirect = next(iter(change_set)) if stress and day == 8 and offset == 0 else None
            http = ScheduleFixture(index, error if offset == 0 else None, redirect)
            with daily_ledger(ledger, initialize=day == offset == 0, clock=lambda: now, transport=http) as daily:
                # Use the real scheduler, request handler and format detection. The bodies
                # only exercise recognition here. Full parser checks run in the replay.
                observed, _, deferred = daily.collect(root / "files.sqlite", index, groups, changes)
                require(daily.sent == len(http.calls) and daily.used() <= 96, "Physical request budget discrepancy")
                if offset == 35:
                    require(not (set(http.calls) & wire_first) or error == 500,
                            "Repeated same-day request without retry")
                else:
                    wire_first = set(http.calls)
                usage.update(attempted=daily.sent, deferred=deferred,
                             failed=sum(r["status"] not in ("COLLECTED", "BUDGET_DEFERRED") for r in observed.values()))
                last_deferred = deferred
                if stress and day == 20 and offset == 35:
                    require(daily.sent == 0 and daily.report()["pause_reason"] == "429", "Retry-After was ignored")
                for seq, result in observed.items():
                    row = index[seq]
                    current = stamp_observation(row, result, "a"*64, now.isoformat(), row.get("verification", {}))
                    row["verification"] = current
                    if result["status"] != "COLLECTED" or seq in daily.restored:
                        continue
                    require(instant(daily.verified_at(seq)) == now, "Lost new hash confirmation")
                    successes[seq].append(now.isoformat())
                    if seq in schedule:
                        name, days, phase = schedule[seq]
                        if seq not in last and day > phase:
                            missed_first.add(seq)
                        if seq in last:
                            gap = (now - last[seq]).total_seconds()
                            if len(successes[seq]) > 1:
                                observed_gaps[seq] = max(observed_gaps.get(seq, 0), gap)
                            if gap > days * 86400:
                                (missed_interval if len(successes[seq]) > 1 else inherited_delay).add(seq)
                        last[seq] = now
                    changes.pop(seq, None)
        if not stress and day == 0:
            require(usage["attempted"] > 0, "No initial cohort was tested")
        require(usage["attempted"] <= 96, "Combined evening runs exceeded the budget")
        overdue = Counter()
        for seq, (name, days, phase) in schedule.items():
            if seq not in last and day >= phase:
                missed_first.add(seq)
                overdue[name] += 1
                pending_late.add(seq)
            elif seq in last and now - last[seq] > timedelta(days=days):
                overdue[name] += 1
                pending_late.add(seq)
        overdue_events.update(overdue)
        calendar.append({"date": date.isoformat(), **usage, "last_run_deferred": last_deferred,
                         "overdue": dict(overdue), "new_unique": len(successes), "revision_pending": len(changes)})
    from contextlib import closing
    with closing(sqlite3.connect(ledger)) as db:
        physical = dict(db.execute("SELECT day,count(*) FROM requests GROUP BY day"))
        category = dict(db.execute("SELECT category,count(*) FROM requests GROUP BY category"))
    require(all(row["attempted"] == physical.get(row["date"], 0) for row in calendar), "Ledger mismatch")
    require(not changes, "Unfinished simulated revision")
    if stress:
        require(calendar[8]["attempted"] == 96 and calendar[8]["last_run_deferred"] > 0
                and calendar[20]["attempted"] == 1 and calendar[35]["failed"] >= 1,
                "Stress path did not exercise budget, backoff and retry")
    result = {}
    for name, days in PERIOD.items():
        ids = set(groups[name])
        result[name] = {"files": len(ids), "checked_during_test": len(ids & successes.keys()),
                        "two_successes_during_test": sum(len(successes[seq]) >= 2 for seq in ids),
                        "first_deadline_missed": len(ids & missed_first), "initial_dated": len(ids & initial.keys()),
                        "initial_due_missed": len(ids & inherited_delay),
                        "late_repeat": len(ids & missed_interval),
                        "overdue_on_any_end_of_day": len(ids & pending_late),
                        "overdue_file_days": overdue_events[name],
                        "overdue_on_last_day": calendar[-1]["overdue"].get(name, 0),
                        "max_repeat_gap_hours": max((observed_gaps.get(s, 0) for s in ids)) / 3600}
    return {"requested": sum(physical.values()), "peak": max(physical.values(), default=0), "categories": category,
            "unique": sum(bool(stamps) for stamps in successes.values()), "groups": result,
            "calendar": calendar, "late_ids": sorted(missed_first | inherited_delay | missed_interval | pending_late),
            "successes": {seq: stamps for seq, stamps in successes.items() if stamps}}


def verify_normal(root, snapshot, ref):
    root.mkdir()
    remote, writer = root / "remote.git", root / "writer"
    subprocess.run(["git", "init", "--bare", "-q", str(remote)], check=True)
    subprocess.run(["git", "clone", "-q", str(remote), str(writer)], check=True)
    require(git(writer, "remote", "get-url", "--push", "origin").decode().strip().replace("\\", "/")
            == remote.as_posix(), "Unexpected test remote")
    baseline = read_json(snapshot / "manifest.json")
    base = baseline["base_commit"]
    init = root / "init"
    init.mkdir()
    parent = publish(writer, snapshot, baseline, "empty", init, target=VALIDATION_REF)
    previous = snapshot
    fixed = read_json(snapshot / "laws_data.json")
    originals = fixed["data"]
    dates = []
    comparisons = []
    clock = instant(baseline["captured_at"])
    for n in range(1, 4):
        day = root / str(n)
        day.mkdir()
        batch, payload, readback = (day / kind for kind in ("batch", "payload", "readback"))
        batch.mkdir()
        shutil.copytree(snapshot / "laws_txt", batch / "laws_txt")
        stamp = (clock + timedelta(days=n)).isoformat()
        fixed["metadata"]["latestVersion"] = stamp
        (batch / "laws_data.json").write_bytes(encoded(fixed))
        proof = prepare_live(batch, previous, payload, ref, parent["commit"], base, parent["manifest_sha256"],
                             observation_limit=0)
        candidate = verify_public(payload, base, proof["batch_sha256"], proof["manifest_sha256"])
        child = publish(writer, payload, candidate, parent["commit"], day, target=VALIDATION_REF)
        with ZipFile(BytesIO(git(writer, "archive", "--format=zip", child["commit"]))) as zipfile:
            zipfile.extractall(readback)
        actual = query(readback, child["manifest_sha256"])
        dates.append(actual["body_checked_at"])
        require(actual["body_checked_at"] == stamp and read_json(readback / "laws_data.json")["data"] == originals
                and len(actual["laws"]) == 178 and len(actual["attachments"]) == 10613
                and len(list((readback / "laws_consolidated").glob("*.txt"))) == 11,
                "Normal comparison lost law content, check date or attachments")
        if n > 1:
            require(child["result"] == "VERIFIED_UNCHANGED" and child["snapshot_id"] == parent["snapshot_id"]
                    and git(writer, "diff-tree", "--no-commit-id", "--name-only", "-r",
                            parent["commit"], child["commit"]).decode().strip() == "status.json",
                    "Unchanged payload replaced existing snapshot")
        require(not read_json(payload / "events.json")["events"], "Spurious change event")
        comparisons.append({"date": stamp, "result": child["result"], "commit": child["commit"],
                            "parent": parent["commit"], "manifest_sha256": proof["manifest_sha256"],
                            "unchanged_attachments": len(actual["attachments"]), "body": len(actual["laws"]),
                            "notebooklm": 11})
        previous, parent = readback, child
    require(len(set(dates)) == 3, "Repeated comparison date")
    return comparisons


def main(snapshot, ref, report):
    plan = build_report(snapshot, MANIFEST)
    with TemporaryDirectory() as path:
        root = Path(path).resolve()
        results = {}
        for mode in ("simulate", "normal", "fault"):
            if len(sys.argv) > 4 and sys.argv[4] != mode:
                continue
            if mode == "simulate":
                for scenario in ("healthy", "stress"):
                    print("60-day simulation", scenario, flush=True)
                    results[scenario] = simulate(root / scenario, snapshot, plan, stress=scenario == "stress")
                    print({k: v for k, v in results[scenario].items() if k not in ("successes", "late_ids", "calendar")},
                          flush=True)
            elif mode == "normal":
                results["normal"] = verify_normal(root / "normal", snapshot, ref)
                print(results["normal"], flush=True)
            else:
                fault = root / "fault"
                fault.mkdir()
                results["fault"] = rehearse_failure(snapshot, fault, ref)
                print(results["fault"], flush=True)
    with report.open("xb") as out:
        out.write(encoded({"source": ref, "snapshot_commit": PIN, "manifest": MANIFEST, **results}))


if __name__ == "__main__":
    main(Path(sys.argv[1]).resolve(), sys.argv[2], Path(sys.argv[3]))
