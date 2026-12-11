"""V2.2 regressions at the observation, provenance and event boundaries."""
import ast
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from collect_law_attachments import Transfer
from law_revision_impact import checked_attachments
from law_revision_refresh import LINK, observe_due, previous_checks, receive_changed, revalidation_closure, stale_validator_items, stamp_observation
from law_version_events import integrated_events


def pdf(contents):
    return b"%PDF-1.4\n" + contents + b"\n%%EOF\n"


class ObservationTests(unittest.TestCase):
    def test_same_url_byte_change_is_an_observation_without_source_change(self):
        old = {"status": "COLLECTED", "sha256": sha256(pdf(b"10000")).hexdigest()}
        index = {"1": {"kind": "pdf", "url": LINK + "1", "owners": [], "verification": old},
                 "2": {"kind": "image", "url": LINK + "2", "owners": []}}
        clock = "2026-12-12T23:00:00+09:00"
        body = pdf(b"20000")

        def fetch(url, limit):
            self.assertEqual(url, LINK + "1")
            self.assertGreaterEqual(limit, len(body))
            return Transfer("RECEIVED", body, len(body), 1, "")

        with TemporaryDirectory() as directory:
            seen, received, deferred = observe_due(Path(directory) / "files.sqlite3", index, set(index), set(),
                                                   clock, fetch, limit=1)
        self.assertEqual((received, deferred), (len(body), 1))
        changed, failed, count = checked_attachments({"before": {LINK + "1": old}, "after": {LINK + "1": seen["1"]}})
        self.assertEqual(changed, {"1": {"before": old["sha256"], "after": sha256(body).hexdigest()}})
        self.assertEqual((failed, count), (set(), 1))

    def test_budget_and_explicit_failures_preserve_prior_hash_for_retry(self):
        index = {"1": {"kind": "pdf", "url": LINK + "1", "owners": []}}
        clock = "2026-12-12T23:00:00+09:00"
        old = {"status": "COLLECTED", "sha256": sha256(pdf(b"old")).hexdigest(), "last_verified_at": clock}
        with TemporaryDirectory() as directory:
            cache = Path(directory) / "files.sqlite3"
            seen, received = receive_changed(cache, index, set(index), self.fail, budget=0)
            self.assertEqual((seen, received), ({"1": {"status": "BUDGET_DEFERRED"}}, 0))
            seen, received = receive_changed(cache, index, set(index), self.fail, seconds=0)
            self.assertEqual((seen, received), ({"1": {"status": "BUDGET_DEFERRED"}}, 0))
            for raw in (b'<html>error</html>', b'{"error":"429"}'):
                seen, _ = receive_changed(cache, index, set(index),
                                           lambda *args: Transfer("RECEIVED", raw, len(raw), 1, ""))
                self.assertEqual(seen["1"]["status"], "INVALID_FILE")
            for code in ("403", "429", "timeout"):
                seen, _ = receive_changed(cache, index, set(index),
                                           lambda *args: Transfer("DOWNLOAD_FAILED", None, 0, 1, code))
                self.assertEqual(seen["1"]["status"], "DOWNLOAD_FAILED")
                stamped = stamp_observation(index["1"], seen["1"], "b" * 64, clock, old)
                self.assertEqual(stamped["next_check_at"], "2026-12-13T23:00:00+09:00")
                self.assertEqual(stamped["last_verified_at"], clock)
                index["1"]["verification"] = stamped
                self.assertEqual(previous_checks(index, [])["1"]["sha256"], old["sha256"])

    def test_shared_reference_invalidates_all_owners_and_their_pdf_aliases(self):
        cases = {"a": [("별표", "1")], "b": [("별표", "2")]}
        sources = {key: {"appendices": dict.fromkeys(parts)} for key, parts in cases.items()}
        def row(*owners):
            return {"owners": [{"source_key": key, "kind": kind, "annex_key": annex}
                               for key, (kind, annex) in owners]}
        a, b = ("a", cases["a"][0]), ("b", cases["b"][0])
        graph = {"1": row(a, b), "2": row(a), "3": row(b), "4": row(b)}
        selected, check = {}, {"1"}
        invalid = revalidation_closure(graph, {"a": "a", "b": "b"}, sources, selected, check, {"4": "3"})
        self.assertEqual(selected, {"a": set(cases["a"]), "b": set(cases["b"])})
        self.assertEqual((check, invalid), (set(graph), {"4"}))
        self.assertEqual(revalidation_closure(graph, {"a": "a", "b": "b"}, sources, {}, set(), {"4": "5"}), {"4"})

    def test_an_extractor_upgrade_invalidates_bound_results(self):
        item = {"source_key": "law:001", "source_version": "17", "kind": "별표", "annex_key": "E1",
                "verification_evidence": {"extractor_sha256": "a" * 64, "rules_version": "law-v22.1"}}
        identity = ("law:001", "17", "별표", "E1")
        self.assertEqual(stale_validator_items([item], "b" * 64), {identity})
        self.assertFalse(stale_validator_items([item], "a" * 64))

    def test_event_identity_deduplicates_a_replayed_envelope(self):
        event = {"source_key": "admrul:87086", "change_type": "ATTACHMENT_CHANGED", "location": {"flSeq": "1"}}
        args = ("a" * 40, "b" * 64, "2026-12-12T23:00:00+09:00")
        observed = integrated_events([event, event], *args)
        self.assertEqual(observed, integrated_events([event], *args))
        self.assertEqual(len(observed["events"]), 1)
        self.assertNotEqual(observed, integrated_events([event], "c" * 40, *args[1:]))


class SchedulerTests(unittest.TestCase):
    def test_delayed_primary_and_recovery_use_the_same_kst_day(self):
        candidate = Path(__file__).with_name("verification") / "law-v22-main-update.yml"
        script = candidate.read_text(encoding="utf-8").split("python3 - <<'PYTHON'\n", 1)[1]
        import textwrap
        body = ast.parse(textwrap.dedent(script).removesuffix("PYTHON\n"))
        defs = [node for node in body.body if isinstance(node, ast.FunctionDef) and node.name == "scheduled_day"]
        scope = {"timezone": timezone, "timedelta": timedelta}
        exec(compile(ast.Module(body=defs, type_ignores=[]), str(candidate), "exec"), scope)
        day = scope["scheduled_day"]
        created = datetime.fromisoformat("2026-12-13T07:05:00+00:00")
        self.assertEqual(day(created, "0 14 * * *"), "2026-12-12")
        self.assertEqual(day(created, "35 14 * * *"), "2026-12-12")
        original = datetime.fromisoformat("2026-12-12T14:01:00+00:00")
        self.assertEqual(day(original, "0 14 * * *"), "2026-12-12")
        self.assertEqual(day(original, "35 14 * * *"), "2026-12-11")
        self.assertIn("(60 + 25 + 25) * 60", script)
        self.assertIn("timeout-minutes: 120", candidate.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
