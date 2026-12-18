"""Replay the isolated carry route with the published inventory and fixture HTTP."""

import argparse
from datetime import datetime, time, timedelta
from email.message import Message
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import tarfile
from tempfile import TemporaryDirectory
from urllib.request import HTTPSHandler
from urllib.response import addinfourl
from zipfile import ZipFile

from collect_law_attachments import official_sequence
from law_attachment_daily import KST, SLOT_LIMIT, collect_current
from law_attachment_state import SCHEDULER_CARRY_LEDGER_REF
from law_publication import git
from law_publication_state import previous_observations
from law_release_package import read_json
from law_revision_impact import revision_impact
from law_revision_refresh import refresh
from law_version_events import read_registry, read_snapshot
from verification.carry_trial.readback_carry import verify_ledger
from verification.law_attachment_carry import (
    PREVIOUS, PREVIOUS_DAY, PREVIOUS_MANIFEST, TRIAL_DAY, carry_evidence, carry_result,
    require_unchanged_completed, resumed_ledger,
)


class FixtureTransport(HTTPSHandler):
    def __init__(self, index):
        import pymupdf
        from PIL import Image

        super().__init__()
        self.index = index
        self.calls = []
        office, image = BytesIO(), BytesIO()
        with ZipFile(office, "w") as archive:
            archive.writestr("mimetype", "application/hwp+zip")
            archive.writestr("Contents/content.hpf", "<fixture/>")
            archive.writestr("Contents/section0.xml", "<fixture/>")
        Image.new("RGB", (4, 4), "white").save(image, format="PNG")
        with pymupdf.open() as pdf:
            pdf.new_page()
            self.pdf = pdf.tobytes()
        self.bodies = {"office": office.getvalue(), "image": image.getvalue()}

    def https_open(self, request):
        seq = official_sequence(request.full_url)
        self.calls.append(seq)
        body = self.bodies.get(self.index[seq]["kind"], self.pdf)
        headers = Message()
        headers["Content-Length"] = str(len(body))
        result = addinfourl(BytesIO(body), headers, request.full_url, 200)
        result.msg = "Isolated fixture"
        return result


def main(repo, output, takeover_ledger=None):
    with TemporaryDirectory(prefix="law-attachment-live-route-") as scratch:
        root = Path(scratch)
        previous = root / "previous"
        with tarfile.open(fileobj=BytesIO(git(repo, "archive", PREVIOUS))) as archive:
            archive.extractall(previous, filter="data")
        manifest_raw = (previous / "manifest.json").read_bytes()
        manifest = json.loads(manifest_raw)
        assert sha256(manifest_raw).hexdigest() == PREVIOUS_MANIFEST
        for name in ("revision-impact.json", "attachments.json", "run-status.json", "catalog.json", "laws_data.json"):
            payload = (previous / name).read_bytes()
            assert manifest["files"][name] == {"bytes": len(payload), "sha256": sha256(payload).hexdigest()}
        raw_index, _, observed, completed, _, _ = carry_evidence(previous)
        require_unchanged_completed(previous, previous, completed)
        index = previous_observations(previous, manifest, raw_index)
        snapshot = read_snapshot(previous / "laws_data.json", read_registry(repo / "config" / "law_registry.json"))
        rows = {str(row["id"]): row for row in read_json(previous / "laws_data.json")["data"]}
        catalog = read_json(previous / "catalog.json")["items"]
        impact, ids = revision_impact(rows, rows, snapshot, snapshot)
        assert len(rows) == 178 and ids == index.keys() and not impact["requires_revalidation"]

        remote = root / "state.git"
        git(root, "clone", "--bare", "--shared", "--quiet", str(repo), str(remote))
        git(root, "clone", "--no-checkout", "--shared", "--quiet", str(remote), "runner")
        runner = root / "runner"
        http = FixtureTransport(index)
        gap = datetime.combine(PREVIOUS_DAY + timedelta(days=1), time(0, 10), KST)
        trial = datetime.combine(TRIAL_DAY, time(15, 10), KST)
        for early in (observed, gap):
            try:
                with resumed_ledger(runner, previous, 1, clock=lambda: early, transport=http):
                    raise AssertionError("Early run was admitted")
            except ValueError as error:
                assert "outside its KST date" in str(error)
        assert not http.calls

        previous_receipts = []
        run_id = 1
        lookup_run = None
        if takeover_ledger:
            source = json.loads(git(repo, "show", f"{takeover_ledger}:ledger.json"))
            assert source["phase"] == "carry-running" and source["grant"] is None
            previous_receipts = source["receipts"]
            previous_run = previous_receipts[-1]["run"]
            run_id = previous_run + 1
            git(remote, "update-ref", SCHEDULER_CARRY_LEDGER_REF, takeover_ledger)

            def lookup_run(run):
                assert run == previous_run
                return {"id": run, "status": "completed", "conclusion": "failure"}

        run = root / "run"
        candidate = run / "candidate"
        candidate.mkdir(parents=True)
        cache = run / "attachments.sqlite3"
        with resumed_ledger(runner, previous, run_id, clock=lambda: trial, transport=http,
                            lookup_run=lookup_run) as (daily, state, evidence):
            assert daily.used() == daily.sent == 0
            assert state.receipts[:-1] == previous_receipts
            periodic, received, deferred = collect_current(
                daily, cache, index, catalog, rows, snapshot, snapshot, impact, set())
            refresh(previous, candidate, rows, snapshot, snapshot, impact, None, run, fetch=daily.fetch,
                    periodic=periodic, periodic_bytes=received, periodic_deferred=deferred,
                    prior_index=index, stale=set(), daily=daily)
            budget = daily.report()
            proof = carry_result(daily, state, evidence, candidate)
        assert 0 < len(http.calls) == budget["requests"] <= SLOT_LIMIT
        assert completed.isdisjoint(http.calls)
        assert proof["prior_completed_retained"] == proof["prior_completed_hashes_retained"] == 73
        assert proof["prior_completed_rerequested"] == 0 and proof["carry_inherited"] == 401
        assert proof["requests_by_kst_date"].get(gap.date().isoformat(), 0) == 0

        proof["ledger_commit"] = state.commit
        inherited = json.loads(git(remote, "show", f"{proof['inherited_ledger']}:ledger.json"))["rows"]
        latest = json.loads(git(remote, "show", f"{state.commit}:ledger.json"))
        verify_ledger({"run": run_id, "attachment_carry": proof, "budget": budget}, inherited, latest)

        previous_calls = len(http.calls)
        try:
            with resumed_ledger(runner, previous, run_id + 1, clock=lambda: trial, transport=http):
                raise AssertionError("Duplicate run was admitted")
        except ValueError as error:
            assert "already run" in str(error)
        assert len(http.calls) == previous_calls
        proof.update(before_midnight_blocked=True, gap_day_blocked=True, duplicate_run_blocked=True,
                     ledger_readback_verified=True)
        if takeover_ledger:
            assert latest["receipts"][:-1] == previous_receipts
            assert latest["receipts"][-1]["replaces_failed_run"] == previous_run
            proof.update(takeover_input=takeover_ledger, prior_receipt_retained=True, prior_run=previous_run,
                         simulated_run=run_id, fixture_http_calls=len(http.calls))
        output.write_text(json.dumps(proof, indent=2) + "\n", encoding="utf-8")
        print(json.dumps(proof, sort_keys=True))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--takeover-ledger")
    args = parser.parse_args()
    main(args.repo.resolve(), args.output, args.takeover_ledger)
