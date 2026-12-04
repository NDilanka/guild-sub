"""Shortlist the X posts that the browse thread check should open (CSV mode).

  python scripts/thread_shortlist.py --candidates <run dir>/YYYY-MM-candidates.json \
      --x-scan <run dir>/YYYY-MM-x_scan.json --state-dir <state> [--x-csv <posts CSV>] \
      --out <run dir>/thread-shortlist.json

The CSV has no link text, so the list is wide enough to catch posts that may carry a link:
- the X post of every candidate member that is not already on the portal;
- reply posts without a link whose text mentions Droid or Factory;
- posts with URL clicks in the X Analytics CSV (a clicked link means the post has one);
- posts whose text names a repo candidate (6+ characters) or a sponsor from the profile.
The command prints counts only.
"""

from __future__ import annotations

import argparse
import csv
import re
import sys

from common import ConfigError, load_json, load_profile, write_json

SCHEMA = "guild-sub.thread-shortlist.v1"
DROID_RE = re.compile(r"droid|factory", re.I)
MIN_REPO_NAME = 6


def clicked_posts(csv_path: str) -> set[str]:
    with open(csv_path, encoding="utf-8-sig", newline="") as handle:
        out = set()
        for row in csv.DictReader(handle):
            try:
                clicks = int(float(row.get("URL Clicks") or 0))
            except ValueError:
                clicks = 0
            if clicks > 0:
                out.add((row.get("Post id") or "").strip())
    return out


def name_terms(candidates: dict, profile: dict) -> list[str]:
    terms = {str(story.get("name") or "").lower() for story in candidates.get("stories", []) if story.get("kind") == "repo"}
    terms = {term for term in terms if len(term) >= MIN_REPO_NAME}
    for rule in profile.get("sponsor_rules") or []:
        terms.add(str(rule.get("sponsor") or "").lower())
        terms.update(handle.lower() for handle in re.findall(r"@\w+", str(rule.get("disclosure") or "")))
    return sorted(term for term in terms if term)


def shortlist(candidates: dict, x_scan: dict, terms: list[str], clicked: set[str]) -> tuple[list[str], dict]:
    from_candidates = {
        str(member["key"])[2:]
        for story in candidates.get("stories", [])
        for member in story.get("members", [])
        if str(member.get("key") or "").startswith("x:") and member.get("action") != "skip"
    }
    from_replies = {
        str(post["status_id"])
        for post in x_scan.get("posts", [])
        if post.get("noise_reason") == "reply_without_link" and DROID_RE.search(post.get("text") or "")
    }
    named = re.compile(r"(?<![A-Za-z0-9])(?:" + "|".join(re.escape(t) for t in terms) + r")(?![A-Za-z0-9])", re.I) if terms else None
    from_names = {
        str(post["status_id"])
        for post in x_scan.get("posts", [])
        if named and named.search(post.get("text") or "")
    }
    ids = from_candidates | from_replies | clicked | from_names
    counts = {
        "candidates": len(from_candidates),
        "droid_reply_posts": len(from_replies - from_candidates),
        "url_click_posts": len(clicked - from_candidates - from_replies),
        "name_posts": len(from_names - from_candidates - from_replies - clicked),
    }
    return sorted(ids), counts


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="List the X posts to check on their post pages.")
    parser.add_argument("--candidates", required=True)
    parser.add_argument("--x-scan", required=True)
    parser.add_argument("--state-dir", required=True, help="member state folder, for the sponsor names in profile.json")
    parser.add_argument("--x-csv", help="X Analytics posts CSV, for the URL Clicks column")
    parser.add_argument("--out", required=True)
    args = parser.parse_args(argv)
    try:
        candidates = load_json(args.candidates)
        profile = load_profile(args.state_dir)
        clicked = clicked_posts(args.x_csv) if args.x_csv else set()
        ids, counts = shortlist(candidates, load_json(args.x_scan), name_terms(candidates, profile), clicked)
    except (ConfigError, ValueError, OSError, csv.Error) as exc:
        print(f"thread_shortlist: {exc}", file=sys.stderr)
        return 2
    write_json(args.out, {"schema": SCHEMA, "ids": ids})
    print(f"thread_shortlist: {len(ids)} posts " + ", ".join(f"{name} {value}" for name, value in counts.items()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
