#!/usr/bin/env python3
"""Tests for the M3 weekly data factory v2 additions.

Coverage: DefiLlama verification mock parsing (hit/404/error traces),
GitHub verification repo extraction and commit parsing (hit/rate-limit
403/404), end-to-end enrich injection, the HTML preview generator
(count/escaping/no external resources), multi-track splitting, and the
M3 new columns in cleaned output. Everything is mocked; no real network.
"""
import csv
import os
import sys
import unittest
from datetime import datetime, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import clean_leads as cl
import enrich
import preview
import split_tracks

NOW = datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)

PROTOCOL_SKY = {"name": "Sky", "category": "Lending", "symbol": "SKY",
                "chains": ["Ethereum", "Base", "Arbitrum"]}


def make_lead(**kw):
    lead = cl.Lead(row_no=kw.pop("row_no", 1))
    for k, v in kw.items():
        setattr(lead, k, v)
    return lead


class DefiLlamaTest(unittest.TestCase):
    def test_hit_by_name_slug(self):
        seen = []

        def fake_fetch(url):
            seen.append(url)
            return 200, dict(PROTOCOL_SKY), ""

        chk = enrich.DefiLlamaChecker(fetch=fake_fetch)
        status, detail = chk.check(make_lead(name="Sky"))
        self.assertEqual(status, enrich.VERIFIED)
        self.assertIn("Sky", detail)
        self.assertIn("Lending", detail)
        self.assertEqual(seen, ["https://api.llama.fi/protocol/sky"])

    def test_slug_from_defillama_link_preferred(self):
        seen = []

        def fake_fetch(url):
            seen.append(url)
            return 200, dict(PROTOCOL_SKY), ""

        chk = enrich.DefiLlamaChecker(fetch=fake_fetch)
        lead = make_lead(name="Some Project",
                         funding_url="https://defillama.com/raises\N{FULLWIDTH SEMICOLON}https://defillama.com/protocol/sky")
        status, _ = chk.check(lead)
        self.assertEqual(status, enrich.VERIFIED)
        self.assertEqual(seen[0], "https://api.llama.fi/protocol/sky")

    def test_404_unverified_with_trace(self):
        chk = enrich.DefiLlamaChecker(fetch=lambda url: (404, None, "http_404"))
        status, detail = chk.check(make_lead(name="Nope Project"))
        self.assertEqual(status, enrich.UNVERIFIED)
        self.assertIn("404", detail)
        self.assertIn("nope-project", detail)

    def test_fetch_exception_unverified_no_raise(self):
        def boom(url):
            raise TimeoutError("slow")

        chk = enrich.DefiLlamaChecker(fetch=boom)
        status, detail = chk.check(make_lead(name="Sky"))
        self.assertEqual(status, enrich.UNVERIFIED)
        self.assertIn("TimeoutError", detail)

    def test_no_slug_candidate(self):
        chk = enrich.DefiLlamaChecker(fetch=lambda url: (200, {}, ""))
        status, detail = chk.check(make_lead(name="!!!"))
        self.assertEqual(status, enrich.UNVERIFIED)
        self.assertIn("No usable slug", detail)


class GitHubTest(unittest.TestCase):
    def test_extract_repo(self):
        urls = ["https://example.com/", "https://github.com/makerdao/dai",
                "https://github.com/other/repo"]
        self.assertEqual(enrich.extract_github_repo(urls), "makerdao/dai")

    def test_extract_repo_skips_reserved_and_strips_git(self):
        self.assertEqual(enrich.extract_github_repo(
            ["https://github.com/features/actions"]), "")
        self.assertEqual(enrich.extract_github_repo(
            ["https://github.com/foo/bar.git"]), "foo/bar")
        self.assertEqual(enrich.extract_github_repo([]), "")

    def test_commits_count_and_since_window(self):
        seen = []

        def fake_fetch(url):
            seen.append(url)
            return 200, [{"sha": "a"}, {"sha": "b"}, {"sha": "c"}], ""

        chk = enrich.GitHubChecker(fetch=fake_fetch)
        status, commits, trace = chk.check("makerdao/dai", NOW)
        self.assertEqual(status, enrich.VERIFIED)
        self.assertEqual(commits, "3")
        self.assertIn("since=2026-12-19", seen[0])  # 7 days before NOW

    def test_rate_limit_403_unverified(self):
        def fake_fetch(url):
            return 403, {"message": "API rate limit exceeded for 1.2.3.4."}, "http_403"

        chk = enrich.GitHubChecker(fetch=fake_fetch)
        status, commits, trace = chk.check("makerdao/dai", NOW)
        self.assertEqual(status, enrich.UNVERIFIED)
        self.assertEqual(commits, "")
        self.assertIn("rate limit", trace)

    def test_404_unverified(self):
        chk = enrich.GitHubChecker(fetch=lambda url: (404, None, "http_404"))
        status, commits, trace = chk.check("ghost/none", NOW)
        self.assertEqual(status, enrich.UNVERIFIED)
        self.assertEqual(commits, "")
        self.assertIn("404", trace)

    def test_no_repo_unverified(self):
        chk = enrich.GitHubChecker(fetch=lambda url: (200, [], ""))
        status, commits, trace = chk.check("", NOW)
        self.assertEqual(status, enrich.UNVERIFIED)
        self.assertIn("yielded a GitHub repository link", trace)


class EnrichEndToEndTest(unittest.TestCase):
    def test_enrich_fills_new_fields(self):
        def fake_fetch(url):
            if "api.llama.fi" in url:
                return 200, dict(PROTOCOL_SKY), ""
            if "api.github.com" in url:
                return 200, [{"sha": "x"}] * 5, ""
            raise AssertionError(url)

        enricher = enrich.make_enricher(
            enrich.DefiLlamaChecker(fetch=fake_fetch),
            enrich.GitHubChecker(fetch=fake_fetch))
        lead = make_lead(name="Sky", website="https://sky.example/")
        checked = cl.CheckedLead(lead=lead)
        checked.page_links = ["https://github.com/makerdao/dai"]
        enricher(checked, NOW)
        self.assertEqual(checked.defillama_status, enrich.VERIFIED)
        self.assertEqual(checked.github_repo, "makerdao/dai")
        self.assertEqual(checked.github_commits_7d, "5")
        self.assertEqual(checked.github_status, enrich.VERIFIED)
        row = cl.row_of(checked)
        self.assertEqual(row["defillama_status"], enrich.VERIFIED)
        self.assertEqual(row["github_commits_7d"], "5")

    def test_cleaned_csv_has_m3_columns_default_unverified(self):
        class FakeFetcher:
            def fetch(self, url):
                if url.endswith("/ok"):
                    return cl.FetchResult(url=url, ok=True, status=200,
                                          final_url=url,
                                          body="<html><body>hi</body></html>")
                return cl.FetchResult(url=url, ok=False, status=404,
                                      error="http_404")

        tmp = os.path.join(os.path.dirname(__file__), "_tmp_m3")
        os.makedirs(tmp, exist_ok=True)
        src = os.path.join(tmp, "in.csv")
        with open(src, "w", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            w.writerow(["Project Name", "Track", "Round", "Website"])
            w.writerow(["Plain", "Infra", "Seed", "http://x.example/ok"])
        out_dir = os.path.join(tmp, "out")
        cl.run(src, out_dir, FakeFetcher(), NOW)  # Without an enricher: the new columns must exist and be unverified
        with open(os.path.join(out_dir, "cleaned.csv"), encoding="utf-8-sig") as f:
            rows = list(csv.DictReader(f))
        self.assertEqual(len(rows), 1)
        for col in ("defillama_status", "defillama_detail", "github_repo",
                    "github_commits_7d", "github_status"):
            self.assertIn(col, rows[0])
        self.assertEqual(rows[0]["defillama_status"], cl.UNVERIFIED)
        self.assertEqual(rows[0]["github_status"], cl.UNVERIFIED)


class PreviewTest(unittest.TestCase):
    ROWS = [
        {"name": "Alpha", "track": "Infra", "round": "Seed", "grade": "A",
         "website": "https://alpha.example", "contacts": "email:a@alpha.example"},
        {"name": "<script>alert(1)</script>", "track": "RWA", "round": "",
         "grade": "B", "website": "", "contacts": ""},
        {"name": "Gamma", "track": "AI", "round": "Pre-seed", "grade": "C",
         "website": "gamma.example", "contacts": "x:https://x.com/gamma"},
    ]

    def test_limit_and_content(self):
        page = preview.render_preview(self.ROWS, "Sample Title", limit=2)
        self.assertIn("Sample Title", page)
        self.assertIn("Alpha", page)
        self.assertNotIn("Gamma", page)  # limit=2 takes only the first 2 rows
        self.assertIn("2  sample rows (source data: 3 rows)", page)

    def test_escaping_and_no_external_resources(self):
        page = preview.render_preview(self.ROWS, "T", limit=0)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", page)
        self.assertNotIn("<script", page)
        self.assertNotIn("<link", page)
        self.assertNotIn("src=", page)
        self.assertIn("contact point TBD - placeholder", page)  # Missing contacts show a placeholder
        self.assertIn("<style>", page)         # Inline CSS


class SplitTracksTest(unittest.TestCase):
    def _write_cleaned(self, path, rows):
        full = []
        for r in rows:
            d = {k: "" for k in cl.CSV_FIELDS}
            d.update(r)
            full.append(d)
        cl.write_csv(path, full)

    def test_split_by_track_and_packs(self):
        tmp = os.path.join(os.path.dirname(__file__), "_tmp_split")
        os.makedirs(tmp, exist_ok=True)
        src = os.path.join(tmp, "cleaned.csv")
        rows = [{"name": f"AI{i}", "track": "AI Agent", "grade": "B",
                 "website": f"https://ai{i}.example"} for i in range(12)]
        rows += [{"name": "RWA0", "track": "RWA and PayFi", "grade": "C",
                  "website": "https://rwa.example"},
                 {"name": "Dead0", "track": "RWA and PayFi", "grade": "D",
                  "website": "https://dead.example"},
                 {"name": "NoTrack", "track": "", "grade": "C",
                  "website": "https://nt.example"}]
        self._write_cleaned(src, rows)
        out_dir = os.path.join(tmp, "tracks")
        summary = split_tracks.split_tracks(src, out_dir,
                                            generated_at="2026-12-26T00:00:00Z")
        self.assertEqual(summary["total"], 15)
        # Whitespace-normalization rule: group names are the whitespace-stripped string ("AI Agent" -> "AIAgent")
        self.assertEqual(summary["tracks"]["AIAgent"]["total"], 12)
        self.assertEqual(summary["tracks"]["AIAgent"]["free_pack"], 10)
        self.assertEqual(summary["tracks"]["AIAgent"]["paid_pack"], 2)
        ai_dir = os.path.join(out_dir, "AIAgent")
        for fn in ("cleaned.csv", "free_sample_10.csv", "paid_pack_40.csv",
                   "report.md"):
            self.assertTrue(os.path.exists(os.path.join(ai_dir, fn)), fn)
        rwa_dir = os.path.join(out_dir, "RWAandPayFi")
        with open(os.path.join(rwa_dir, "free_sample_10.csv"),
                  encoding="utf-8-sig") as f:
            free = list(csv.DictReader(f))
        self.assertEqual([r["name"] for r in free], ["RWA0"])  # Grade D never enters a pack
        self.assertTrue(os.path.isdir(os.path.join(out_dir, "Unclassified")))

    def test_split_track_name_whitespace_normalized(self):
        # Track names written with and without spaces must land in the same group;
        # the group name is the whitespace-stripped string.
        tmp = os.path.join(os.path.dirname(__file__), "_tmp_split")
        os.makedirs(tmp, exist_ok=True)
        src = os.path.join(tmp, "cleaned_ws.csv")
        rows = [{"name": "InfraA", "track": "L1/L2/ZK andQuantum-Resistant Infra",
                 "grade": "B", "website": "https://a.example"},
                {"name": "InfraB", "track": "L1/L2/ZKandQuantum-ResistantInfra",
                 "grade": "C", "website": "https://b.example"}]
        self._write_cleaned(src, rows)
        out_dir = os.path.join(tmp, "tracks_ws")
        summary = split_tracks.split_tracks(src, out_dir,
                                            generated_at="2026-12-27T00:00:00Z")
        self.assertEqual(list(summary["tracks"].keys()),
                         ["L1/L2/ZKandQuantum-ResistantInfra"])
        grp = summary["tracks"]["L1/L2/ZKandQuantum-ResistantInfra"]
        self.assertEqual(grp["total"], 2)
        with open(os.path.join(out_dir, grp["dir"], "cleaned.csv"),
                  encoding="utf-8-sig") as f:
            names = [r["name"] for r in csv.DictReader(f)]
        self.assertEqual(names, ["InfraA", "InfraB"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
