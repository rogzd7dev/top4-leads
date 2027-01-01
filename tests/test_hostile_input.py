#!/usr/bin/env python3
"""Hostile pages and damaged input files. No network access."""
import contextlib
import csv
import io
import json
import os
import socket
import sys
import tempfile
import unittest
import urllib.error
from datetime import datetime, timezone
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import clean_leads as cl
import preview
import split_tracks

NOW = datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc)
SITE = "https://a.example/"


class FakeFetcher:
    def __init__(self, pages):
        self.pages = pages

    def fetch(self, url):
        body = self.pages.get(url)
        if isinstance(body, Exception):
            raise body
        if body is None:
            return cl.FetchResult(url=url, status=404, error="http_404")
        return cl.FetchResult(url=url, ok=True, status=200, final_url=url, body=body)


def check(body):
    lead = cl.Lead(row_no=1, name="A", website=SITE, funding_url="https://f.example/")
    return cl.check_lead(lead, FakeFetcher({SITE: body, "https://f.example/": "x"}), NOW)


class HostilePageTest(unittest.TestCase):
    def test_unusable_markup_and_links_do_not_stop_the_check(self):
        mail = '<a href="mailto:hi@a.example">m</a>'
        for bad in ('<a href="http://[x">a</a>', '<a href="//[::1/contact">a</a>'):
            out = check(bad + mail)
            self.assertEqual([c["value"] for c in out.contacts], ["hi@a.example"])
        out = check(mail + "<![foo bar]]>")
        self.assertEqual(out.l3, cl.PASS)

    def test_share_buttons_and_lookalike_hosts_are_not_contacts(self):
        for link in ("https://x.com/intent/tweet?text=a", "https://twitter.com/share?u=a",
                     "https://x.com/", "https://twitter.com/home?status=a",
                     "https://t.me/share/url?url=a", "https://t.me",
                     "https://telegram.org/", "https://chat.metaverse.example/a",
                     "https://t.me.evil.example/a", "ftp://t.me/a"):
            with self.subTest(link=link):
                out = check(f'<a href="{link}">s</a>')
                self.assertEqual((out.contacts, out.l3, out.grade), ([], cl.FAIL, "C"))
        for link in ("https://x.com/alpha", "https://t.me/alpha", "https://t.me/+AbC",
                     "https://www.telegram.me/alpha"):
            with self.subTest(link=link):
                self.assertEqual(check(f'<a href="{link}">s</a>').grade, "B")

    def test_future_date_does_not_hide_recent_activity(self):
        recent, future = ('<time datetime="%s"></time>' % d for d in ("2026-12-31", "2030-01-01"))
        self.assertEqual(check(recent + future).l2, cl.PASS)
        out = check(future)
        self.assertEqual(out.l2, cl.L2_UNVERIFIED_LABEL)
        self.assertIn("later than", out.l2_note)

    def test_token_evidence_needs_an_address_or_a_real_label(self):
        for body in ("America: a token of thanks", "0x" + "a" * 64):
            self.assertEqual(check(f"<p>{body}</p>").token_status, cl.UNVERIFIED)
        for body in ("token CA: soon", "0x" + "a" * 40 + "."):
            self.assertEqual(check(f"<p>{body}</p>").token_status, "Token issued")

    def test_fetch_classifies_unusable_address_and_resolver_outage(self):
        fetcher = cl.Fetcher(delay=0, retries=0)
        result = fetcher.fetch("http://[::1")
        self.assertEqual((result.error, cl.classify_fetch(result)), ("invalid_url", cl.SITE_DEAD))
        for code, want in ((socket.EAI_AGAIN, cl.SITE_BLOCKED),
                           (socket.EAI_NONAME, cl.SITE_DEAD)):
            error = urllib.error.URLError(socket.gaierror(code, "x"))
            with mock.patch("urllib.request.urlopen", side_effect=error):
                self.assertEqual(cl.classify_fetch(fetcher.fetch(SITE)), want)


class InputFileTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name

    def _write(self, name, data):
        path = os.path.join(self.dir, name)
        with open(path, "wb") as f:
            f.write(data)
        return path

    def _rows(self, *parts):
        with open(os.path.join(self.dir, *parts), encoding="utf-8-sig", newline="") as f:
            return list(csv.DictReader(f))

    def _main(self, module, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = module.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def _split(self, tracks):
        rows = [{**dict.fromkeys(cl.CSV_FIELDS, ""), "track": t, "name": f"n{i}", "grade": "A"}
                for i, t in enumerate(tracks)]
        src = os.path.join(self.dir, "cleaned.csv")
        cl.write_csv(src, rows)
        with open(src, "rb") as f:
            before = f.read()
        summary = split_tracks.split_tracks(src, os.path.join(self.dir, "packs"))
        with open(src, "rb") as f:
            self.assertEqual(f.read(), before, "the input file was overwritten")
        return [t["dir"] for t in summary["tracks"].values()]

    def test_unreadable_input_is_one_error_line(self):
        out_dir = os.path.join(self.dir, "out")
        for name, data in (("a.csv", b"\xc3\xfb\n"), ("a.json", b"{"), ("b.json", b"[1]"),
                           ("c.json", b'{"leads": null}'), ("d.json", b"5"),
                           ("h.csv", b"foo,bar\n1,2\n")):
            with self.subTest(name=name, data=data):
                code, out, err = self._main(cl, self._write(name, data), "--out-dir", out_dir)
                self.assertEqual((code, out, err.count("\n")), (1, "", 1))
                self.assertTrue(err.startswith("error: "))
        for module, argv in ((cl, []), (split_tracks, []), (preview, [])):
            code, _, err = self._main(module, os.path.join(self.dir, "absent"), *argv)
            self.assertEqual((code, err.count("\n")), (1, 1))
        extra = self._write("e.csv", b"name,track,other\na,b,c\n")
        self.assertEqual(self._main(split_tracks, extra, "--out-dir", out_dir)[0], 1)

    def test_one_failing_lead_keeps_the_others(self):
        src = self._write("in.json", json.dumps(
            [{"name": "Bad", "website": "https://bad.example/"},
             {"name": "Good", "website": SITE}]).encode())
        cl.run(src, self.dir, FakeFetcher({"https://bad.example/": RuntimeError("x"),
                                           SITE: "hello"}), NOW)
        rows = {r["name"]: r for r in self._rows("cleaned.csv")}
        self.assertEqual(rows["Good"]["site_status"], "200")
        self.assertEqual(rows["Bad"]["grade"], "C")
        self.assertIn("RuntimeError", rows["Bad"]["l1_note"])

    def test_merge_trace_keeps_every_row_number(self):
        leads = [cl.Lead(row_no=n, name="A", website="a.example") for n in (1, 2, 3)]
        leads[2].track = "Infra"
        merged = cl.dedupe(leads)
        self.assertEqual((merged[0].row_no, sorted(merged[0].merged_rows)), (3, [1, 2]))
        cl.dedupe([cl.Lead(row_no=1, website="http://[x")])

    def test_cells_cannot_run_as_formulas(self):
        path = os.path.join(self.dir, "f.csv")
        names = ['=HYPERLINK("http://e.example","x")', "+1", "-2+3", "@SUM(1)", "-", "a=b"]
        cl.write_csv(path, [{"name": n} for n in names])
        self.assertEqual([r["name"] for r in self._rows("f.csv")],
                         ["'" + n for n in names[:4]] + names[4:])
        cl.write_csv(path, self._rows("f.csv"))
        self.assertEqual(self._rows("f.csv")[0]["name"], "'" + names[0])

    def test_track_folders_stay_inside_and_apart(self):
        self.assertEqual(self._split(["..", "../x", "A/B", "A_B", "DeFi", "Defi", "x" * 300]),
                         ["Unclassified", "x", "A_B", "A_B_2", "DeFi", "Defi_2", "x" * 60])
        self.assertEqual([r["name"] for r in self._rows("packs", "A_B_2", "cleaned.csv")], ["n3"])
        self.assertEqual(sorted(os.listdir(self.dir)), ["cleaned.csv", "packs"])

    def test_preview_links_only_to_web_addresses(self):
        page = preview.render_preview(
            [{"website": "javascript://x%0aalert(1)"}, {"website": "JavaScript://x"},
             {"website": "a.example"}, {"website": "HTTPS://b.example"}], "t")
        self.assertEqual(page.count("<a "), 2)
        self.assertIn('<a href="https://a.example">', page)


if __name__ == "__main__":
    unittest.main(verbosity=2)
