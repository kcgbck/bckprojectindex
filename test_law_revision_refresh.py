"""Verify that an official revision replaces only evidence tied to its old version."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from collect_law_attachments import Transfer
from law_revision_refresh import LINK, current_attachments, image_alternatives, receive_changed


class RefreshTests(unittest.TestCase):
    def test_remove_old_owner_and_create_current_official_link(self):
        prior = {"5": {"url": LINK + "5", "kind": "image", "delivery": "APPROVED_RELEASE", "release": {},
                       "owners": [{"source_key": "admrul:1"}, {"source_key": "admrul:2"}]},
                 "6": {"url": LINK + "6", "kind": "image", "delivery": "OFFICIAL_LINK",
                       "owners": [{"source_key": "admrul:1"}]}}
        old = {"a": {"version": {"source_key": "admrul:1", "version": "11"}}}
        fresh = {"a": {"version": {"source_key": "admrul:1", "version": "12"}}}
        raw = {"a": {"raw_data": {"조문내용": '<img id="7">'}}}
        out = current_attachments(prior, raw, {"a"}, old, fresh, {"7"})
        self.assertEqual(set(out), {"5", "7"})
        self.assertEqual(out["5"]["owners"], [{"source_key": "admrul:2"}])
        self.assertEqual(out["7"]["delivery"], "OFFICIAL_LINK")
        self.assertEqual(out["7"]["owners"][0]["source_version"], "12")

    def test_same_appendix_and_version_are_required_for_pdf_redirect(self):
        def row(kind, version, annex):
            return {"kind": kind, "owners": [{"source_key": "law:1", "source_version": version,
                                             "kind": "별표", "annex_key": annex}]}

        index = {"1": row("pdf", "11", "0001"), "2": row("image", "12", "0001"),
                 "3": row("image", "11", "0001"), "4": row("image", "11", "0002")}
        self.assertEqual(image_alternatives(index, {"2", "3", "4"}), {"3": "1"})

    def test_received_html_is_never_collected_as_a_pdf(self):
        def fake(url, budget):
            self.assertEqual(url, LINK + "1")
            self.assertGreater(budget, 0)
            return Transfer("RECEIVED", b"<html>not a PDF</html>", 22, 1, "")

        index = {"1": {"kind": "pdf", "url": LINK + "1"}}
        with TemporaryDirectory() as tmp:
            observed, used = receive_changed(Path(tmp) / "sources.sqlite3", index, {"1"}, fake)
        self.assertEqual(observed, {"1": {"status": "INVALID_FILE"}})
        self.assertEqual(used, 22)


if __name__ == "__main__":
    unittest.main()
