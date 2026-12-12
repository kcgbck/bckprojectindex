"""Three separate fake-clock Actions executions sharing one durable validation ref."""
from datetime import datetime, timedelta
from pathlib import Path
import argparse
import tempfile

from law_attachment_daily import KST
from law_attachment_state import LedgerState, REF, durable_daily
from law_publication import remote_commit
from law_release_package import encoded, require
from test_law_attachment_daily import Fixture, groups, rows


START = datetime(2026, 12, 12, 23, tzinfo=KST)
RECOVERY = START + timedelta(minutes=35)
MIDNIGHT = START + timedelta(hours=1)


def work(daily, selected, changed):
    with tempfile.TemporaryDirectory() as folder:
        return daily.collect(Path(folder) / "checks.sqlite3", selected, groups(selected), changed)


def interrupt(repository, stream):
    index = rows(108)
    http = Fixture(interrupt=19)
    with durable_daily(repository, stream, initialize=True, clock=lambda: START, transport=http) as (daily, state):
        state.phase = "23:00"
        work(daily, index, dict.fromkeys(index, "mock-v1"))
        raise AssertionError("Mock worker did not stop at reservation 19")


def inspect(repository, stream):
    state = LedgerState(repository, stream)
    require(state.phase == "23:00" and state.loaded["grant"]["through"] == 24
            and len(state.loaded["rows"]["requests"]) == 16, "Interrupted grant was not stored")
    require(sum(row[3] == "DONE" for row in state.loaded["rows"]["work"]) == 16, "Successful checks were lost")
    return {"phase": state.phase, "commit": state.commit, "checkpointed_requests": 16,
            "conservatively_held": 8, "reported_interruption_at": 19}


def recover(repository, stream):
    index = rows(108)
    http = Fixture()
    with durable_daily(repository, stream, clock=lambda: RECOVERY, transport=http) as (daily, state):
        require(state.phase == "23:00" and state.restored_grant == 8 and state.inherited_charge == 24,
                "23:35 must reuse the 23:00 state")
        received = {seq: (stamp, sha) for seq, stamp, sha in daily.db.execute(
            "SELECT seq,verified,digest FROM work WHERE state='DONE'")}
        require(len(received) == 16 and all(stamp == START.isoformat() and sha for stamp, sha in received.values()),
                "Successful verification metadata was lost")
        held = {seq for seq, in daily.db.execute("SELECT seq FROM work WHERE state='RESERVED'")}
        require(len(held) == 8, "Unconfirmed IDs did not survive")
        preceding = state.commit
        state.phase = "23:35"
        work(daily, index, dict.fromkeys(index, "mock-v1"))
        require(daily.sent == len(http.calls) == len(set(http.calls)) == 72
                and daily.used() == 96 and not ((received.keys() | held) & set(http.calls)),
                "23:35 exceeded the cap or repeated a prior ID")
        report = daily.report() | {"phase": state.phase, "restored_checks": len(received),
                                   "inherited_charge": state.inherited_charge, "duplicate_ids": 0,
                                   "parent": preceding}
    return report | {"commit": state.commit}


def midnight(repository, stream):
    index = rows(108)
    http = Fixture()
    with durable_daily(repository, stream, clock=lambda: MIDNIGHT, transport=http) as (daily, state):
        require(state.phase == "23:35" and not daily.used() and state.loaded["grant"] is None,
                "New KST day must open after restoring the 23:35 checkpoint")
        previous = daily.db.execute("SELECT count(*) FROM requests WHERE day=?", (START.date().isoformat(),)).fetchone()[0]
        require(previous == 96, "Previous day balance was lost")
        success = {seq for seq, in daily.db.execute("SELECT seq FROM work WHERE state='DONE'")}
        require(len(success) == 88, "Previous success evidence was lost")
        state.phase = "00:00"
        work(daily, index, dict.fromkeys(index, "mock-v1"))
        require(daily.used() == daily.sent == len(http.calls) == 20 and not success.intersection(http.calls),
                "Midnight did not resume only the remaining checks")
        counts = dict(daily.db.execute("SELECT day,count(*) FROM requests GROUP BY day"))
        require(counts == {START.date().isoformat(): 96, MIDNIGHT.date().isoformat(): 20}, "KST day counts mismatch")
        require(daily.db.execute("SELECT count(*) FROM work WHERE state='DONE'").fetchone()[0] == 108,
                "Unfinished midnight backlog")
        report = daily.report() | {"phase": state.phase, "day_counts": counts, "previous_success": len(success),
                                   "remaining_files": 0, "duplicate_ids": 0}
    return report | {"commit": state.commit}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("interrupt", "inspect", "recover-2335", "midnight"))
    parser.add_argument("--repository", type=Path, default=Path("."))
    parser.add_argument("--stream", required=True)
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()
    repo = args.repository.resolve()
    func = {"interrupt": interrupt, "inspect": inspect, "recover-2335": recover, "midnight": midnight}[args.phase]
    result = func(repo, args.stream)
    require(result["commit"] == remote_commit(repo, REF), "State was not preserved remotely")
    data = encoded(result)
    if args.report:
        with args.report.open("xb") as fd:
            fd.write(data)
    print(data.decode("utf-8"))


if __name__ == "__main__":
    main()
