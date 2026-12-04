"""Monthly pipeline: stages 2 to 5 in one command. Stage 1 (portal sync) runs first, through portal_read.md.

Usage:
  python run_monthly.py --state-dir <member state dir> --month 2026-11 \
      [--portal-input portal-analysis.md] [--portal-status signed_in|signed_out] \
      [--github-input f.json | --skip-github] [--x-input f --x-mode browser|api|csv|paste] [--x-thread-links f] [--resolve-short-links]

Writes runs/YYYY-MM-DD/ (scan outputs, candidates, lint, summary), drafts/YYYY-MM.md, drafts/YYYY-MM.json,
and the review cockpit drafts/YYYY-MM-review.html. Serve the cockpit with review_server.py (stage 6).
Prints a compact JSON summary. Exit codes: 0 ok, 2 bad input, 3 stopped (portal signed out).
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path

import classify_and_dedupe
import draft_batch
import render_review_html
import scan_github
import scan_x
import seed_ledger
from common import (
    ConfigError,
    load_json,
    load_profile,
    month_window,
    read_jsonl,
    state_denylist,
    write_json,
    write_text_atomic,
)
from scan_github import GhClient, GhError

PORTAL_STATUSES = ("signed_in", "signed_out", "unknown")


def run_pipeline(state_dir, *, month=None, start=None, end=None, github_input=None, skip_github=False,
                 x_input=None, x_mode="browser", portal_input=None, portal_status="unknown",
                 gh_client=None, run_date=None, resolve_short_links=False, portal_x_texts=None,
                 x_thread_links=None) -> dict:
    state = Path(state_dir)
    if start is None or end is None:
        if not month:
            raise ConfigError("give --month YYYY-MM or both --start and --end")
        start, end = month_window(month)
    month = start.strftime("%Y-%m")
    run_date = run_date or date.today()
    run_dir = state / "runs" / run_date.isoformat()
    summary: dict = {
        "month": month,
        "window": {"start": start.isoformat(), "end": end.isoformat()},
        "status": "ok",
        "portal_status": portal_status,
        "run_dir": str(run_dir),
        "notes": [],
    }
    if portal_status == "signed_out":
        summary["status"] = "stopped"
        summary["reason"] = "portal_signed_out"
        summary["notes"].append("Portal session is signed out. Nothing was scanned. Notify the member to sign in, then rerun.")
        return summary

    profile = load_profile(state)
    denylist = state_denylist(state)

    if portal_input:
        expand = seed_ledger.cached_short_link_resolver() if resolve_short_links else None
        x_texts = seed_ledger.load_x_texts(Path(portal_x_texts)) if portal_x_texts else None
        report = seed_ledger.seed(portal_input, state / "ledger.jsonl", profile["url_aliases"], expand,
                                  x_texts=x_texts, denylist=denylist)
        write_json(state / "seed-report.json", report)
        summary["ledger_seed"] = {k: report[k] for k in (
            "records_in", "seeded", "rejected", "ledger_rows", "added", "updated",
            "missing_from_export", "duplicate_rows", "portal_x_posts", "portal_x_posts_denylisted",
            "rows_with_x_text", "portal_text_repo_keys")}

    if github_input:
        github = load_json(github_input)
    elif skip_github:
        github = {"repos": [], "excluded": {}, "denylist_matched": {}, "skipped": True}
        summary["notes"].append("GitHub scan skipped (--skip-github).")
    else:
        github = scan_github.scan(gh_client or GhClient(), profile, denylist, start, end)
    write_json(run_dir / f"{month}-github_scan.json", github)

    xscan = None
    if x_input:
        thread = None
        if x_thread_links:
            if x_mode != "csv":
                raise ConfigError("--x-thread-links only applies to --x-mode csv")
            resolver = seed_ledger.cached_short_link_resolver() if resolve_short_links else None
            thread = scan_x.load_thread_links(Path(x_thread_links), resolver)
            summary["notes"].append(f"X thread links read for {len(thread)} posts from the browse thread check.")
        raw_posts, warnings, invalid = scan_x.load_input(x_mode, Path(x_input), thread)
        xscan = scan_x.normalize(x_mode, raw_posts, profile, denylist, start, end, warnings, invalid)
        write_json(run_dir / f"{month}-x_scan.json", xscan)
        summary["notes"].extend(xscan["warnings"])
    else:
        summary["notes"].append("X not scanned: no X input was given. Run scripts/scan_x_browser.md or pass --x-input.")

    ledger = read_jsonl(state / "ledger.jsonl")
    candidates = classify_and_dedupe.classify(github, xscan, profile, ledger, start, end)
    write_json(run_dir / f"{month}-candidates.json", candidates)

    drafts = draft_batch.build_drafts(candidates, profile, denylist)
    drafts_path = state / "drafts" / f"{month}.md"
    write_text_atomic(drafts_path, drafts["markdown"])
    write_json(state / "drafts" / f"{month}.json", drafts["review"])
    review_html = render_review_html.render(drafts["review"], state / "drafts" / f"{month}-review.html", state_dir=state)
    write_json(run_dir / f"{month}-lint.json", {"summary": drafts["summary"], "lint": drafts["lint"]})

    members = candidates["counts"]["members"]
    summary.update({
        "draft_path": str(drafts_path),
        "review_html": str(review_html),
        "drafts": drafts["summary"]["drafts"],
        "new": members["new"],
        "update": members["update"],
        "new_kind": members["new_kind"],
        "skipped": members["skip"],
        "tier2": drafts["summary"]["tier2"],
        "held": drafts["summary"]["held"],
        "lint_errors": drafts["summary"]["lint_errors"],
        "lint_warnings": drafts["summary"]["lint_warnings"],
        "repos_with_signal": len(github.get("repos", [])),
        "denylist_matched": {
            "github": github.get("denylist_matched", {}),
            "x": (xscan or {}).get("excluded", {}).get("denylist", 0),
            "lint": drafts["denylist_counts"],
        },
        "excluded": {
            "github": github.get("excluded", {}),
            "x": (xscan or {}).get("excluded", {}),
            "classify": candidates["excluded"],
        },
    })
    write_json(run_dir / f"{month}-summary.json", summary)
    return summary


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Run stages 2 to 5 for one month.")
    parser.add_argument("--state-dir", required=True)
    parser.add_argument("--month", help="YYYY-MM")
    parser.add_argument("--start", help="YYYY-MM-DD (use with --end)")
    parser.add_argument("--end", help="YYYY-MM-DD (use with --start)")
    parser.add_argument("--portal-input", help="portal-analysis.md or a portal JSON export to seed the ledger")
    parser.add_argument("--portal-status", choices=PORTAL_STATUSES, default="unknown")
    parser.add_argument("--portal-x-texts", help="portal-x-texts.json from browse_x_export.py (repo links and names in portal posts)")
    parser.add_argument("--github-input", help="existing github_scan.json instead of a live scan")
    parser.add_argument("--skip-github", action="store_true")
    parser.add_argument("--x-input", help="X input file for the chosen mode")
    parser.add_argument("--x-mode", choices=scan_x.MODES, default="browser")
    parser.add_argument("--x-thread-links", help="x-thread-links.json from the browse thread check (use with --x-mode csv)")
    parser.add_argument("--resolve-short-links", action="store_true",
                        help="expand t.co links over the network before seeding (keeps resolved keys)")
    parser.add_argument("--gh", default="gh", help="path to the gh CLI")
    args = parser.parse_args(argv)
    try:
        start = date.fromisoformat(args.start) if args.start else None
        end = date.fromisoformat(args.end) if args.end else None
        if (start is None) != (end is None):
            raise ConfigError("--start and --end must be used together")
        summary = run_pipeline(
            args.state_dir,
            month=args.month,
            start=start,
            end=end,
            github_input=args.github_input,
            skip_github=args.skip_github,
            x_input=args.x_input,
            x_mode=args.x_mode,
            x_thread_links=args.x_thread_links,
            portal_input=args.portal_input,
            portal_x_texts=args.portal_x_texts,
            portal_status=args.portal_status,
            gh_client=GhClient(args.gh),
            resolve_short_links=args.resolve_short_links,
        )
    except (ConfigError, GhError, ValueError, OSError) as exc:
        print(f"run_monthly: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 3 if summary["status"] == "stopped" else 0


if __name__ == "__main__":
    sys.exit(main())
