"""Stages 3 and 4: classify candidates, cluster them into stories, and diff against the ledger.

A story is one portal submission: a title, up to five links, and one type per link. Each
member is one link with its own portal type. Bug reports and product feedback are excluded
because they are tracked from #ext-guild.

Usage:
  python classify_and_dedupe.py --state-dir <member state dir> --github <github_scan.json> \
      [--x <x_scan.json>] --month 2026-11 --out <candidates.json>
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from collections import Counter, defaultdict
from datetime import date
from pathlib import Path

from common import (
    PORTAL_POINTS,
    TRACKED_ELSEWHERE_TYPES,
    ConfigError,
    load_json,
    load_profile,
    month_window,
    read_jsonl,
    term_pattern,
    unique,
    utc_now_iso,
    write_json,
)

SCHEMA = "guild-sub.candidates.v1"
FAMILY_RE = re.compile(r"^(.+)-(demo|research|releases)$")
UPSTREAM_RE = re.compile(r"(?i)\b(?:sync|merge)\s+(?:with\s+)?upstream\b")
FEEDBACK_RE = re.compile(r"#ext-guild|\bbug id\b", re.I)
DECISION_ORDER = {"draft": 0, "hold": 1, "skip": 2}
PRIOR_FLAGS = ("ALREADY_SUBMITTED", "POSSIBLE_PRIOR_SUBMISSION")


def _hash(*parts) -> str:
    return hashlib.sha256(json.dumps(parts, sort_keys=True, default=str).encode("utf-8")).hexdigest()[:16]


def _rule_for(key: str, rules: list[dict], by_prefix: bool = False) -> dict | None:
    for rule in rules:
        if key in [k.lower() for k in rule.get("keys", [])]:
            return rule
        if by_prefix and any(key.startswith(p.lower()) for p in rule.get("key_prefixes", [])):
            return rule
    return None


def _story_for_repo(repo: dict, profile: dict, excluded: Counter) -> dict | None:
    key = repo["key"]
    override = profile["repo_overrides"].get(key, {})
    if override.get("exclude"):
        excluded["profile_exclude"] += 1
        return None
    trailers, bots = repo["owner_trailer_commits"], repo["bot_commits"]
    has_droid_signal = bool(trailers or bots or repo["factory_dir"] or repo["pr_trailer"])
    sponsor = _rule_for(key, profile["sponsor_rules"], by_prefix=True)
    money = _rule_for(key, profile["money_rules"])

    reasons: list[str] = []
    if override.get("tier") == 2:
        reasons.append(override.get("reason") or "profile_override")
    if sponsor:
        reasons.append("sponsored_work")
    if money:
        reasons.append("payment_repo")
    subjects = [c.get("subject", "") for c in repo["evidence"]["commits"]]
    if override.get("upstream_derived") or any(UPSTREAM_RE.search(s) for s in subjects):
        reasons.append("upstream_derived")
    if repo.get("is_fork"):
        reasons.append("fork_with_owner_droid_commits")
    if has_droid_signal and trailers + bots == 1 and not repo["pr_trailer"] and not repo["factory_dir"]:
        reasons.append("single_commit_needs_clip")
    if not has_droid_signal:
        if repo["readme_mentions_droid"]:
            reasons.append("readme_claim_only")
        elif repo["releases_in_window"]:
            reasons.append("release_only")
        else:
            excluded["no_droid_signal"] += 1
            return None

    evidence = {
        "owner_trailer_commits": trailers,
        "bot_commits": bots,
        "commits_in_window": repo["commits_in_window"],
        "commits_truncated": repo["commits_truncated"],
        "last_commit_sha": repo.get("last_commit_sha"),
        "commits": repo["evidence"]["commits"],
        "pull_requests": repo["evidence"]["pull_requests"],
        "releases": repo["evidence"]["releases"],
        "readme_mentions_droid": repo["readme_mentions_droid"],
        "factory_dir": repo["factory_dir"],
        "parent_repo": repo.get("parent_repo"),
    }
    member = {
        "member_id": f"{key}#project",
        "activity": "project_public",
        "key": key,
        "keys": [key],
        "link": repo["url"],
        "title_hint": repo["name"],
        "text": None,
        "points": PORTAL_POINTS["project_public"],
        "evidence_hash": _hash(trailers, bots, repo.get("last_commit_sha"),
                               [p["key"] for p in repo["evidence"]["pull_requests"]],
                               [r["key"] for r in repo["evidence"]["releases"]]),
        "flags": [],
        "action": None,
        "matched_portal_ids": [],
    }
    return {
        "id": key,
        "kind": "repo",
        "name": repo["name"],
        "tier": 2 if reasons else 1,
        "tier_reasons": reasons,
        "hold": bool(override.get("hold")),
        "repo_description": repo.get("description") or "",
        "credit": profile["credit_overrides"].get(key),
        "sponsor": sponsor,
        "money": money,
        "status_note": override.get("status"),
        "members": [member],
        "evidence": evidence,
        "flags": ["UPSTREAM_CREDIT"] if repo.get("is_fork") else [],
        "family_of": None,
    }


def _attach_x(xscan: dict, profile: dict, stories: dict, excluded: Counter) -> list[str]:
    posts = xscan.get("posts", [])
    by_key = {p["key"]: p for p in posts}
    for post in posts:
        if post["noise"]:
            excluded[post["noise_reason"]] += 1
    strong = term_pattern(profile["x"]["droid_terms"])
    weak = term_pattern(profile["x"]["weak_terms"])
    standalone: list[str] = []

    for thread in xscan.get("threads", []):
        live = [by_key[k] for k in thread["post_keys"] if k in by_key and not by_key[k]["noise"]]
        if not live:
            continue
        texts = [p["text"] for p in live if p["text"]]
        if any(k.startswith("slack:") for p in live for k in p["link_keys"]) or any(FEEDBACK_RE.search(t) for t in texts):
            excluded["tracked_from_ext_guild"] += 1
            continue
        joined = " ".join(texts)
        linked = unique(k for p in live for k in p["link_keys"] if k in stories)
        if not (strong and strong.search(joined)) and not linked:
            excluded["keyword_only" if (weak and weak.search(joined)) else "not_droid_related"] += 1
            continue

        root = by_key.get(thread["root"])
        if not root or root["noise"]:
            root = live[0]
        text = next((p["text"] for p in [root, *live] if p["text"]), "")
        flags = []
        if any(p["has_video"] for p in live):
            flags.append("CLIP_REVIEW")
        if any(p["sponsored"] for p in live):
            flags.append("SPONSORED_POST")
        conversation = thread.get("conversation_id") or root["key"].removeprefix("x:")
        member = {
            "member_id": f"{root['key']}#post",
            "activity": "text_post",
            "thread_root": f"x:{conversation}",
            "key": root["key"],
            "keys": unique(p["key"] for p in live),
            "link": root["url"],
            "title_hint": text.splitlines()[0] if text else "",
            "text": text,
            "points": PORTAL_POINTS["text_post"],
            "evidence_hash": None,
            "flags": flags,
            "action": None,
            "matched_portal_ids": [],
            "posts": [{"key": p["key"], "created_at": p["created_at"], "url": p["url"]} for p in live],
        }
        if linked:
            target = stories[linked[0]]
            target["members"].append(member)
            member["attached_to"] = linked[0]
            if len(linked) > 1:
                target["flags"].append("OTHER_PROJECT_LINKED")
        else:
            story_id = root["key"]
            stories[story_id] = {
                "id": story_id,
                "kind": "post",
                "name": "",
                "tier": 2,
                "tier_reasons": ["post_without_project_link"],
                "hold": False,
                "repo_description": "",
                "credit": None,
                "sponsor": None,
                "money": None,
                "status_note": None,
                "members": [member],
                "evidence": {"posts": member["posts"], "thread_key": thread["key"]},
                "flags": [],
                "family_of": None,
            }
            standalone.append(story_id)
    return standalone


def _portal_text_matches(stories: dict, ledger: list[dict]) -> Counter:
    """Find a repo already on the portal through a repo link in a portal X post, or through its name.

    A repo link in a portal post is ALREADY_SUBMITTED. A name match in a portal title or post
    text is POSSIBLE_PRIOR_SUBMISSION. Both hold the story for the member to decide.
    """
    stats: Counter = Counter()
    for story in stories.values():
        own = [m for m in story["members"] if m["key"] == story["id"]]
        if story["kind"] != "repo" or not any(m["action"] in ("new", "new_kind") for m in own):
            continue
        linked = sorted({r["portal_id"] for r in ledger if story["id"] in r.get("text_keys", [])})
        named: list[str] = []
        if len(story["name"]) >= 4:
            pattern = re.compile(rf"(?<![A-Za-z0-9]){re.escape(story['name'])}(?![A-Za-z0-9])", re.I)
            named = sorted({r["portal_id"] for r in ledger
                            if pattern.search(r.get("title") or "") or pattern.search(r.get("x_text") or "")})
        if linked:
            story["flags"].append("ALREADY_SUBMITTED")
            story["prior_portal_ids"] = linked
            stats["already_submitted"] += 1
        elif named:
            story["flags"].append("POSSIBLE_PRIOR_SUBMISSION")
            story["prior_portal_ids"] = named
            stats["possible_prior"] += 1
    return stats


def _join_families(stories: dict) -> list[dict]:
    merged = []
    for key in list(stories):
        story = stories.get(key)
        if not story or story["kind"] != "repo":
            continue
        match = FAMILY_RE.match(story["name"].lower())
        if not match:
            continue
        base_key = f"{key.split('/')[0]}/{match.group(1)}"
        if base_key == key or base_key not in stories:
            continue
        base = stories[base_key]
        for member in story["members"]:
            member["flags"].append("FAMILY_CONFIRM")
        base["members"].extend(story["members"])
        base["flags"].append("FAMILY_JOINED")
        del stories[key]
        merged.append({"base": base_key, "joined": key})
    return merged


def _soft_matches(stories: dict, standalone_ids: list[str]) -> list[dict]:
    out = []
    repos = [s for s in stories.values() if s["kind"] == "repo"]
    for sid in standalone_ids:
        story = stories.get(sid)
        if not story:
            continue
        text = story["members"][0]["text"] or ""
        for repo in repos:
            name = repo["name"]
            if len(name) >= 4 and re.search(rf"(?<![A-Za-z0-9]){re.escape(name)}(?![A-Za-z0-9])", text, re.I):
                out.append({"post_story": sid, "repo_story": repo["id"], "rule": "R4_soft_text_match"})
                story["flags"].append("SOFT_MATCH")
    return out


def _known_thread_roots(ledger: list[dict]) -> set[str]:
    """X thread roots already on the portal: a submitted post's own key, or the thread root stored on its row."""
    roots: set[str] = set()
    for row in ledger:
        roots.update(k for k in row.get("keys", []) if k.startswith("x:"))
        if row.get("thread_root"):
            roots.add(row["thread_root"])
    return roots


def _dedupe(stories: dict, ledger: list[dict]) -> None:
    index: dict[str, dict] = defaultdict(dict)
    for row in ledger:
        for key in row.get("keys", []):
            index[key][row.get("portal_id") or row.get("ledger_id") or id(row)] = row
    known_roots = _known_thread_roots(ledger)
    claimed: set[tuple[str, str]] = set()
    for story in stories.values():
        for member in story["members"]:
            rows = {}
            for key in member["keys"]:
                rows.update(index.get(key, {}))
            rows_list = list(rows.values())
            same = [r for r in rows_list if r.get("activity") == member["activity"]]
            if any((k, member["activity"]) in claimed for k in member["keys"]):
                action = "skip"
                member["flags"].append("BATCH_DUPLICATE")
            elif same:
                changed = any(r.get("evidence_hash") and r["evidence_hash"] != member.get("evidence_hash") for r in same)
                action = "update" if changed else "skip"
            elif rows_list:
                action = "new_kind"
            else:
                action = "new"
            reason = None
            if action in ("new", "new_kind") and member["activity"] == "text_post" and member.get("thread_root") in known_roots:
                action, reason = "skip", "thread_root_already_submitted"
            member["action"] = action
            member["reason"] = reason
            member["matched_portal_ids"] = [r.get("portal_id") for r in rows_list if r.get("portal_id")]
            claimed.update((k, member["activity"]) for k in member["keys"])


def _finalize(stories: dict) -> None:
    for story in stories.values():
        actions = {m["action"] for m in story["members"]}
        if story["hold"] or any(flag in story["flags"] for flag in PRIOR_FLAGS):
            story["decision"] = "hold"
        elif actions <= {"skip"}:
            story["decision"] = "skip"
        else:
            story["decision"] = "draft"
        flags = list(story["flags"])
        if story["tier"] == 2:
            flags.append("TIER_2")
        if story["sponsor"]:
            flags.append("DISCLOSURE")
        if story["money"]:
            flags.append("SANDBOX_LINE")
        if story["credit"]:
            flags.append("CREDIT")
        for member in story["members"]:
            flags.extend(member["flags"])
            if member["action"] == "update":
                flags.append("UPDATE")
            if member["action"] == "new_kind":
                flags.append("NEW_KIND")
        story["flags"] = unique(flags)


def classify(github: dict, xscan: dict | None, profile: dict, ledger: list[dict], start: date, end: date) -> dict:
    excluded: Counter = Counter()
    stories: dict[str, dict] = {}
    for repo in github.get("repos", []):
        story = _story_for_repo(repo, profile, excluded)
        if story:
            stories[story["id"]] = story

    standalone: list[str] = []
    if xscan:
        standalone = _attach_x(xscan, profile, stories, excluded)
    families = _join_families(stories)
    soft = _soft_matches(stories, standalone)
    _dedupe(stories, ledger)
    prior = _portal_text_matches(stories, ledger)
    _finalize(stories)

    for story in stories.values():
        members = [m for m in story["members"] if m["activity"] in TRACKED_ELSEWHERE_TYPES]
        if members:
            excluded["tracked_elsewhere_type"] += len(members)
            story["members"] = [m for m in story["members"] if m not in members]

    ordered = sorted(stories.values(), key=lambda s: (DECISION_ORDER[s["decision"]], s["tier"], s["id"]))
    member_actions = Counter(m["action"] for s in ordered for m in s["members"])
    counts = {
        "stories": len(ordered),
        "decisions": dict(Counter(s["decision"] for s in ordered)),
        "tier1": sum(1 for s in ordered if s["tier"] == 1),
        "tier2": sum(1 for s in ordered if s["tier"] == 2),
        "members": {k: member_actions.get(k, 0) for k in ("new", "update", "new_kind", "skip")},
        "families_joined": len(families),
        "soft_matches": len(soft),
        "thread_root_skipped": sum(1 for s in ordered for m in s["members"] if m.get("reason") == "thread_root_already_submitted"),
        "prior_portal_matches": dict(prior),
    }
    return {
        "schema": SCHEMA,
        "generated_at": utc_now_iso(),
        "window": {"start": start.isoformat(), "end": end.isoformat()},
        "x_mode": (xscan or {}).get("mode"),
        "stories": ordered,
        "families": families,
        "soft_matches": soft,
        "excluded": dict(excluded),
        "counts": counts,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Classify candidates and diff them against the ledger.")
    parser.add_argument("--state-dir", required=True)
    parser.add_argument("--github", required=True, help="github_scan.json from scan_github.py")
    parser.add_argument("--x", help="x_scan.json from scan_x.py (optional)")
    window = parser.add_mutually_exclusive_group(required=True)
    window.add_argument("--month", help="YYYY-MM")
    window.add_argument("--start", help="YYYY-MM-DD (use with --end)")
    parser.add_argument("--end", help="YYYY-MM-DD (use with --start)")
    parser.add_argument("--out", required=True)
    args = parser.parse_args(argv)
    try:
        if args.month:
            start, end = month_window(args.month)
        else:
            if not args.end:
                raise ConfigError("--start needs --end")
            start, end = date.fromisoformat(args.start), date.fromisoformat(args.end)
        state = Path(args.state_dir)
        profile = load_profile(state)
        ledger = read_jsonl(state / "ledger.jsonl")
        github = load_json(args.github)
        xscan = load_json(args.x) if args.x else None
        result = classify(github, xscan, profile, ledger, start, end)
    except (ConfigError, ValueError, OSError) as exc:
        print(f"classify_and_dedupe: {exc}", file=sys.stderr)
        return 2
    write_json(args.out, result)
    print(json.dumps({"counts": result["counts"], "excluded": result["excluded"]}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
