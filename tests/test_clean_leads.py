#!/usr/bin/env python3
"""clean_leads tests: everything runs against local HTTP fixtures, never the real network.

Coverage: 200/404/redirect/timeout/malformed URL/duplicate rows/missing
fields/JSON input, asserting the real contents of the exported files
(cleaned.csv, report.md and the two split packs) by reading them back.
Regression cases for the three revisions: multi-URL split liveness checks,
strict X domain validation (the Seturion illusion), and dead-link tiering
(403/transport errors are not D; 404/410/DNS are D).
Regression cases for the funding-column revision: primary/supplementary
funding column header aliases and union liveness checks.
Note: the Slow (timeout) expectations in test_dead_slow_bad_are_grade_d and
test_split_packs_exclude_dead were updated to the new tiering rules; all
other original assertions are unchanged.
"""
import csv
import http.client
import json
import os
import socket
import sys
import threading
import unittest
import urllib.error
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import clean_leads as cl

NOW = datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)
RECENT = "2026-12-24T10:00:00Z"   # 2 days before NOW -> L2 pass
OLD = "2026-11-01T10:00:00Z"      # 55 days before NOW -> L2 fail

PAGES = {
    "/alpha": (200, f"""<html><head><title>Alpha</title></head><body>
        <time datetime="{RECENT}">recent</time>
        <a href="mailto:hello@alpha.example">mail</a>
        <a href="https://x.com/alphaproject">X</a>
        <a href="https://t.me/alphaproject">TG</a>
        <a href="/contact-alpha">Contact</a>
        <p>Token contract address 0x1234567890abcdef1234567890abcdef12345678</p>
        </body></html>"""),
    "/contact-alpha": (200, """<html><body>
        <a href="mailto:bd@alpha.example">BD</a></body></html>"""),
    "/funding-alpha": (200, "<html><body>raises</body></html>"),
    "/funding-beta": (200, "<html><body>raises beta</body></html>"),
    "/blocked": (403, "<html><body>forbidden</body></html>"),
    "/gone": (410, "<html><body>gone</body></html>"),
    "/xalpha": (200, "<html><body>x profile</body></html>"),
    "/tgalpha": (200, f"""<html><body>
        <time datetime="{RECENT}">msg</time></body></html>"""),
    "/beta": (200, "<html><body>Beta, nothing else.</body></html>"),
    "/gamma": ("REDIRECT", "/gamma-home"),
    "/gamma-home": (200, f"""<html><head>
        <meta property="article:published_time" content="{OLD}"></head><body>
        <a href="https://x.com/gammaproject">X</a></body></html>"""),
    "/dead": (404, "<html><body>gone</body></html>"),
}


class Handler(BaseHTTPRequestHandler):
    daemon_threads = True

    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path == "/slow":
            import time as _t
            _t.sleep(3)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"slow")
            return
        entry = PAGES.get(self.path)
        if entry is None:
            self.send_response(404)
            self.end_headers()
            self.wfile.write(b"not found")
            return
        if entry[0] == "REDIRECT":
            self.send_response(302)
            self.send_header("Location", entry[1])
            self.end_headers()
            return
        code, body = entry
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(body.encode("utf-8"))


class CleanLeadsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def setUp(self):
        self.tmp = os.path.join(os.path.dirname(__file__), "_tmp_out")
        os.makedirs(self.tmp, exist_ok=True)
        self.input_csv = os.path.join(self.tmp, "input.csv")
        b = self.base
        rows = [
            # name,track,round,website,public X,public TG,funding source URL
            ["Alpha", "Infra", "Seed", f"{b}/alpha", f"{b}/xalpha", f"{b}/tgalpha", f"{b}/funding-alpha"],
            ["ALPHA", "Infra", "", f"{b}/alpha", "", "", ""],                    # Duplicate row (same domain + normalized name)
            ["Beta", "RWA", "Pre-seed", f"{b}/beta", "", "", ""],                # No funding / no contact point
            ["Gamma", "Perp DEX", "Seed", f"{b}/gamma", "", "", f"{b}/funding-alpha"],  # Redirect + old date
            ["Dead", "AI Agent", "Seed", f"{b}/dead", "", "", f"{b}/funding-alpha"],    # 404 dead link
            ["Slow", "Infra", "Seed", f"{b}/slow", "", "", ""],                  # Timeout
            ["Bad", "Infra", "Seed", "ht!tp://%%%", "", "", ""],                 # Malformed URL
            ["NoSite", "Infra", "Seed", "", "", "", ""],                         # Missing fields
        ]
        with open(self.input_csv, "w", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            w.writerow(["Project Name", "Track", "Round", "Website", "Public X", "Public TG", "Funding Source Link"])
            w.writerows(rows)
        fetcher = cl.Fetcher(delay=0, timeout=0.6, retries=1)
        self.summary = cl.run(self.input_csv, self.tmp, fetcher, NOW)
        with open(os.path.join(self.tmp, "cleaned.csv"), encoding="utf-8-sig") as f:
            self.cleaned = {r["name"]: r for r in csv.DictReader(f)}
        with open(os.path.join(self.tmp, "report.md"), encoding="utf-8") as f:
            self.report = f.read()

    def test_dedupe_merges_duplicate(self):
        self.assertIn("Alpha", self.cleaned)
        self.assertNotIn("ALPHA", self.cleaned)
        self.assertEqual(self.cleaned["Alpha"]["merged_rows"], "2")
        self.assertEqual(self.summary["total"], 7)  # 8 rows de-duplicate to 7

    def test_alpha_grade_a(self):
        r = self.cleaned["Alpha"]
        self.assertEqual(r["grade"], "A")
        self.assertEqual(r["l1"], cl.PASS)
        self.assertEqual(r["l2"], cl.PASS)
        self.assertEqual(r["l3"], cl.PASS)
        self.assertEqual(r["site_status"], "200")
        self.assertEqual(r["token_status"], "Token issued")
        self.assertIn("hello@alpha.example", r["contacts"])
        self.assertIn("bd@alpha.example", r["contacts"])  # Contact-page follow-up extraction

    def test_beta_unverified_funding_no_contact(self):
        r = self.cleaned["Beta"]
        self.assertEqual(r["l1"], cl.UNVERIFIED)   # Funding link missing
        self.assertEqual(r["l3"], cl.FAIL)
        self.assertEqual(r["grade"], "C")

    def test_gamma_redirect_and_old_date(self):
        r = self.cleaned["Gamma"]
        self.assertEqual(r["site_status"], "200")  # Follow the redirect
        self.assertTrue(r["site_final_url"].endswith("/gamma-home"))
        self.assertEqual(r["l1"], cl.PASS)
        self.assertEqual(r["l2"], cl.FAIL)         # Latest verifiable date is over 7 days old
        self.assertEqual(r["grade"], "B")

    def test_dead_slow_bad_are_grade_d(self):
        # Tiering rules: 404 (Dead) and syntactically invalid addresses (Bad) are certain death -> D;
        # a timeout (Slow) is a transport error -> blocked/unverified, not D (Slow assertions updated to the new rules)
        for name in ("Dead", "Bad"):
            self.assertEqual(self.cleaned[name]["grade"], "D", name)
            self.assertEqual(self.cleaned[name]["l1"], cl.FAIL, name)
            self.assertEqual(self.cleaned[name]["site_class"], "dead", name)
        slow = self.cleaned["Slow"]
        self.assertEqual(slow["grade"], "C")
        self.assertEqual(slow["l1"], cl.UNVERIFIED)
        self.assertEqual(slow["site_class"], "blocked")

    def test_missing_fields_no_crash(self):
        r = self.cleaned["NoSite"]
        self.assertEqual(r["l1"], cl.UNVERIFIED)
        self.assertEqual(r["grade"], "C")

    def test_l2_unverified_label(self):
        self.assertEqual(self.cleaned["Beta"]["l2"], cl.L2_UNVERIFIED_LABEL)

    def test_split_packs_exclude_dead(self):
        with open(os.path.join(self.tmp, "free_sample_10.csv"), encoding="utf-8-sig") as f:
            free = list(csv.DictReader(f))
        with open(os.path.join(self.tmp, "paid_pack_40.csv"), encoding="utf-8-sig") as f:
            paid = list(csv.DictReader(f))
        alive_names = [r["name"] for r in free] + [r["name"] for r in paid]
        self.assertEqual(free[0]["name"], "Alpha")  # Grade-priority ordering
        for dead in ("Dead", "Bad"):
            self.assertNotIn(dead, alive_names)
        self.assertIn("Slow", alive_names)  # A timeout is blocked/unverified but still a surviving row
        self.assertEqual(len(free) + len(paid), 5)  # All 5 surviving rows enter the packs

    def test_report_marks_dead(self):
        self.assertIn("[dead link]", self.report)
        self.assertIn("Alpha", self.report)

    def test_json_input(self):
        path = os.path.join(self.tmp, "input.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump([{"name": "JsonProj", "website": f"{self.base}/beta",
                        "track": "Infra", "round": "Seed"}], f)
        leads = cl.load_leads(path)
        self.assertEqual(len(leads), 1)
        self.assertEqual(leads[0].name, "JsonProj")
        self.assertEqual(leads[0].website, f"{self.base}/beta")

    def test_malformed_url_fetch_no_crash(self):
        r = cl.Fetcher(delay=0, timeout=0.5, retries=0).fetch("ht!tp://%%%")
        self.assertFalse(r.ok)
        self.assertEqual(r.error, "invalid_url")

    # ---------- Revision regressions (end-to-end, local fixtures) ----------

    def run_custom(self, rows, sub):
        out_dir = os.path.join(self.tmp, sub)
        os.makedirs(out_dir, exist_ok=True)
        path = os.path.join(out_dir, "input.csv")
        with open(path, "w", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            w.writerow(["Project Name", "Track", "Round", "Website", "Public X", "Public TG", "Funding Source Link"])
            w.writerows(rows)
        fetcher = cl.Fetcher(delay=0, timeout=0.6, retries=1)
        cl.run(path, out_dir, fetcher, NOW)
        with open(os.path.join(out_dir, "cleaned.csv"), encoding="utf-8-sig") as f:
            return {r["name"]: r for r in csv.DictReader(f)}

    def test_multi_url_funding_any_reachable(self):
        b = self.base
        cleaned = self.run_custom([
            ["MultiFund", "Infra", "Seed", f"{b}/beta", "", "",
             f"{b}/no-such-funding\N{FULLWIDTH SEMICOLON}{b}/funding-alpha {b}/funding-beta;{b}/no-such-funding"],
        ], "multi1")
        r = cleaned["MultiFund"]
        self.assertEqual(r["l1"], cl.PASS)  # Any reachable source counts as reachable
        self.assertIn("no-such-funding -> 404", r["funding_status"])  # Trace each one
        self.assertIn("funding-alpha -> 200", r["funding_status"])
        self.assertIn("funding-beta -> 200", r["funding_status"])
        self.assertIn("checked one by one", r["l1_note"])

    def test_multi_url_funding_all_dead_unverified(self):
        b = self.base
        cleaned = self.run_custom([
            ["DeadFund", "Infra", "Seed", f"{b}/beta", "", "",
             f"{b}/no-such-funding\N{FULLWIDTH SEMICOLON}{b}/also-missing"],
        ], "multi2")
        r = cleaned["DeadFund"]
        self.assertEqual(r["l1"], cl.UNVERIFIED)
        self.assertIn("also-missing -> 404", r["funding_status"])

    # ---------- Funding primary/supplementary two-column aliases + union regression ----------

    def run_custom_headers(self, header, rows, sub):
        out_dir = os.path.join(self.tmp, sub)
        os.makedirs(out_dir, exist_ok=True)
        path = os.path.join(out_dir, "input.csv")
        with open(path, "w", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            w.writerow(header)
            w.writerows(rows)
        fetcher = cl.Fetcher(delay=0, timeout=0.6, retries=1)
        cl.run(path, out_dir, fetcher, NOW)
        with open(os.path.join(out_dir, "cleaned.csv"), encoding="utf-8-sig") as f:
            return {r["name"]: r for r in csv.DictReader(f)}

    def test_funding_main_link_header_only(self):
        # (a) Only the primary funding column header: the funding URL must be read in and checked
        b = self.base
        cleaned = self.run_custom_headers(
            ["Project Name", "Track", "Round", "Website", "Public X", "Public TG", "Funding Source Primary Link"],
            [["MainOnly", "Infra", "Seed", f"{b}/beta", "", "",
              f"{b}/funding-alpha"]],
            "alias836a")
        r = cleaned["MainOnly"]
        self.assertEqual(r["funding_url"], f"{b}/funding-alpha")
        self.assertIn("funding-alpha -> 200", r["funding_status"])
        self.assertEqual(r["l1"], cl.PASS)

    def test_funding_main_supp_union_any_reachable(self):
        # (b) Primary + supplementary union: each column gives a different URL; any reachable counts, each traced
        b = self.base
        cleaned = self.run_custom_headers(
            ["Project Name", "Track", "Round", "Website", "Public X", "Public TG",
             "Funding Source Primary Link", "Funding Source Supplementary Link"],
            [["UnionA", "Infra", "Seed", f"{b}/beta", "", "",
              f"{b}/no-such-funding", f"{b}/funding-beta"],
             ["UnionB", "Infra", "Seed", f"{b}/beta", "", "",
              f"{b}/funding-alpha", f"{b}/also-missing"]],
            "alias836b")
        ra = cleaned["UnionA"]   # Primary 404, supplementary 200
        self.assertEqual(ra["l1"], cl.PASS)
        self.assertIn("no-such-funding -> 404", ra["funding_status"])
        self.assertIn("funding-beta -> 200", ra["funding_status"])
        rb = cleaned["UnionB"]   # Primary 200, supplementary 404
        self.assertEqual(rb["l1"], cl.PASS)
        self.assertIn("funding-alpha -> 200", rb["funding_status"])
        self.assertIn("also-missing -> 404", rb["funding_status"])

    def test_track_main_category_header_only(self):
        # (Header-alias patch) Only the main-category track header: the output track column must carry the track name correctly
        b = self.base
        cleaned = self.run_custom_headers(
            ["Project Name", "Track Primary Category", "Round", "Website", "Public X", "Public TG", "Funding Source Link"],
            [["TrackOnly", "L1/L2/ZK andQuantum-Resistant Infra", "Seed", f"{b}/beta", "", "",
              f"{b}/funding-alpha"]],
            "alias927track")
        r = cleaned["TrackOnly"]
        self.assertEqual(r["track"], "L1/L2/ZK andQuantum-Resistant Infra")

    def test_blocked_403_and_gone_410_tiering(self):
        b = self.base
        cleaned = self.run_custom([
            ["Blocked403", "Infra", "Seed", f"{b}/blocked", "", "", ""],
            ["Gone410", "Infra", "Seed", f"{b}/gone", "", "", ""],
        ], "tier1")
        r403 = cleaned["Blocked403"]
        self.assertEqual(r403["site_status"], "403")
        self.assertEqual(r403["site_class"], "blocked")
        self.assertEqual(r403["l1"], cl.UNVERIFIED)   # 403 is not judged a dead link
        self.assertEqual(r403["grade"], "C")
        r410 = cleaned["Gone410"]
        self.assertEqual(r410["site_class"], "dead")
        self.assertEqual(r410["l1"], cl.FAIL)          # 410 is certain death
        self.assertEqual(r410["grade"], "D")

    def test_extract_contacts_seturion_no_false_x(self):
        # Seturion illusion regression: when the website domain contains the substring "x.com", in-site links must not be mislabeled as X
        parser = cl.PageParser()
        parser.feed("""
            <a href="https://seturionx.com/en/about">About</a>
            <a href="https://seturionx.com/en/x-com-guide">Guide</a>
            <a href="https://x.com/Seturion">X</a>
            <a href="https://mobile.twitter.com/Seturion">TW</a>
            <a href="mailto:bd@seturionx.com">mail</a>""")
        contacts, _ = cl.extract_contacts(parser, "https://seturionx.com/")
        x_values = sorted(c["value"] for c in contacts if c["type"] == "x")
        self.assertEqual(x_values, ["https://mobile.twitter.com/Seturion",
                                    "https://x.com/Seturion"])
        self.assertFalse(any("seturionx.com" in c["value"]
                             for c in contacts if c["type"] == "x"))


class Unit823Test(unittest.TestCase):
    """Pure unit regressions for the revisions (no HTTP fixture needed)."""

    def test_split_urls_unit(self):
        self.assertEqual(cl.split_urls("https://a.example\N{FULLWIDTH SEMICOLON}https://b.example"),
                         ["https://a.example", "https://b.example"])
        self.assertEqual(cl.split_urls("https://a.example; https://b.example\thttps://c.example"),
                         ["https://a.example", "https://b.example", "https://c.example"])
        self.assertEqual(cl.split_urls("https://a.example\N{FULLWIDTH SEMICOLON}https://a.example"),
                         ["https://a.example"])  # De-duplicate preserving order
        self.assertEqual(cl.split_urls(""), [])
        self.assertEqual(cl.split_urls("  \N{FULLWIDTH SEMICOLON} "), [])

    def test_x_link_strict_domain_unit(self):
        self.assertTrue(cl.is_x_link("https://x.com/foo"))
        self.assertTrue(cl.is_x_link("https://mobile.twitter.com/foo"))
        self.assertTrue(cl.is_x_link("https://www.x.com/foo"))
        self.assertFalse(cl.is_x_link("https://seturionx.com/en/about"))
        self.assertFalse(cl.is_x_link("https://notx.com/"))
        self.assertFalse(cl.is_x_link("https://x.com.evil.example/phish"))
        self.assertFalse(cl.is_x_link("https://example.com/x.com/path"))

    def test_classify_fetch_unit(self):
        F = cl.FetchResult
        self.assertEqual(cl.classify_fetch(F(url="u", ok=True, status=200)), "ok")
        self.assertEqual(cl.classify_fetch(F(url="u", status=404)), "dead")
        self.assertEqual(cl.classify_fetch(F(url="u", status=410)), "dead")
        self.assertEqual(cl.classify_fetch(F(url="u", error="dns_failure")), "dead")
        self.assertEqual(cl.classify_fetch(F(url="u", error="invalid_url")), "dead")
        self.assertEqual(cl.classify_fetch(F(url="u", status=403, error="http_403")), "blocked")
        self.assertEqual(cl.classify_fetch(F(url="u", error="timeout")), "blocked")
        self.assertEqual(cl.classify_fetch(F(url="u", error="incomplete_read")), "blocked")
        self.assertEqual(cl.classify_fetch(F(url="u", error="urlerror:Tunnel connection failed: 403")), "blocked")
        self.assertEqual(cl.classify_fetch(F(url="u", status=500, error="http_500")), "blocked")
        self.assertEqual(cl.classify_fetch(None), "blocked")

    def test_fetcher_error_classification(self):
        fetcher = cl.Fetcher(delay=0, timeout=0.5, retries=1)
        dns_err = urllib.error.URLError(socket.gaierror(-2, "Name or service not known"))
        with mock.patch("urllib.request.urlopen", side_effect=dns_err):
            r = fetcher.fetch("http://nonexistent.example/")
        self.assertEqual(r.error, "dns_failure")
        self.assertEqual(cl.classify_fetch(r), "dead")
        with mock.patch("urllib.request.urlopen",
                        side_effect=http.client.IncompleteRead(b"partial")):
            r2 = fetcher.fetch("http://127.0.0.1/truncated")
        self.assertEqual(r2.error, "incomplete_read")
        self.assertEqual(cl.classify_fetch(r2), "blocked")

    def test_contacts_column_dedupes_preserving_order(self):
        """Regression: the contacts column emits a URL repeated 3 times only once, preserving order."""
        lead = cl.Lead(row_no=1, name="Dup", website="https://dup.example")
        checked = cl.CheckedLead(lead=lead)
        dup = {"type": "x", "value": "https://x.com/dup",
               "source_url": "https://dup.example/"}
        checked.contacts = [dict(dup), dict(dup), dict(dup),
                            {"type": "email", "value": "bd@dup.example",
                             "source_url": "https://dup.example/"}]
        col = cl.row_of(checked)["contacts"]
        self.assertEqual(col.count("https://x.com/dup"), 1)
        self.assertEqual(
            col, "x:https://x.com/dup; email:bd@dup.example")


if __name__ == "__main__":
    unittest.main(verbosity=2)
