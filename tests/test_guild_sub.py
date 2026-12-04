"""Tests for guild-sub. Run from the skill folder with:

  python -m unittest discover -s tests -v

Fixtures use placeholder names only. Member values live in the member's state folder and
are never written into this file. The shareability test checks the whole skill folder for
generic private strings and, when a member state folder exists, for that member's terms.
"""

from __future__ import annotations

import contextlib
import csv
import http.client
import io
import json
import os
import re
import sys
import tempfile
import threading
import unittest
from datetime import date, datetime, timezone
from pathlib import Path

SKILL = Path(__file__).resolve().parent.parent
SCRIPTS = SKILL / "scripts"
sys.path.insert(0, str(SCRIPTS))

import browse_x_export  # noqa: E402
import classify_and_dedupe as cls  # noqa: E402
import common  # noqa: E402
import draft_batch  # noqa: E402
import merge_portal_chunks  # noqa: E402
import render_review_html  # noqa: E402
import review_server  # noqa: E402
import run_monthly  # noqa: E402
import scan_github  # noqa: E402
import scan_x  # noqa: E402
import seed_ledger  # noqa: E402
import thread_shortlist  # noqa: E402

START, END = date(2026, 11, 1), date(2026, 11, 30)
OWNER = "Example-Owner"
TRAILER = "Co-authored-by: factory-droid[bot] <138933559+factory-droid[bot]@users.noreply.github.com>"
MISSING = object()


def base_profile() -> dict:
    return {
        "member": "example-member",
        "github": {
            "login": OWNER,
            "author_aliases": ["Example Owner"],
            "exclude_repo_prefixes": ["fixture-"],
            "include_forks": False,
            "max_commits_per_repo": 1200,
        },
        "x": {
            "handle": "example_owner",
            "user_id": "",
            "droid_terms": ["droid", "@factoryai", "@droid", "factory-droid"],
            "weak_terms": ["factory"],
            "sponsored_markers": ["Sponsored by Example Sponsor"],
        },
        "guild_tag": "@FactoryAI",
        "url_aliases": {
            "url:example-owner.github.io/example-tool-site": "gh:example-owner/example-tool",
        },
        "repo_overrides": {
            "gh:example-owner/example-release-only": {"tier": 2, "reason": "release_only"},
            "gh:example-owner/example-hold": {"tier": 2, "reason": "research", "hold": True},
        },
        "credit_overrides": {
            "gh:example-owner/example-tool": {
                "title_phrase": "Droid port of Example Author's tool",
                "sentence": "example-tool is a Droid port of Example Author's tool.",
            }
        },
        "money_rules": [{"keys": ["gh:example-owner/example-payments"], "line": "PayPal sandbox, no real money moves"}],
        "sponsor_rules": [{
            "key_prefixes": ["gh:example-owner/example-sponsor-"],
            "sponsor": "Example Sponsor",
            "disclosure": "Sponsored by Example Sponsor @example_sponsor #ExampleSponsor",
            "ambassador_line": "(I'm an Example Sponsor ambassador)",
        }],
        "voice": {"max_emoji": 0},
    }


def make_state(root, profile=None, denylist="", ledger=None) -> Path:
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    (root / "profile.json").write_text(json.dumps(profile if profile is not None else base_profile()), encoding="utf-8")
    (root / "denylist.txt").write_text(denylist, encoding="utf-8")
    if ledger is not None:
        common.write_jsonl(root / "ledger.jsonl", ledger)
    return root


def status_id_for(day: str, seq: int = 1) -> str:
    """A snowflake-style status ID whose timestamp falls on the given UTC day. Test data only."""
    millis = int(datetime.fromisoformat(f"{day}T12:00:00+00:00").timestamp() * 1000)
    return str(((millis - common.SNOWFLAKE_EPOCH_MS) << 22) + seq)


def repo(name, fork=False, description="", branch="main"):
    return {
        "name": name,
        "nameWithOwner": f"{OWNER}/{name}",
        "isFork": fork,
        "isArchived": False,
        "defaultBranchRef": {"name": branch} if branch else None,
        "pushedAt": "2026-11-20T00:00:00Z",
        "description": description,
        "url": f"https://github.com/{OWNER}/{name}",
    }


def commit(sha, message, login="example-owner", author="Example Owner", day="2026-11-05"):
    return {
        "sha": sha,
        "author": {"login": login},
        "commit": {"message": message, "author": {"name": author, "date": f"{day}T10:00:00Z"}},
    }


class FakeGh:
    """Stands in for GhClient. paths maps a base API path to data, a callable, or nothing (404)."""

    def __init__(self, repos, paths):
        self.repos = repos
        self.paths = paths
        self.calls: list[str] = []

    def list_repos(self, login):
        return self.repos

    def api(self, path, accept=None):
        self.calls.append(path)
        value = self.paths.get(path.split("?")[0], MISSING)
        if callable(value):
            value = value(path)
        if value is MISSING:
            return 404, None
        return 200, value


class CanonicalKeyTests(unittest.TestCase):
    def test_x_status_variants_share_one_key(self):
        self.assertEqual(common.key_for_url("https://x.com/Someone/status/123?s=20"), "x:123")
        self.assertEqual(common.key_for_url("https://twitter.com/i/web/status/456"), "x:456")
        self.assertEqual(common.key_for_url("https://mobile.twitter.com/a/status/789/photo/1"), "x:789")

    def test_github_keys_by_kind(self):
        self.assertEqual(common.key_for_url("https://github.com/Ex/Repo/"), "gh:ex/repo")
        self.assertEqual(common.key_for_url("https://github.com/Ex/Repo/pull/7/files"), "gh-pr:ex/repo#7")
        self.assertEqual(common.key_for_url("https://github.com/Ex/Repo/commit/ABCDEF"), "gh-commit:ex/repo@abcdef")
        self.assertEqual(common.key_for_url("https://github.com/Ex/Repo/releases/tag/v1.2.0"), "gh-release:ex/repo@v1.2.0")

    def test_slack_and_generic_urls(self):
        slack = "https://factory-ai.slack.com/archives/C0C5ZM7GK8D/p1792288428535119?thread_ts=1"
        self.assertEqual(common.key_for_url(slack), "slack:C0C5ZM7GK8D/p1792288428535119")
        self.assertEqual(common.key_for_url("https://WWW.Example.com/Path/?q=1#frag"), "url:example.com/path")

    def test_alias_maps_project_site_to_repo(self):
        aliases = {"url:example-owner.github.io/example-tool-site": "gh:example-owner/example-tool"}
        self.assertEqual(
            common.key_for_url("https://example-owner.github.io/example-tool-site/", aliases),
            "gh:example-owner/example-tool",
        )

    def test_short_links_use_the_expanded_target(self):
        self.assertEqual(common.key_for_url("https://t.co/abc", None, "https://x.com/u/status/55?s=20"), "x:55")
        self.assertEqual(common.key_for_url("https://t.co/ABC"), "url:t.co/abc")

    def test_canonical_url_drops_query_and_fragment(self):
        self.assertEqual(common.canonical_url("HTTPS://X.com/a/status/1/?s=2#x"), "https://x.com/a/status/1")

    def test_snowflake_gives_the_post_day(self):
        self.assertEqual(common.snowflake_time(status_id_for("2026-11-03")).date(), date(2026, 11, 3))

    def test_sha256_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "f.bin"
            path.write_bytes(b"abc")
            self.assertEqual(
                common.sha256_key(path),
                "sha256:ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad",
            )


class DenylistTests(unittest.TestCase):
    def test_comments_inline_comments_and_anchors(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "d.txt"
            path.write_text("# header\n\nsecret-name  # private note\n^prefix-\n", encoding="utf-8")
            dl = common.Denylist.from_files(path)
            self.assertEqual(len(dl), 2)
            self.assertTrue(dl.check("repo", "secret-name"))
            self.assertTrue(dl.check("repo", "prefix-thing"))
            self.assertFalse(dl.check("repo", "public-tool"))
            self.assertEqual(dict(dl.counts), {"repo": 2})

    def test_counts_never_hold_matched_text(self):
        dl = common.Denylist([re.compile("secret-name", re.I)])
        dl.check("commit", "this line mentions secret-name")
        self.assertNotIn("secret-name", json.dumps(dict(dl.counts)))

    def test_bad_pattern_error_names_the_line_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "d.txt"
            path.write_text("fine\n(unclosed-private\n", encoding="utf-8")
            with self.assertRaises(common.DenylistError) as ctx:
                common.load_pattern_file(path)
            self.assertIn(":2:", str(ctx.exception))
            self.assertNotIn("unclosed-private", str(ctx.exception))


class ProfileAndJsonlTests(unittest.TestCase):
    def test_missing_profile_is_a_config_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(common.ConfigError):
                common.load_profile(tmp)

    def test_login_is_required_and_aliases_are_lowercased(self):
        with tempfile.TemporaryDirectory() as tmp:
            make_state(tmp, profile={"github": {"login": "Example-Owner", "author_aliases": ["Example Owner"]}})
            profile = common.load_profile(tmp)
            self.assertIn("example owner", profile["github"]["author_aliases"])
            self.assertIn("example-owner", profile["github"]["author_aliases"])
        with tempfile.TemporaryDirectory() as tmp:
            make_state(tmp, profile={"github": {"login": ""}})
            with self.assertRaises(common.ConfigError):
                common.load_profile(tmp)

    def test_jsonl_round_trip_and_bad_line_reports_line_number(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "rows.jsonl"
            common.write_jsonl(path, [{"a": 1}, {"b": "two"}])
            self.assertEqual(common.read_jsonl(path), [{"a": 1}, {"b": "two"}])
            path.write_text('{"a": 1}\n{broken\n', encoding="utf-8")
            with self.assertRaises(common.ConfigError) as ctx:
                common.read_jsonl(path)
            self.assertIn(":2:", str(ctx.exception))


def portal_rec(rid, activity, link, status="approved", submitted="2026-10-16T08:00:00.000Z"):
    return {
        "id": rid,
        "activity": activity,
        "title": f"Record {rid}",
        "link": link,
        "status": status,
        "points": common.PORTAL_POINTS[activity],
        "submitted_at": submitted,
        "reviewed_at": None,
        "group_id": None,
        "group_index": None,
        "dedupe_keys": [],
    }


class SeedLedgerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = make_state(self.tmp.name)
        self.profile = common.load_profile(self.state)
        self.ledger = self.state / "ledger.jsonl"
        self.records = [
            portal_rec("r1", "project_public", "https://github.com/Example-Owner/example-tool"),
            portal_rec("r2", "text_post", "https://x.com/Example_Owner/status/2001?s=20"),
            portal_rec("r3", "text_post", "https://x.com/Example_Owner/status/2001?s=21"),
            portal_rec("r4", "project_public", "https://example-owner.github.io/example-tool-site/"),
            portal_rec("r5", "project_public", "https://github.com/Example-Owner/example-tool"),
        ]
        self.records += [{"id": "bad1", "activity": "unknown_type", "link": None}, {"activity": "text_post"}]

    def tearDown(self):
        self.tmp.cleanup()

    def write_md(self, records):
        text = ("# Portal\n\nProse.\n\n```json\n{\"not\": \"records\"}\n```\n\n```json\n"
                + json.dumps(records, indent=2) + "\n```\n")
        path = Path(self.tmp.name) / "portal.md"
        path.write_text(text, encoding="utf-8")
        return path

    def test_reads_the_records_fence_and_flags_duplicates_without_crashing(self):
        report = seed_ledger.seed(self.write_md(self.records), self.ledger, self.profile["url_aliases"])
        self.assertEqual(report["source"], "markdown-json-fence")
        self.assertEqual(report["records_in"], 7)
        self.assertEqual(report["rejected"], 2)
        self.assertEqual(report["seeded"], 5)
        self.assertEqual(report["duplicate_rows"], 3)
        self.assertEqual(len(report["duplicate_groups"]), 2)
        self.assertEqual(report["keys_remapped_by_alias"], 1)
        self.assertEqual(report["points_approved"], 17)

    def test_rerun_is_idempotent(self):
        path = self.write_md(self.records)
        seed_ledger.seed(path, self.ledger, self.profile["url_aliases"])
        again = seed_ledger.seed(path, self.ledger, self.profile["url_aliases"])
        self.assertEqual(again["ledger_rows"], 5)
        self.assertEqual(again["added"], 0)

    def test_rows_missing_from_a_newer_export_are_kept_and_flagged(self):
        seed_ledger.seed(self.write_md(self.records), self.ledger, self.profile["url_aliases"])
        report = seed_ledger.seed(self.write_md(self.records[:1]), self.ledger, self.profile["url_aliases"])
        self.assertEqual(report["ledger_rows"], 5)
        self.assertEqual(report["missing_from_export"], 4)
        rows = common.read_jsonl(self.ledger)
        self.assertEqual(sum(1 for r in rows if r["seen_in_last_export"] is False), 4)

    def test_standalone_json_export_and_missing_fence(self):
        export = Path(self.tmp.name) / "export.json"
        export.write_text(json.dumps({"contributions": self.records[:1]}), encoding="utf-8")
        report = seed_ledger.seed(export, self.ledger, self.profile["url_aliases"])
        self.assertEqual(report["source"], "json-export")
        plain = Path(self.tmp.name) / "plain.md"
        plain.write_text("no json here", encoding="utf-8")
        with self.assertRaises(seed_ledger.SeedError):
            seed_ledger.seed(plain, self.ledger, self.profile["url_aliases"])


class ScanGithubTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = make_state(self.tmp.name, denylist="secret\n")
        self.profile = common.load_profile(self.state)

    def tearDown(self):
        self.tmp.cleanup()

    def scan(self, repos, paths):
        fake = FakeGh(repos, paths)
        result = scan_github.scan(fake, self.profile, common.state_denylist(self.state), START, END)
        return result, fake

    def test_denylisted_repo_is_never_inspected(self):
        paths = {f"repos/{OWNER}/example-secret-tool/commits": [commit("a" * 40, "Work" + "\n\n" + TRAILER)]}
        result, fake = self.scan([repo("example-secret-tool")], paths)
        self.assertFalse(any("example-secret-tool" in call for call in fake.calls))
        self.assertEqual(result["excluded"]["denylist_repo"], 1)
        self.assertEqual(result["repos"], [])
        self.assertNotIn("secret", json.dumps(result).lower())

    def test_forks_and_fixture_prefixes_are_excluded_before_inspection(self):
        paths = {f"repos/{OWNER}/example-tool/commits": [commit("b" * 40, "Work\n\n" + TRAILER)]}
        result, fake = self.scan(
            [repo("example-fork", fork=True), repo("fixture-app-1"), repo("example-tool")], paths)
        self.assertEqual(result["excluded"], {"fork": 1, "fixture_prefix": 1})
        self.assertFalse(any("fixture-app-1" in c for c in fake.calls))
        self.assertFalse(any("example-fork" in c and "/commits" not in c for c in fake.calls))
        self.assertEqual([r["name"] for r in result["repos"]], ["example-tool"])

    def test_owner_bot_and_other_trailers_are_counted(self):
        commits = [
            commit("1" * 40, "Add tool\n\n" + TRAILER, login="example-owner"),
            commit("2" * 40, "Bot change", login="factory-droid[bot]", author="factory-droid[bot]"),
            commit("3" * 40, "Upstream fix\n\n" + TRAILER, login="someone-else", author="Someone Else"),
            commit("4" * 40, "Plain commit", login="example-owner"),
        ]
        result, _ = self.scan([repo("example-tool")], {f"repos/{OWNER}/example-tool/commits": commits})
        item = result["repos"][0]
        self.assertEqual(item["key"], "gh:example-owner/example-tool")
        self.assertEqual((item["owner_trailer_commits"], item["bot_commits"], item["other_trailer_commits"]), (1, 1, 1))
        self.assertEqual(item["commits_in_window"], 4)

    def test_denylisted_commit_is_counted_but_its_text_is_withheld(self):
        commits = [
            commit("a" * 40, "Work on secret thing\n\n" + TRAILER, login="example-owner"),
            commit("b" * 40, "Public work\n\n" + TRAILER, login="example-owner"),
        ]
        result, _ = self.scan([repo("example-tool")], {f"repos/{OWNER}/example-tool/commits": commits})
        self.assertEqual(result["denylist_matched"], {"commit": 1})
        item = result["repos"][0]
        self.assertEqual(item["owner_trailer_commits"], 2)
        self.assertEqual(item["commits_in_window"], 2)
        self.assertEqual([c["subject"] for c in item["evidence"]["commits"]], ["Public work"])
        self.assertNotIn("secret", json.dumps(result).lower())

    def test_commit_scan_stops_at_the_cap(self):
        self.profile["github"]["max_commits_per_repo"] = 150
        common.write_json(self.state / "profile.json", {"github": {"login": OWNER, "max_commits_per_repo": 150},
                                                       "x": {}, "url_aliases": {}})
        self.profile = common.load_profile(self.state)

        def pages(path):
            page = int(re.search(r"[?&]page=(\d+)", path).group(1))
            if page > 2:
                return []
            return [commit(f"{page:02d}{i:038d}", "Plain" + (f"\n\n{TRAILER}" if i == 0 and page == 1 else ""))
                    for i in range(100)]

        result, _ = self.scan([repo("example-tool")], {f"repos/{OWNER}/example-tool/commits": pages})
        item = result["repos"][0]
        self.assertTrue(item["commits_truncated"])
        self.assertEqual(item["commits_in_window"], 150)

    def test_repo_without_droid_signal_is_dropped(self):
        paths = {f"repos/{OWNER}/example-plain/commits": [commit("c" * 40, "Plain")]}
        result, _ = self.scan([repo("example-plain")], paths)
        self.assertEqual(result["repos"], [])
        self.assertEqual(result["repos_without_signal"], 1)


class ScanXTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = make_state(self.tmp.name, denylist="secret\n")
        self.profile = common.load_profile(self.state)
        self.denylist = common.state_denylist(self.state)

    def tearDown(self):
        self.tmp.cleanup()

    def normalize(self, mode, raw, warnings=None, invalid=0):
        return scan_x.normalize(mode, raw, self.profile, self.denylist, START, END, warnings, invalid)

    def test_api_mode_filters_noise_window_and_duplicates(self):
        payload = {
            "data": [
                {"id": "1001", "text": "Shipped the tool with Droid", "created_at": "2026-11-03T12:00:00.000Z",
                 "conversation_id": "1001", "author_id": "42",
                 "entities": {"urls": [{"url": "https://t.co/aaa", "expanded_url": "https://github.com/Example-Owner/example-tool"}]}},
                {"id": "1002", "text": "RT @someone: something", "created_at": "2026-11-04T12:00:00.000Z",
                 "conversation_id": "1002", "referenced_tweets": [{"type": "retweeted", "id": "9"}]},
                {"id": "1003", "text": "thanks", "created_at": "2026-11-05T12:00:00.000Z",
                 "conversation_id": "1001", "referenced_tweets": [{"type": "replied_to", "id": "1001"}]},
                {"id": "1004", "text": "Droid tip", "created_at": "2026-10-20T12:00:00.000Z", "conversation_id": "1004"},
                {"id": "1005", "text": "Quoting that with Droid", "created_at": "2026-11-06T12:00:00.000Z",
                 "conversation_id": "1005", "referenced_tweets": [{"type": "quoted", "id": "7"}]},
            ],
            "includes": {"tweets": [{"id": "1001", "text": "dup", "created_at": "2026-11-03T12:00:00.000Z"}]},
        }
        raw, warnings, invalid = scan_x.load_input("api", self._write_json(payload))
        result = self.normalize("api", raw, warnings, invalid)
        kept = {p["status_id"]: p for p in result["posts"]}
        self.assertEqual(kept["1001"]["link_keys"], ["gh:example-owner/example-tool"])
        self.assertFalse(kept["1001"]["noise"])
        self.assertEqual(kept["1003"]["noise_reason"], "reply_without_link")
        self.assertEqual(kept["1005"]["noise_reason"], "quote_without_receipt")
        self.assertEqual(result["excluded"]["retweet"], 1)
        self.assertEqual(result["excluded"]["outside_window"], 1)
        self.assertEqual(result["excluded"]["duplicate"], 1)
        thread = next(t for t in result["threads"] if t["key"] == "x-thread:1001")
        self.assertEqual(thread["link_keys"], ["gh:example-owner/example-tool"])

    def test_browser_mode_reads_expanded_links_and_flags_sponsored(self):
        payload = {"handle": "example_owner", "posts": [
            {"url": f"https://x.com/example_owner/status/{status_id_for('2026-11-10')}", "created_at": "2026-11-10T09:00:00Z",
             "text": "Built a site with Droid. Sponsored by Example Sponsor", "author_handle": "example_owner",
             "expanded_links": ["https://example-owner.github.io/example-tool-site/"]},
            {"url": f"https://x.com/other_person/status/{status_id_for('2026-11-11')}", "created_at": "2026-11-11T09:00:00Z",
             "text": "Not mine", "author_handle": "other_person"},
            {"url": f"https://x.com/example_owner/status/{status_id_for('2026-11-12')}", "created_at": "2026-11-12T09:00:00Z",
             "text": "This has secret in it", "author_handle": "example_owner"},
        ]}
        raw, warnings, invalid = scan_x.load_input("browser", self._write_json(payload))
        result = self.normalize("browser", raw, warnings, invalid)
        self.assertEqual(len(result["posts"]), 1)
        post = result["posts"][0]
        self.assertEqual(post["link_keys"], ["gh:example-owner/example-tool"])
        self.assertTrue(post["sponsored"])
        self.assertEqual(result["excluded"]["not_author"], 1)
        self.assertEqual(result["excluded"]["denylist"], 1)
        self.assertNotIn("secret", json.dumps(result).lower())

    def test_signin_wall_reads_no_posts_and_warns(self):
        raw, warnings, invalid = scan_x.load_input("browser", self._write_json({"status": "signin_required"}))
        result = self.normalize("browser", raw, warnings, invalid)
        self.assertEqual(result["posts"], [])
        self.assertIn("sign-in", result["warnings"][0])

    def test_paste_mode_dates_come_from_the_status_id(self):
        in_window = status_id_for("2026-11-03")
        before = status_id_for("2026-10-20")
        path = Path(self.tmp.name) / "paste.txt"
        path.write_text(
            f"# my posts\nhttps://x.com/example_owner/status/{in_window}\tBuilt the tool with Droid\n"
            f"https://x.com/example_owner/status/{before}\n"
            "not a url\n",
            encoding="utf-8",
        )
        raw, warnings, invalid = scan_x.load_input("paste", path)
        result = self.normalize("paste", raw, warnings, invalid)
        self.assertEqual([p["status_id"] for p in result["posts"]], [in_window])
        self.assertEqual(result["posts"][0]["date_source"], "snowflake")
        self.assertEqual(result["posts"][0]["text"], "Built the tool with Droid")
        self.assertEqual(result["excluded"], {"invalid": 1, "outside_window": 1})

    def _write_json(self, payload) -> Path:
        path = Path(self.tmp.name) / f"input-{id(payload)}.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path


def repo_record(name, owner_trailers=0, bots=0, factory_dir=False, pr_trailer=0, releases=0, readme=False,
                description=""):
    evidence_commits = [
        {"sha": f"{i:040d}", "date": "2026-11-05", "subject": f"Commit {i}", "by": "owner"}
        for i in range(owner_trailers + bots)
    ]
    return {
        "key": f"gh:example-owner/{name}",
        "name": name,
        "url": f"https://github.com/{OWNER}/{name}",
        "default_branch": "main",
        "description": description,
        "pushed_at": "2026-11-20T00:00:00Z",
        "owner_trailer_commits": owner_trailers,
        "bot_commits": bots,
        "other_trailer_commits": 0,
        "factory_dir": factory_dir,
        "pr_trailer": pr_trailer,
        "releases_in_window": releases,
        "readme_mentions_droid": readme,
        "commits_in_window": owner_trailers + bots,
        "commits_truncated": False,
        "last_commit_sha": "f" * 40,
        "evidence": {"commits": evidence_commits, "pull_requests": [], "releases": []},
    }


def x_post(sid, text, links=(), day="2026-11-05", conv=None, reply=False, noise=None, sponsored=False, quote=False):
    canon = [common.canonical_url(u) for u in links]
    conv = conv or sid
    return {
        "key": f"x:{sid}", "status_id": sid, "url": f"https://x.com/example_owner/status/{sid}",
        "created_at": f"{day}T12:00:00Z", "date_source": "api", "conversation_id": conv,
        "thread_key": f"x-thread:{conv}", "is_reply": reply, "has_video": False, "has_media": False,
        "text": text, "links": canon, "link_keys": [common.key_for_url(u) for u in canon],
        "noise": noise is not None, "noise_reason": noise, "sponsored": sponsored,
    }


def x_scan(posts):
    threads: dict[str, dict] = {}
    for post in posts:
        thread = threads.setdefault(post["thread_key"], {
            "key": post["thread_key"], "conversation_id": post["conversation_id"], "root": post["key"],
            "post_keys": [], "link_keys": []})
        thread["post_keys"].append(post["key"])
        if not post["noise"]:
            thread["link_keys"].extend(post["link_keys"])
    return {"schema": scan_x.SCHEMA, "mode": "api", "posts": posts, "threads": list(threads.values()),
            "excluded": {}, "counts": {}, "warnings": []}


def github_fixture():
    return {
        "repos": [
            repo_record("example-tool", owner_trailers=3, description="A small tool for notes"),
            repo_record("example-tool-demo", owner_trailers=1),
            repo_record("example-payments", owner_trailers=2, description="Payment demo"),
            repo_record("example-sponsor-demo", owner_trailers=2, description="Sponsor demo"),
            repo_record("example-release-only", releases=2),
            repo_record("example-readme", readme=True, description="Readme claim"),
            repo_record("example-hold", owner_trailers=1),
            repo_record("example-nothing"),
        ],
        "excluded": {},
    }


def classify_fixture(profile, ledger):
    github = github_fixture()
    github["repos"] = [r for r in github["repos"] if r["name"] != "example-nothing"] + [repo_record("example-nothing")]
    posts = [
        x_post("2001", "Shipped the tool with Droid", links=["https://github.com/Example-Owner/example-tool"]),
        x_post("2002", "Droid notes, no link yet"),
        x_post("2003", "Factory things today"),
        x_post("2004", "Droid again", links=["https://factory-ai.slack.com/archives/C0C5ZM7GK8D/p1792288428535119"]),
        x_post("2005", "thanks", reply=True, noise="reply_without_link"),
        x_post("2006", "Droid payment demo", links=["https://github.com/Example-Owner/example-payments"]),
        x_post("2007", "Droid update for example-tool"),
    ]
    xscan = x_scan(posts)
    return cls.classify(github, xscan, profile, ledger, START, END)


class ClassifyTests(unittest.TestCase):
    def setUp(self):
        self.profile = common.load_profile(make_state(tempfile.mkdtemp(), base_profile()))
        self.ledger = [
            {"portal_id": "p-1", "activity": "project_public", "keys": ["gh:example-owner/example-tool"], "status": "approved"},
            {"portal_id": "p-2", "activity": "text_post", "keys": ["x:2001"], "status": "approved"},
            {"portal_id": "p-3", "activity": "project_public", "keys": ["gh:example-owner/example-sponsor-demo"],
             "status": "approved", "evidence_hash": "old-evidence"},
            {"portal_id": "p-4", "activity": "text_post", "keys": ["gh:example-owner/example-payments"], "status": "approved"},
        ]
        self.result = classify_fixture(self.profile, self.ledger)
        self.stories = {s["id"]: s for s in self.result["stories"]}

    def test_tiers_and_exclusions(self):
        self.assertEqual(self.stories["gh:example-owner/example-tool"]["tier"], 1)
        self.assertIn("payment_repo", self.stories["gh:example-owner/example-payments"]["tier_reasons"])
        self.assertIn("sponsored_work", self.stories["gh:example-owner/example-sponsor-demo"]["tier_reasons"])
        self.assertIn("release_only", self.stories["gh:example-owner/example-release-only"]["tier_reasons"])
        self.assertIn("readme_claim_only", self.stories["gh:example-owner/example-readme"]["tier_reasons"])
        self.assertEqual(self.stories["gh:example-owner/example-hold"]["decision"], "hold")
        self.assertNotIn("gh:example-owner/example-nothing", self.stories)
        self.assertEqual(self.result["excluded"]["no_droid_signal"], 1)
        self.assertEqual(self.result["excluded"]["tracked_from_ext_guild"], 1)
        self.assertEqual(self.result["excluded"]["keyword_only"], 1)
        self.assertEqual(self.result["excluded"]["reply_without_link"], 1)

    def test_dedupe_actions_per_member(self):
        tool = self.stories["gh:example-owner/example-tool"]
        actions = {m["key"]: m["action"] for m in tool["members"]}
        self.assertEqual(actions["gh:example-owner/example-tool"], "skip")
        self.assertEqual(actions["x:2001"], "skip")
        self.assertEqual(actions["gh:example-owner/example-tool-demo"], "new")
        sponsor = self.stories["gh:example-owner/example-sponsor-demo"]
        self.assertEqual(sponsor["members"][0]["action"], "update")
        payments = self.stories["gh:example-owner/example-payments"]
        self.assertEqual(payments["members"][0]["action"], "new_kind")

    def test_family_repo_joins_the_base_story(self):
        tool = self.stories["gh:example-owner/example-tool"]
        joined = [m for m in tool["members"] if m["key"] == "gh:example-owner/example-tool-demo"]
        self.assertEqual(len(joined), 1)
        self.assertIn("FAMILY_CONFIRM", joined[0]["flags"])
        self.assertNotIn("gh:example-owner/example-tool-demo", self.stories)

    def test_r1_links_attach_to_the_repo_story_and_r4_is_only_listed(self):
        tool = self.stories["gh:example-owner/example-tool"]
        self.assertIn("x:2001", [m["key"] for m in tool["members"]])
        self.assertTrue(any(m["key"] == "x:2007" and m["activity"] == "text_post" for m in self.stories["x:2007"]["members"]))
        self.assertIn({"post_story": "x:2007", "repo_story": "gh:example-owner/example-tool", "rule": "R4_soft_text_match"},
                      self.result["soft_matches"])
        self.assertIn("SOFT_MATCH", self.stories["x:2007"]["flags"])

    def test_standalone_post_without_project_link_is_tier_2(self):
        self.assertEqual(self.stories["x:2002"]["tier"], 2)
        self.assertEqual(self.stories["x:2002"]["tier_reasons"], ["post_without_project_link"])

    def test_batch_duplicate_is_skipped_on_second_claim(self):
        ledger = []
        result = classify_fixture(self.profile, ledger)
        counts = result["counts"]["members"]
        self.assertGreater(counts["new"], 0)
        self.assertEqual(counts["skip"], 0)


class DraftAndLintTests(unittest.TestCase):
    def setUp(self):
        self.profile = common.load_profile(make_state(tempfile.mkdtemp(), base_profile()))
        self.denylist = common.Denylist()
        ledger = [
            {"portal_id": "p-3", "activity": "project_public", "keys": ["gh:example-owner/example-sponsor-demo"],
             "status": "approved", "evidence_hash": "old-evidence"},
        ]
        self.candidates = classify_fixture(self.profile, ledger)
        self.result = draft_batch.build_drafts(self.candidates, self.profile, self.denylist)
        self.entries = {e["story_id"]: e for e in self.result["entries"]}

    def test_credit_title_and_description(self):
        entry = self.entries["gh:example-owner/example-tool"]
        self.assertEqual(entry["title"], "example-tool - Droid port of Example Author's tool")
        self.assertIn("example-tool is a Droid port of Example Author's tool.", entry["description"])
        self.assertIn("In November 2026, 3 commits in the repo were made with Droid", entry["description"])
        self.assertEqual(entry["links"][0]["role"], "main")
        # Main repo (5), plus the family repo and the linked X post (1 each as extra links).
        self.assertEqual(entry["points_total"], 5 + 2)
        self.assertFalse([i for i in entry["lint"] if i["severity"] == "error"])

    def test_money_and_sponsor_lines_are_carried(self):
        payments = self.entries["gh:example-owner/example-payments"]
        self.assertIn("PayPal sandbox, no real money moves.", payments["description"])
        sponsor = self.entries["gh:example-owner/example-sponsor-demo"]
        self.assertIn("(I'm an Example Sponsor ambassador)", sponsor["description"])
        self.assertIn("UPDATE", sponsor["flags"])

    def test_hold_and_skipped_stories_are_not_drafted(self):
        self.assertNotIn("gh:example-owner/example-hold", self.entries)
        self.assertEqual(self.result["summary"]["held"], 1)
        self.assertIn("## Held", self.result["markdown"])
        self.assertIn("Decision: [ ] approve", self.result["markdown"])

    def test_no_dashes_or_hype_in_generated_text(self):
        for entry in self.result["entries"]:
            text = f"{entry['title']} {entry['description'] or ''}"
            self.assertNotRegex(text, "[\u2013\u2014]")
            self.assertNotRegex(text.lower(), r"\b(revolutionary|game-changer|unlock|supercharge)\b")

    def test_long_titles_are_cut_and_flagged(self):
        long_repo = repo_record("example-long", owner_trailers=2, description="word " * 60)
        github = {"repos": [long_repo], "excluded": {}}
        candidates = cls.classify(github, None, self.profile, [], START, END)
        result = draft_batch.build_drafts(candidates, self.profile, self.denylist)
        entry = result["entries"][0]
        self.assertLessEqual(len(entry["title"]), 120)
        self.assertIn("TITLE_TRUNCATED", entry["flags"])

    def test_linter_catches_dashes_colons_hype_emoji_and_scrub(self):
        issues: list[dict] = []
        text = "We built it \u2014 and it works. We shipped one thing: the tool is revolutionary \U0001F680"
        draft_batch._lint_text("description", text, True, issues, max_emoji=0)
        rules = {i["rule"] for i in issues}
        self.assertTrue({"dash", "mid_sentence_colon", "hype_word", "emoji"} <= rules)
        scrub_issues: list[dict] = []
        scrubbed = "Saved to " + "C" + ":" + "\\" + "Work" + "\\" + "repo and " + "/" + "home" + "/" + "member" + "/x"
        draft_batch._lint_text("description", scrubbed, True, scrub_issues, max_emoji=0)
        self.assertIn("scrub_local_drive_path", {i["rule"] for i in scrub_issues})
        self.assertIn("scrub_home_directory_path", {i["rule"] for i in scrub_issues})

    def test_colons_in_urls_and_times_are_not_flagged(self):
        issues: list[dict] = []
        draft_batch._lint_text("description", "Proof: https://example.com/x at 10:30 today", True, issues, 0)
        self.assertEqual([i for i in issues if i["rule"] == "mid_sentence_colon"], [])

    def test_title_trim_prefers_a_sentence_break_and_closes_brackets(self):
        self.assertEqual(draft_batch._trim_title("name - First part of the summary. Second part keeps going on and on", 60),
                         "name - First part of the summary")
        self.assertEqual(draft_batch._trim_title("name - Built with a tool (with many extra words after the bracket", 50),
                         "name - Built with a tool")

    def test_repo_summary_has_no_mid_sentence_colon_and_never_repeats_the_name(self):
        story = {"kind": "repo", "name": "example-tool", "credit": None, "status_note": None, "sponsor": None, "money": None,
                 "repo_url": "https://github.com/example-owner/example-tool",
                 "repo_description": "Tip jar: one gift, many friends, no awkward IOUs",
                 "evidence": {"commits": [], "owner_trailer_commits": 0, "bot_commits": 0, "pull_requests": [], "releases": []}}
        title, _ = draft_batch._title(story, [])
        self.assertEqual(title, "example-tool - Tip jar. One gift, many friends, no awkward IOUs")
        description = draft_batch._description(story, [], "November", 2026)
        self.assertTrue(description.startswith("Tip jar. One gift, many friends, no awkward IOUs.\n\nProof:"))
        issues: list[dict] = []
        draft_batch._lint_text("title", title, True, issues, 0)
        draft_batch._lint_text("description", description, True, issues, 0)
        self.assertEqual([i for i in issues if i["rule"] == "mid_sentence_colon"], [])
        story.update(repo_description="example-tool")
        title2, _ = draft_batch._title(story, [])
        self.assertEqual(title2, "example-tool - A project built with Droid")
        self.assertTrue(draft_batch._description(story, [], "November", 2026).startswith("A project built with Droid.\n\nProof:"))

    def test_money_and_sponsor_rules_are_enforced_by_lint(self):
        story = {"kind": "post", "money": {"line": "PayPal sandbox, no real money moves"}, "sponsor": None,
                 "credit": None, "id": "x:1", "tier": 2, "tier_reasons": [], "name": "", "flags": [], "evidence": {}}
        members = [{"text": "Payments are live now", "posts": [{"created_at": "2026-11-05T00:00:00Z", "url": "u", "key": "x:1"}]}]
        entry = {"title": "Payments", "description": "", "links": [{"url": "https://x.com/a/status/1"}], "flags": []}
        issues = draft_batch.lint_entry(entry, story, members, self.profile, self.denylist, set())
        self.assertIn("money_line_missing_on_post", {i["rule"] for i in issues})

        story2 = {"kind": "repo", "money": None, "sponsor": self.profile["sponsor_rules"][0], "credit": None}
        entry2 = {"title": "Repo", "description": "Good text.", "links": [{"url": "https://github.com/a/b"}], "flags": []}
        issues2 = draft_batch.lint_entry(entry2, story2, [], self.profile, self.denylist, set())
        self.assertIn("sponsor_disclosure_missing", {i["rule"] for i in issues2})

    def test_numbers_not_in_evidence_are_warned(self):
        story = {"kind": "repo", "money": None, "sponsor": None, "credit": None}
        entry = {"title": "Repo", "description": "It served 999 requests.", "links": [{"url": "https://github.com/a/b"}], "flags": []}
        issues = draft_batch.lint_entry(entry, story, [], self.profile, self.denylist, {1, 2})
        self.assertIn("number_not_in_evidence", {i["rule"] for i in issues})

    def test_numbers_in_a_members_own_post_are_evidence(self):
        posts = [x_post("3001", "Ran 873 evals with Droid today")]
        candidates = cls.classify({"repos": [], "excluded": {}}, x_scan(posts), self.profile, [], START, END)
        result = draft_batch.build_drafts(candidates, self.profile, self.denylist)
        entry = next(e for e in result["entries"] if e["story_id"] == "x:3001")
        self.assertNotIn("number_not_in_evidence", {i["rule"] for i in entry["lint"]})

    def test_x_only_title_stops_before_a_mid_sentence_colon(self):
        story = {"kind": "post", "id": "x:3", "name": "", "credit": None}
        members = [{"text": "I wrote a practical guide on running loops with Droid from real projects: - picking the right", "posts": []}]
        title, _ = draft_batch._title(story, members)
        self.assertEqual(title, "I wrote a practical guide on running loops with Droid from real projects")

    def test_x_only_title_skips_leading_mentions_and_falls_back_to_the_date(self):
        story = {"kind": "post", "id": "x:6", "name": "", "credit": None}
        title, _ = draft_batch._title(story, [{"text": "@FactoryAI Shipped the build with Droid", "posts": []}])
        self.assertEqual(title, "Shipped the build with Droid")
        title, flags = draft_batch._title(story, [{"text": "@droid \U0001F64C", "posts": [{"created_at": "2026-11-13T12:00:00Z"}]}])
        self.assertEqual((title, flags), ("X post from 2026-11-13", ["NEEDS_TITLE"]))

    def test_x_only_title_drops_emoji_and_member_post_emoji_is_not_a_warning(self):
        story = {"kind": "post", "money": None, "sponsor": None, "credit": None, "id": "x:5", "tier": 2,
                 "tier_reasons": [], "name": "", "flags": [], "evidence": {}}
        members = [{"text": "Shipped the build with Droid \U0001F680 today", "posts": [{"created_at": "2026-11-05T12:00:00Z"}]}]
        title, _ = draft_batch._title(story, members)
        self.assertEqual(title, "Shipped the build with Droid today")
        entry = {"title": title, "description": "", "links": [{"url": "https://x.com/a/status/5"}], "flags": []}
        issues = draft_batch.lint_entry(entry, story, members, self.profile, self.denylist, set())
        self.assertEqual([i for i in issues if i["rule"] == "emoji"], [])

    def test_member_post_text_colons_are_not_checked(self):
        story = {"kind": "post", "money": None, "sponsor": None, "credit": None, "id": "x:4", "tier": 2,
                 "tier_reasons": [], "name": "", "flags": [], "evidence": {}}
        members = [{"text": "Shipped the build with Droid: the notes are below", "posts": []}]
        entry = {"title": "Shipped the build with Droid", "description": "", "links": [{"url": "https://x.com/a/status/1"}], "flags": []}
        issues = draft_batch.lint_entry(entry, story, members, self.profile, self.denylist, set())
        self.assertEqual([i for i in issues if i["rule"] == "mid_sentence_colon"], [])


class RunMonthlyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = make_state(self.tmp.name, denylist="secret\n")

    def tearDown(self):
        self.tmp.cleanup()

    def test_full_pipeline_writes_drafts_and_summary(self):
        paths = {f"repos/{OWNER}/example-tool/commits": [commit("a" * 40, "Add\n\n" + TRAILER)],
                 f"repos/{OWNER}/example-tool/pulls": [], f"repos/{OWNER}/example-tool/releases": []}
        post_path = Path(self.tmp.name) / "paste.txt"
        post_path.write_text(f"https://x.com/example_owner/status/{status_id_for('2026-11-07')}\tDroid thing "
                             "with example-tool\n", encoding="utf-8")
        summary = run_monthly.run_pipeline(
            self.state, month="2026-11", x_input=post_path, x_mode="paste",
            gh_client=FakeGh([repo("example-tool", description="A tool")], paths), run_date=date(2026, 12, 4))
        self.assertEqual(summary["status"], "ok")
        # The repo, and the X post that names it without linking it (a Tier 2 draft).
        self.assertEqual(summary["new"], 2)
        self.assertEqual(summary["tier2"], 2)
        self.assertTrue(Path(summary["draft_path"]).exists())
        self.assertTrue((self.state / "runs" / "2026-12-04" / "2026-11-summary.json").exists())
        self.assertIn("Decision: [ ] approve", Path(summary["draft_path"]).read_text(encoding="utf-8"))
        self.assertTrue(Path(summary["review_html"]).exists())
        self.assertTrue((self.state / "drafts" / "2026-11.json").exists())

    def test_signed_out_portal_stops_without_scanning(self):
        fake = FakeGh([repo("example-tool")], {})
        summary = run_monthly.run_pipeline(self.state, month="2026-11", portal_status="signed_out", gh_client=fake)
        self.assertEqual(summary["status"], "stopped")
        self.assertEqual(summary["reason"], "portal_signed_out")
        self.assertEqual(fake.calls, [])
        self.assertFalse((self.state / "drafts").exists())


def _state_dirs() -> list[Path]:
    override = os.environ.get("GUILD_SUB_STATE_DIR")
    if override:
        return [Path(override)]
    root = Path.home() / ".factory" / "guild-sub-state"
    return [p for p in root.glob("*") if (p / "profile.json").exists()] if root.exists() else []


def _member_terms() -> set[str]:
    terms: set[str] = set()
    for state in _state_dirs():
        profile = json.loads((state / "profile.json").read_text(encoding="utf-8"))
        gh = profile.get("github", {})
        terms.update(filter(None, [gh.get("login"), *gh.get("author_aliases", []), profile.get("member")]))
        terms.update(filter(None, [profile.get("x", {}).get("handle")]))
        for value in [*profile.get("url_aliases", {}).keys(), *profile.get("url_aliases", {}).values(),
                      *profile.get("repo_overrides", {}).keys(), *profile.get("credit_overrides", {}).keys()]:
            terms.add(value.split("/")[-1].split(":")[-1])
        for rule in profile.get("money_rules", []) + profile.get("sponsor_rules", []):
            for key in rule.get("keys", []) + rule.get("key_prefixes", []):
                terms.add(key.split("/")[-1].strip("-"))
        denylist = state / "denylist.txt"
        if denylist.exists():
            for raw in denylist.read_text(encoding="utf-8").splitlines():
                body = re.split(r"\s+#", raw.strip(), maxsplit=1)[0]
                if body and not body.startswith("#") and len(body) >= 5:
                    terms.add(body)
    terms.update(t.strip() for t in os.environ.get("GUILD_SUB_PRIVATE_TERMS", "").split(",") if t.strip())
    return {t for t in terms if len(t) >= 4}


def _capture_record(sid, created_at, handle, text, links=()):
    return {"status_id": sid, "created_at": created_at, "author_handle": handle, "text": text,
            "is_reply": False, "is_quote": False, "is_retweet": False, "has_media": False, "has_video": False,
            "links": [{"href": href, "shown": shown} for href, shown in links]}


class PriorSubmissionTests(unittest.TestCase):
    """A repo already on the portal is held for the member, never drafted as new."""

    def setUp(self):
        self.profile = common.load_profile(make_state(tempfile.mkdtemp(), base_profile()))
        github = {"repos": [repo_record("example-tool", owner_trailers=3),
                            repo_record("example-widget", owner_trailers=2),
                            repo_record("example-clean", owner_trailers=2)], "excluded": {}}
        ledger = [
            {"portal_id": "p-20", "activity": "text_post", "keys": ["x:3001"], "status": "approved",
             "title": "Daily post series", "text_keys": ["gh:example-owner/example-widget"], "x_text": "Droid demo"},
            {"portal_id": "p-21", "activity": "text_post", "keys": ["x:3002"], "status": "approved",
             "title": "Daily post series", "text_keys": [], "x_text": "Example-Tool build log for Droid"},
        ]
        self.result = cls.classify(github, None, self.profile, ledger, START, END)
        self.stories = {s["id"]: s for s in self.result["stories"]}

    def test_repo_linked_from_a_portal_post_is_already_submitted(self):
        story = self.stories["gh:example-owner/example-widget"]
        self.assertEqual(story["decision"], "hold")
        self.assertIn("ALREADY_SUBMITTED", story["flags"])
        self.assertEqual(story["prior_portal_ids"], ["p-20"])

    def test_repo_named_in_a_portal_post_is_a_possible_prior_submission(self):
        story = self.stories["gh:example-owner/example-tool"]
        self.assertEqual(story["decision"], "hold")
        self.assertIn("POSSIBLE_PRIOR_SUBMISSION", story["flags"])
        self.assertEqual(story["prior_portal_ids"], ["p-21"])

    def test_repo_already_on_the_portal_is_not_held_by_a_new_x_post(self):
        profile = common.load_profile(make_state(tempfile.mkdtemp(), base_profile()))
        github = {"repos": [repo_record("example-done", owner_trailers=2)], "excluded": {}}
        ledger = [
            {"portal_id": "p-30", "activity": "project_public", "keys": ["gh:example-owner/example-done"], "status": "approved"},
            {"portal_id": "p-31", "activity": "text_post", "keys": ["x:3003"], "status": "approved",
             "title": "Daily post series", "text_keys": [], "x_text": "example-done is great with Droid"},
        ]
        result = cls.classify(github, None, profile, ledger, START, END)
        story = next(s for s in result["stories"] if s["id"] == "gh:example-owner/example-done")
        self.assertEqual(story["decision"], "skip")
        self.assertNotIn("POSSIBLE_PRIOR_SUBMISSION", story["flags"])

    def test_repo_with_no_portal_match_is_drafted(self):
        self.assertEqual(self.stories["gh:example-owner/example-clean"]["decision"], "draft")
        self.assertEqual(self.result["counts"]["prior_portal_matches"],
                         {"already_submitted": 1, "possible_prior": 1})


class PortalXTextTests(unittest.TestCase):
    def setUp(self):
        self.state = make_state(tempfile.mkdtemp(), denylist="secret\n")
        self.profile = common.load_profile(self.state)
        self.denylist = common.state_denylist(self.state)

    def test_repo_links_and_text_of_portal_posts_are_attached(self):
        rows = [{"portal_id": "p-1", "keys": ["x:2001"]}, {"portal_id": "p-2", "keys": ["x:2002"]}]
        x_texts = {
            "2001": {"text": "Built with Droid", "links": ["https://github.com/Example-Owner/example-tool"]},
            "2002": {"text": "secret note about the tool", "links": ["https://github.com/Example-Owner/example-hidden"]},
        }
        stats = seed_ledger.attach_portal_x_texts(rows, x_texts, self.profile["url_aliases"], self.denylist)
        self.assertEqual(rows[0]["text_keys"], ["gh:example-owner/example-tool"])
        self.assertEqual(rows[0]["x_text"], "Built with Droid")
        self.assertEqual(rows[1]["text_keys"], [])
        self.assertEqual(rows[1]["x_text"], "")
        self.assertEqual(stats["denylisted_posts"], 1)
        self.assertEqual(stats["rows_with_x_text"], 1)
        self.assertNotIn("secret", json.dumps(rows))

    def test_x_texts_file_is_read_as_a_map_and_bad_files_are_errors(self):
        path = self.state / "portal-x-texts.json"
        path.write_text(json.dumps([{"status_id": "2001", "text": "Built", "links": []}]), encoding="utf-8")
        self.assertEqual(seed_ledger.load_x_texts(path)["2001"], {"text": "Built", "links": []})
        path.write_text(json.dumps({"not": "a list"}), encoding="utf-8")
        with self.assertRaises(seed_ledger.SeedError):
            seed_ledger.load_x_texts(path)


class BrowseExportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = make_state(self.tmp.name, denylist="secret\n")
        self.profile = common.load_profile(self.state)
        self.denylist = common.state_denylist(self.state)
        self.nov = status_id_for("2026-11-05")
        self.octo = status_id_for("2026-10-20", seq=2)
        self.hidden = status_id_for("2026-11-06", seq=3)
        self.other = status_id_for("2026-11-06", seq=4)
        self.gone = status_id_for("2026-11-07", seq=5)
        self.portal_rows = [
            {"id": "r1", "activity": "text_post", "link": f"https://x.com/Example_Owner/status/{self.nov}?s=20", "links": []},
            {"id": "r2", "activity": "text_post", "link": f"https://x.com/Example_Owner/status/{self.gone}", "links": []},
        ]
        self.capture = [
            _capture_record(self.nov, "2026-11-05T12:00:00.000Z", "example_owner", "Shipped the tool with Droid",
                            [("https://t.co/abc", "example-tool")]),
            _capture_record(self.octo, "2026-10-20T12:00:00.000Z", "example_owner", "Older Droid post"),
            _capture_record(self.hidden, "2026-11-06T12:00:00.000Z", "example_owner", "secret plan"),
            _capture_record(self.other, "2026-11-06T12:00:00.000Z", "someone_else", "Droid tips"),
        ]

    def tearDown(self):
        self.tmp.cleanup()

    def _build(self, batches, resolver=None):
        resolve = resolver or (lambda url: "https://github.com/Example-Owner/example-tool")
        return browse_x_export.build_outputs(batches, self.profile, self.denylist, "2026-11",
                                             self.portal_rows, resolve)

    def test_month_posts_keep_expanded_links_and_drop_denylisted_and_old_posts(self):
        result = self._build([self.capture, self.capture[:1]])
        posts = result["browser"]["posts"]
        self.assertEqual([p["status_id"] for p in posts], [self.nov])
        self.assertEqual(posts[0]["expanded_links"], ["https://github.com/Example-Owner/example-tool"])
        self.assertNotIn("secret", json.dumps(result))
        stats = result["stats"]
        self.assertEqual(stats["unique_posts"], 4)
        self.assertEqual(stats["author_posts"], 3)
        self.assertEqual(stats["outside_month"], 1)
        self.assertEqual(stats["denylisted_month_posts"], 1)
        self.assertEqual(stats["t_co_resolved"], 1)

    def test_portal_posts_get_their_text_and_missing_ids_are_listed(self):
        result = self._build([self.capture])
        self.assertEqual([p["status_id"] for p in result["portal_texts"]], [self.nov])
        self.assertEqual(result["missing"], [self.gone])

    def test_short_link_stays_short_when_the_resolver_fails(self):
        result = self._build([self.capture], resolver=lambda url: None)
        self.assertEqual(result["browser"]["posts"][0]["expanded_links"], ["https://t.co/abc"])
        self.assertEqual(result["stats"]["t_co_unresolved"], 1)

    def test_cli_writes_three_files_that_scan_x_and_seed_ledger_read(self):
        raw = Path(self.tmp.name) / "capture.json"
        raw.write_text(json.dumps(self.capture), encoding="utf-8")
        portal = Path(self.tmp.name) / "portal.json"
        portal.write_text(json.dumps(self.portal_rows), encoding="utf-8")
        out = Path(self.tmp.name) / "runs"
        code = browse_x_export.main([
            "--state-dir", str(self.state), "--month", "2026-11", "--raw", str(raw),
            "--portal-export", str(portal), "--out-browser", str(out / "x-browser.json"),
            "--out-portal-texts", str(self.state / "portal-x-texts.json"),
            "--out-missing", str(out / "portal-x-missing.json"), "--no-resolve",
        ])
        self.assertEqual(code, 0)
        browser = json.loads((out / "x-browser.json").read_text(encoding="utf-8"))
        self.assertEqual(browser["handle"], "example_owner")
        self.assertEqual(browser["posts"][0]["expanded_links"], ["https://t.co/abc"])
        raw_posts, _, _ = scan_x.load_input("browser", out / "x-browser.json")
        self.assertEqual([p["status_id"] for p in raw_posts], [self.nov])
        self.assertEqual(json.loads((out / "portal-x-missing.json").read_text(encoding="utf-8")), [self.gone])
        self.assertTrue(seed_ledger.load_x_texts(self.state / "portal-x-texts.json"))

class SponsorGapTests(unittest.TestCase):
    def test_sponsored_story_with_a_post_lacking_the_disclosure_is_held_not_linted_as_an_error(self):
        profile = common.load_profile(make_state(tempfile.mkdtemp(), base_profile()))
        github = {"repos": [repo_record("example-sponsor-demo", owner_trailers=2, description="Sponsor demo")], "excluded": {}}
        posts = [x_post("2008", "Droid build for the demo", links=["https://github.com/Example-Owner/example-sponsor-demo"])]
        candidates = cls.classify(github, x_scan(posts), profile, [], START, END)
        drafts = draft_batch.build_drafts(candidates, profile, common.Denylist())
        self.assertEqual(drafts["entries"], [])
        self.assertEqual(drafts["summary"]["held"], 1)
        self.assertNotIn("sponsor_disclosure_missing", {i["rule"] for i in drafts["lint"]})
        self.assertIn("sponsored work", drafts["markdown"])


ANALYTICS_COLUMNS = ["Post id", "Date", "Post text", "Post Link", "Impressions", "Likes", "Engagements",
                     "Bookmarks", "Shares", "New follows", "Replies", "Reposts", "Profile visits", "Detail Expands",
                     "URL Clicks", "Hashtag Clicks", "Permalink Clicks", "Media views", "Video views"]


def analytics_csv(rows) -> str:
    """An X Analytics posts CSV. rows are (status_id, text, media_views, video_views)."""
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=ANALYTICS_COLUMNS, lineterminator="\n")
    writer.writeheader()
    for sid, body, media, video in rows:
        writer.writerow({**{c: "0" for c in ANALYTICS_COLUMNS}, "Post id": sid, "Date": "Mon, Nov 2, 2026",
                         "Post text": body, "Post Link": f"https://x.com/example_owner/status/{sid}",
                         "Media views": media, "Video views": video})
    return buf.getvalue()


class CsvModeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = make_state(self.tmp.name, denylist="secret\n")
        self.profile = common.load_profile(self.state)
        self.denylist = common.state_denylist(self.state)
        self.first = status_id_for("2026-11-05", 1)
        self.second = status_id_for("2026-11-05", 2)
        self.third = status_id_for("2026-11-06", 3)

    def tearDown(self):
        self.tmp.cleanup()

    def normalize(self, rows, thread=None):
        posts = scan_x._csv_posts(analytics_csv(rows), thread or {})
        return scan_x.normalize("csv", posts, self.profile, self.denylist, START, END)

    def test_csv_rows_keep_replies_and_drop_retweets_and_duplicates(self):
        rows = [
            (self.first, "Built the tool with Droid", "0", "0"),
            (self.second, "@friend thanks, Droid helped", "0", "0"),
            (self.third, "RT @someone: something with Droid", "0", "0"),
            (self.first, "Built the tool with Droid again", "0", "0"),
        ]
        result = self.normalize(rows)
        self.assertEqual([p["status_id"] for p in result["posts"]], [self.first, self.second])
        reply = next(p for p in result["posts"] if p["status_id"] == self.second)
        self.assertTrue(reply["is_reply"])
        self.assertEqual(reply["noise_reason"], "reply_without_link")
        self.assertEqual(result["excluded"].get("retweet"), 1)
        self.assertEqual(result["excluded"].get("duplicate"), 1)
        self.assertEqual(result["counts"]["posts_kept"], 2)

    def test_csv_media_and_video_views_set_the_media_flags(self):
        result = self.normalize([(self.first, "Droid demo clip", "12", "3"), (self.second, "Droid notes", "0", "0")])
        by_id = {p["status_id"]: p for p in result["posts"]}
        self.assertTrue(by_id[self.first]["has_video"])
        self.assertTrue(by_id[self.first]["has_media"])
        self.assertFalse(by_id[self.second]["has_video"])
        self.assertFalse(by_id[self.second]["has_media"])

    def test_denylisted_csv_rows_are_dropped_and_counted_without_their_text(self):
        result = self.normalize([(self.first, "Droid notes about the secret plan", "0", "0"), (self.second, "Droid notes", "0", "0")])
        self.assertEqual([p["status_id"] for p in result["posts"]], [self.second])
        self.assertEqual(result["excluded"].get("denylist"), 1)
        self.assertNotIn("secret", json.dumps(result))

    def test_thread_links_attach_to_the_post_that_carries_them(self):
        rows = [(self.first, "Built the tool with Droid", "0", "0"), (self.second, "@me here is the repo", "0", "0")]
        thread = {self.second: {"links": ["https://github.com/Example-Owner/example-tool"],
                                "conversation_id": self.first, "is_reply": True}}
        result = self.normalize(rows, thread)
        reply = next(p for p in result["posts"] if p["status_id"] == self.second)
        root = next(p for p in result["posts"] if p["status_id"] == self.first)
        self.assertFalse(reply["noise"])
        self.assertNotEqual(root["thread_key"], reply["thread_key"])
        reply_entry = next(t for t in result["threads"] if t["key"] == reply["thread_key"])
        root_entry = next(t for t in result["threads"] if t["key"] == root["thread_key"])
        self.assertIn("gh:example-owner/example-tool", reply_entry["link_keys"])
        self.assertNotIn("gh:example-owner/example-tool", root_entry["link_keys"])

    def test_thread_link_file_needs_its_schema_and_expands_short_links(self):
        path = Path(self.tmp.name) / "thread.json"
        path.write_text(json.dumps({"schema": scan_x.THREAD_SCHEMA, "posts": [
            {"status_id": self.second, "conversation_id": self.first, "is_reply": True, "links": ["https://t.co/abc"]},
            {"status_id": self.second, "links": ["https://t.co/def"]}]}), encoding="utf-8")
        loaded = scan_x.load_thread_links(path, lambda url: "https://github.com/Example-Owner/example-tool")
        self.assertEqual(loaded[self.second]["links"], ["https://github.com/Example-Owner/example-tool"] * 2)
        self.assertEqual(loaded[self.second]["conversation_id"], self.first)
        path.write_text(json.dumps({"schema": "other", "posts": []}), encoding="utf-8")
        with self.assertRaises(common.ConfigError):
            scan_x.load_thread_links(path)

    def test_csv_without_the_post_text_column_is_a_config_error(self):
        with self.assertRaises(common.ConfigError):
            scan_x._csv_posts("Post id,Date\n1,2026-11-05\n", {})

    def test_csv_post_that_starts_with_a_mention_is_a_reply_even_when_the_thread_says_otherwise(self):
        result = self.normalize([(self.first, "@droid \U0001F64C", "0", "0")],
                                {self.first: {"links": [], "conversation_id": None, "is_reply": False}})
        post = next(p for p in result["posts"] if p["status_id"] == self.first)
        self.assertEqual(post["noise_reason"], "reply_without_link")

    def test_csv_post_already_on_the_portal_is_skipped(self):
        result = self.normalize([(self.first, "Built the tool with Droid", "0", "0")])
        ledger = [{"portal_id": "p-9", "activity": "text_post", "keys": [f"x:{self.first}"],
                   "status": "approved", "evidence_hash": None}]
        candidates = cls.classify({"repos": [], "excluded": {}}, result, self.profile, ledger, START, END)
        self.assertEqual(candidates["counts"]["members"]["skip"], 1)

    def test_thread_links_need_csv_mode(self):
        path = Path(self.tmp.name) / "thread.json"
        path.write_text(json.dumps({"schema": scan_x.THREAD_SCHEMA, "posts": []}), encoding="utf-8")
        with self.assertRaises(common.ConfigError):
            run_monthly.run_pipeline(self.state, month="2026-11", skip_github=True, x_input=str(path),
                                     x_mode="browser", x_thread_links=str(path), run_date=date(2026, 12, 4))

    def test_csv_is_a_first_class_mode(self):
        self.assertIn("csv", scan_x.MODES)


class ThreadShortlistTests(unittest.TestCase):
    def test_shortlist_adds_clicked_posts_and_posts_naming_a_repo_or_sponsor(self):
        candidates = {"stories": [
            {"kind": "repo", "name": "example-tool", "members": [{"key": "x:1", "action": "new"}]},
            {"kind": "repo", "name": "tiny", "members": []},
            {"kind": "post", "members": [{"key": "x:2", "action": "skip"}]}]}
        profile = {"sponsor_rules": [{"sponsor": "Example Sponsor", "disclosure": "Sponsored by Example Sponsor @example_co #Example"}]}
        x_scan = {"posts": [
            {"status_id": "1", "text": "shipped", "noise_reason": None},
            {"status_id": "3", "text": "@droid thanks", "noise_reason": "reply_without_link"},
            {"status_id": "4", "text": "the example-tool release is out", "noise_reason": None},
            {"status_id": "5", "text": "tiny is nice", "noise_reason": None},
            {"status_id": "6", "text": "with @example_co today", "noise_reason": None},
            {"status_id": "7", "text": "plain", "noise_reason": None}]}
        terms = thread_shortlist.name_terms(candidates, profile)
        self.assertEqual(terms, ["@example_co", "example sponsor", "example-tool"])
        ids, counts = thread_shortlist.shortlist(candidates, x_scan, terms, {"8"})
        self.assertEqual(ids, ["1", "3", "4", "6", "8"])
        self.assertEqual(counts, {"candidates": 1, "droid_reply_posts": 1, "url_click_posts": 1, "name_posts": 2})

    def test_clicked_posts_reads_the_url_clicks_column(self):
        path = Path(tempfile.mkdtemp()) / "posts.csv"
        path.write_text("Post id,URL Clicks\n10,0\n11,3\n12,\n", encoding="utf-8")
        self.assertEqual(thread_shortlist.clicked_posts(str(path)), {"11"})


def _pipeline_review(state: Path, tmp: str) -> tuple[dict, dict]:
    """Run the monthly pipeline on placeholder fixtures. Returns the run summary and the review data."""
    paths = {f"repos/{OWNER}/example-tool/commits": [commit("a" * 40, "Add\n\n" + TRAILER)],
             f"repos/{OWNER}/example-tool/pulls": [], f"repos/{OWNER}/example-tool/releases": []}
    post_path = Path(tmp) / "paste.txt"
    post_path.write_text(f"https://x.com/example_owner/status/{status_id_for('2026-11-07')}\tDroid thing "
                         "with example-tool\n", encoding="utf-8")
    summary = run_monthly.run_pipeline(
        state, month="2026-11", x_input=post_path, x_mode="paste",
        gh_client=FakeGh([repo("example-tool", description="A tool")], paths), run_date=date(2026, 12, 4))
    return summary, common.load_json(state / "drafts" / "2026-11.json")


def _approval(title="Example tool update", submit_mode="dry_run") -> dict:
    return {"schema": "guild-sub.approved.v1", "month": "2026-11", "submit_mode": submit_mode,
            "items": [{"id": "D-01", "title": title, "description": None,
                       "links": [{"url": "https://github.com/example-owner/example-tool", "activity": "project_public",
                                  "role": "main", "points": 5}],
                       "points_total": 5, "bundled_from": []}]}


class ReviewCockpitTests(unittest.TestCase):
    """Stage 6: the cockpit is one self-contained file, safe to embed, with no member values in it."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = make_state(self.tmp.name, denylist="secret\n")
        self.summary, self.review = _pipeline_review(self.state, self.tmp.name)
        self.html = render_review_html.build_html(self.review, "drafts/approved-2026-11.json")

    def tearDown(self):
        self.tmp.cleanup()

    def test_pipeline_writes_review_data_and_cockpit(self):
        self.assertEqual(self.review["schema"], draft_batch.REVIEW_SCHEMA)
        self.assertEqual(len(self.review["entries"]), 2)
        self.assertTrue((self.state / "drafts" / "2026-11.json").exists())
        self.assertEqual(Path(self.summary["review_html"]).name, "2026-11-review.html")
        self.assertTrue(Path(self.summary["review_html"]).exists())

    def test_cockpit_loads_nothing_external(self):
        self.assertIsNone(re.search(r"<script[^>]*\bsrc\s*=", self.html, re.I))
        self.assertIsNone(re.search(r"<link\b", self.html, re.I))
        self.assertIsNone(re.search(r"@import|url\(\s*[\"']?https?:", self.html, re.I))
        self.assertIsNone(re.search(r"\b(?:src|href)\s*=\s*[\"']?https?:", self.html, re.I))
        outside_data = re.sub(r'<script id="guild-data".*?</script>', "", self.html, flags=re.S)
        urls = {u.rstrip(";") for u in re.findall(r"https?://[^\s\"'<>)]+", outside_data)}
        self.assertLessEqual(urls, {"http://www.w3.org/2000/svg", "http://127.0.0.1:*", "http://localhost:*"})

    def test_factory_brand_marks_are_inline(self):
        self.assertIn('viewBox="0 0 1459 218"', self.html)
        for token in ("__LOCKUP_WHITE__", "__LOCKUP_BLACK__", "__MONTH__", "__DATA_JSON__"):
            self.assertNotIn(token, self.html)

    def test_embedded_data_cannot_close_the_script_tag(self):
        review = json.loads(json.dumps(self.review))
        review["entries"][0]["title"] = "</script><script>window.injected = 1</script>"
        html = render_review_html.build_html(review, "drafts/approved-2026-11.json")
        self.assertEqual(html.count("</script>"), self.html.count("</script>"))
        self.assertNotIn("</script><script>window.injected", html)
        self.assertIn("\\u003c/script\\u003e", html)

    def test_cockpit_has_no_member_values(self):
        terms = _member_terms()
        if not terms:
            self.skipTest("no member state folder found; set GUILD_SUB_STATE_DIR to run this check")
        leaks = [t for t in terms if re.search(rf"(?<![A-Za-z0-9]){re.escape(t)}(?![A-Za-z0-9])", self.html, re.I)]
        self.assertEqual(len(leaks), 0, "the cockpit names a member value (terms not shown)")

    def test_cli_renders_from_drafts_json(self):
        out = Path(self.tmp.name) / "cockpit.html"
        with contextlib.redirect_stdout(io.StringIO()) as printed:
            code = render_review_html.main(["--state-dir", str(self.state), "--month", "2026-11", "--out", str(out)])
        self.assertEqual(code, 0)
        self.assertTrue(out.exists())
        self.assertEqual(json.loads(printed.getvalue())["entries"], 2)

    def test_review_data_must_match_schema(self):
        with self.assertRaises(common.ConfigError):
            render_review_html.check_review({"schema": "other"})
        broken = {key: value for key, value in self.review.items() if key != "held"}
        with self.assertRaises(common.ConfigError):
            render_review_html.check_review(broken)
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(render_review_html.main(["--state-dir", str(self.state), "--month", "2025-01"]), 2)


class ReviewServerTests(unittest.TestCase):
    """Stage 6 hand-off: localhost only, token checked, private text refused, one approval, clean stop."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = make_state(self.tmp.name, denylist="secret\n")
        _, self.review = _pipeline_review(self.state, self.tmp.name)
        html = render_review_html.build_html(self.review, "drafts/approved-2026-11.json")
        self.server = review_server.ReviewServer(0, html=html, month="2026-11", state_dir=self.state)
        self.port = self.server.server_address[1]
        self.approved = self.state / "drafts" / "approved-2026-11.json"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(5)
        self.tmp.cleanup()

    def request(self, method, path, payload=None, token=None, host="127.0.0.1"):
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.putrequest(method, path, skip_host=True)
        conn.putheader("Host", host)
        if data is not None:
            conn.putheader("Content-Type", "application/json")
            conn.putheader("Content-Length", str(len(data)))
        if token is not None:
            conn.putheader("X-GuildSub-Token", token)
        conn.endheaders(data)
        response = conn.getresponse()
        body = response.read()
        conn.close()
        return response.status, body

    def page_token(self) -> str:
        status, body = self.request("GET", "/")
        self.assertEqual(status, 200)
        match = re.search(rb'"token": "([0-9a-f]{32})"', body)
        self.assertIsNotNone(match, "the page must carry the per-launch token")
        return match.group(1).decode("ascii")

    def test_binds_to_localhost_and_serves_health(self):
        self.assertEqual(self.server.server_address[0], "127.0.0.1")
        status, body = self.request("GET", "/api/health")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"ok": True, "month": "2026-11"})
        self.assertEqual(self.request("GET", "/", host="evil.example")[0], 403)
        self.assertEqual(self.request("GET", "/nope")[0], 404)

    def test_post_without_the_token_is_forbidden(self):
        self.page_token()
        self.assertEqual(self.request("POST", "/api/approve", _approval())[0], 403)
        self.assertEqual(self.request("POST", "/api/approve", _approval(), token="0" * 32)[0], 403)
        self.assertFalse(self.approved.exists())

    def test_valid_approval_writes_file_and_stops_the_server(self):
        token = self.page_token()
        status, body = self.request("POST", "/api/approve", _approval(submit_mode="submit_now"), token=token)
        self.assertEqual(status, 200)
        result = json.loads(body)
        self.assertEqual((result["ok"], result["count"], result["submit_mode"]), (True, 1, "submit_now"))
        record = common.load_json(self.approved)
        self.assertEqual(record["schema"], review_server.APPROVED_SCHEMA)
        self.assertEqual(record["items"][0]["id"], "D-01")
        self.thread.join(5)
        self.assertFalse(self.thread.is_alive(), "the server must stop after one approval")

    def test_private_text_is_refused_and_the_server_keeps_running(self):
        token = self.page_token()
        status, body = self.request("POST", "/api/approve", _approval(title="Note with a secret detail"), token=token)
        self.assertEqual(status, 422)
        self.assertEqual(json.loads(body)["denylist_hits"], 1)
        self.assertNotIn("secret", body.decode("utf-8"))
        self.assertFalse(self.approved.exists())
        self.assertEqual(self.request("POST", "/api/approve", _approval(), token=token)[0], 200)

    def test_invalid_payload_is_refused(self):
        token = self.page_token()
        bad = _approval(submit_mode="send_now")
        bad["items"] = []
        status, body = self.request("POST", "/api/approve", bad, token=token)
        self.assertEqual(status, 400)
        self.assertTrue(json.loads(body)["errors"])
        self.assertFalse(self.approved.exists())

    def test_check_approved_reports_limits_and_private_labels(self):
        self.assertEqual(review_server.check_approved(_approval(), "2026-11")["errors"], [])
        long_title = _approval(title="x" * (draft_batch.TITLE_LIMIT + 1))
        long_title["items"][0]["links"][0]["activity"] = "event_online"
        self.assertEqual(len(review_server.check_approved(long_title, "2026-11")["errors"]), 2)
        private = _approval(title="Note from " + "C" + ":" + "\\Users\\example\\notes.txt")
        result = review_server.check_approved(private, "2026-11", common.Denylist([re.compile("secret", re.I)]))
        self.assertEqual(result["labels"], ["local_drive_path"])
        self.assertEqual(result["denylist_hits"], 0)



class ShareabilityTests(unittest.TestCase):
    def _skill_texts(self) -> dict[Path, str]:
        out = {}
        for path in SKILL.rglob("*"):
            rel = path.relative_to(SKILL)
            if path.is_file() and "__pycache__" not in rel.parts and ".git" not in rel.parts and path.suffix not in {".pyc", ".zip"}:
                out[path] = path.read_text(encoding="utf-8", errors="replace")
        return out

    def test_generic_private_patterns_absent_from_every_file(self):
        findings = {}
        for path, text in self._skill_texts().items():
            labels = common.scrub_findings(text)
            if labels:
                findings[str(path.relative_to(SKILL))] = labels
        self.assertEqual(findings, {})

    def test_member_terms_absent_from_every_file(self):
        terms = _member_terms()
        if not terms:
            self.skipTest("no member state folder found; set GUILD_SUB_STATE_DIR to run the member-term check")
        leaks = []
        for path, text in self._skill_texts().items():
            for term in terms:
                if re.search(rf"(?<![A-Za-z0-9]){re.escape(term)}(?![A-Za-z0-9])", text, re.I):
                    leaks.append(str(path.relative_to(SKILL)))
                    break
        self.assertEqual(leaks, [], "a file in the skill names a member value (term list not shown)")

    def test_shipped_denylist_has_no_patterns(self):
        lines = (SKILL / "rules" / "denylist.default.txt").read_text(encoding="utf-8").splitlines()
        self.assertEqual([l for l in lines if l.strip() and not l.strip().startswith("#")], [])


if __name__ == "__main__":
    unittest.main()
