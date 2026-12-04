"""Stage 5: build the monthly draft batch and run the voice and compliance linter.

Each draft is one portal submission with the exact form fields: title, links (each with
its suggested type), optional file, and description. Nothing is submitted here. The
output is drafts/YYYY-MM.md for the member to approve. With --json-out it also writes the
structured review data that render_review_html.py turns into the review cockpit.

Usage:
  python draft_batch.py --state-dir <member state dir> --candidates <candidates.json> --out <drafts.md> \
      [--json-out <drafts.json>] [--lint-out <lint.json>]
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from datetime import date
from pathlib import Path

from common import (
    DRAFTABLE_TYPES,
    PORTAL_POINTS,
    SCRUB_PATTERNS,
    ConfigError,
    Denylist,
    first_sentence,
    load_json,
    load_profile,
    numbers_in,
    scrub_findings,
    state_denylist,
    utc_now_iso,
    write_json,
    write_text_atomic,
)

REVIEW_SCHEMA = "guild-sub.drafts.v1"
TITLE_LIMIT = 120
TITLE_SOURCE_LIMIT = 200
DESCRIPTION_LIMIT = 2000
LINK_LIMIT = 500
MAX_LINKS = 5
HYPE_RE = re.compile(
    r"\b(?:revolutionary|revolutionize|game[- ]changer|unlock(?:s|ed|ing)?|supercharge[sd]?|"
    r"blazing[- ]fast|mind[- ]blowing|seamless(?:ly)?|effortless(?:ly)?)\b|\b10x\b",
    re.I,
)
NOT_JUST_RE = re.compile(r"\bnot just\b[^.!?]*\bbut\b", re.I)
DASH_RE = re.compile(r"[\u2013\u2014]")
EMOJI_RE = re.compile("[\U0001F300-\U0001FAFF\u2600-\u27BF]")
LEAD_MENTIONS_RE = re.compile(r"^(?:\s*@\w+)+")
URL_RE = re.compile(r"https?://\S+")
MONEY_TERMS_RE = re.compile(r"\b(?:payments?|paid|pay|money|charg\w*|checkout|escrow|refund\w*|payouts?)\b", re.I)
WRITABLE_ACTIONS = ("new", "update", "new_kind")
SPONSOR_HOLD = ("sponsored work: a linked X post lacks the disclosure line. "
                "Add the line to the post, or drop the post, then approve.")


def _mid_colon_positions(text: str) -> list[int]:
    hits = []
    for match in re.finditer(r"[A-Za-z)]:\s", text):
        start = max(text.rfind(ch, 0, match.start()) for ch in ".!?\n") + 1
        if len(text[start:match.start()].split()) >= 3:
            hits.append(match.start())
    return hits


def _pretty_day(text: str) -> str:
    day = date.fromisoformat(text[:10])
    return f"{day.strftime('%B')} {day.day}"


FALLBACK_SUMMARY = "A project built with Droid"


def _repo_summary(story: dict, limit: int) -> str:
    """A plain one-sentence summary of a repo: no colon that breaks a sentence, never just the repo name."""
    summary = first_sentence(story.get("repo_description") or "", limit)
    summary = re.sub(r":\s+(\S)", lambda m: ". " + m.group(1).upper(), summary)
    if not summary or summary.lower() == story["name"].lower():
        return FALLBACK_SUMMARY
    return summary[:1].upper() + summary[1:]


def _trim_title(title: str, limit: int) -> str:
    """Cut a title at a sentence break when that keeps enough text, else at a word, and never leave a bracket open."""
    head = title[:limit]
    first_sentence_part = head.rsplit(". ", 1)[0]
    cut = first_sentence_part if ". " in head and len(first_sentence_part) >= 30 else head.rsplit(" ", 1)[0]
    if cut.count("(") > cut.count(")"):
        cut = cut[:cut.rfind("(")]
    return cut.rstrip(" ,;+(.")


def _title(story: dict, members: list[dict]) -> tuple[str, list[str]]:
    flags: list[str] = []
    if story["kind"] == "repo":
        if story["credit"]:
            title = f"{story['name']} - {story['credit']['title_phrase']}"
        else:
            title = f"{story['name']} - {_repo_summary(story, TITLE_SOURCE_LIMIT)}"
    else:
        text = LEAD_MENTIONS_RE.sub("", EMOJI_RE.sub("", URL_RE.sub("", members[0].get("text") or ""))).strip()
        title = first_sentence(text, TITLE_SOURCE_LIMIT)
        colons = _mid_colon_positions(title)
        if colons:
            title = title[:colons[0] + 1].rstrip(" ,;-")
        if not title:
            title = f"X post from {members[0]['posts'][0]['created_at'][:10]}"
            flags.append("NEEDS_TITLE")
    if len(title) > TITLE_LIMIT:
        title = _trim_title(title, TITLE_LIMIT)
        flags.append("TITLE_TRUNCATED")
    return title, flags


def _description(story: dict, members: list[dict], month_name: str, year: int) -> str | None:
    lines: list[str] = []
    if story["kind"] == "repo":
        if story["credit"]:
            lines.append(story["credit"]["sentence"])
        else:
            summary = _repo_summary(story, 200)
            lines.append(summary if summary[-1] in ".!?" else f"{summary}.")
        ev = story["evidence"]
        commit_dates = sorted(c["date"] for c in ev["commits"] if c.get("date"))
        made = ev["owner_trailer_commits"] + ev["bot_commits"]
        body = []
        if made:
            span = ""
            if commit_dates and commit_dates[0] != commit_dates[-1]:
                span = f", from {_pretty_day(commit_dates[0])} to {_pretty_day(commit_dates[-1])}"
            elif commit_dates:
                span = f", on {_pretty_day(commit_dates[0])}"
            noun, verb = ("commit", "was") if made == 1 else ("commits", "were")
            body.append(f"In {month_name} {year}, {made} {noun} in the repo {verb} made with Droid{span}.")
        prs = [p for p in ev["pull_requests"] if p.get("trailer")]
        if prs:
            body.append(f"{len(prs)} pull request(s) from the window carry a Droid co-author trailer.")
        if ev["releases"]:
            body.append(f"{len(ev['releases'])} release(s) shipped in the window.")
        if body:
            lines.append(" ".join(body))
        proof = f"Proof: {story['repo_url']}."
        if story.get("status_note"):
            proof += f" Status: {story['status_note']}."
        lines.append(proof)
    sponsor = story.get("sponsor")
    if sponsor and story["kind"] == "repo":
        lines.append(sponsor["ambassador_line"])
    money = story.get("money")
    if money:
        lines.append(f"{money['line']}.")
    if not lines:
        return None
    text = "\n\n".join(lines) if story["kind"] == "repo" else " ".join(lines)
    return text[:DESCRIPTION_LIMIT].rstrip() if len(text) > DESCRIPTION_LIMIT else text


def _evidence_lines(story: dict, members: list[dict]) -> list[str]:
    lines = []
    ev = story.get("evidence", {})
    for commit in (ev.get("commits") or [])[:10]:
        lines.append(f"- commit {commit['sha'][:7]} ({commit.get('date', '')}, {commit.get('by', 'owner')}): {commit.get('subject', '')}")
    if len(ev.get("commits") or []) > 10:
        lines.append(f"- {len(ev['commits']) - 10} more commits in the evidence file")
    for pr in ev.get("pull_requests") or []:
        if pr.get("trailer"):
            lines.append(f"- pull request #{pr['number']} with a Droid trailer: {pr['title']}")
    for rel in ev.get("releases") or []:
        lines.append(f"- release {rel['tag']} ({rel['published_at']})")
    for post in [p for m in members for p in m.get("posts", [])]:
        lines.append(f"- X post {post['key'][2:]} ({post['created_at'][:10]}): {post['url']}")
    return lines


def _lint_text(field: str, text: str, generated: bool, issues: list[dict], max_emoji: int, own_words: bool = False) -> None:
    """Voice checks. The member's own post text (own_words) keeps its colons and emoji; the rest still applies."""
    severity = "error" if generated else "warning"

    def add(rule: str, detail: str, sev: str = severity) -> None:
        issues.append({"rule": rule, "severity": sev, "field": field, "detail": detail})

    for match in DASH_RE.finditer(text):
        add("dash", f"{'em' if match.group() == chr(0x2014) else 'en'} dash at offset {match.start()}")
    if not own_words:
        for pos in _mid_colon_positions(text):
            add("mid_sentence_colon", f"colon at offset {pos}")
    for match in HYPE_RE.finditer(text):
        add("hype_word", f"hype term at offset {match.start()}")
    if NOT_JUST_RE.search(text):
        add("not_just_but", "not just ... but construction", "warning")
    emoji = len(EMOJI_RE.findall(text))
    if emoji > max_emoji and not own_words:
        add("emoji", f"{emoji} emoji, limit {max_emoji}")
    for label in scrub_findings(text):
        add(f"scrub_{label}", "private-looking string found")


def lint_entry(entry: dict, story: dict, members: list[dict], profile: dict, denylist: Denylist,
               allowed_numbers: set[int]) -> list[dict]:
    issues: list[dict] = []
    max_emoji = int(profile["voice"].get("max_emoji", 0))
    title, description = entry["title"], entry["description"] or ""

    if not title.strip():
        issues.append({"rule": "title_missing", "severity": "error", "field": "title", "detail": "empty title"})
    if len(title) > TITLE_LIMIT:
        issues.append({"rule": "title_length", "severity": "error", "field": "title", "detail": f"{len(title)} > {TITLE_LIMIT}"})
    if len(description) > DESCRIPTION_LIMIT:
        issues.append({"rule": "description_length", "severity": "error", "field": "description", "detail": f"{len(description)} > {DESCRIPTION_LIMIT}"})
    if not 1 <= len(entry["links"]) <= MAX_LINKS:
        issues.append({"rule": "link_count", "severity": "error", "field": "links", "detail": f"{len(entry['links'])} links, need 1 to 5"})
    for link in entry["links"]:
        if not link["url"].startswith("https://"):
            issues.append({"rule": "link_not_https", "severity": "error", "field": "links", "detail": "link must start with https://"})
        if len(link["url"]) > LINK_LIMIT:
            issues.append({"rule": "link_length", "severity": "error", "field": "links", "detail": f"link longer than {LINK_LIMIT}"})

    generated_title = story["kind"] == "repo"
    _lint_text("title", title, generated_title, issues, max_emoji)
    if description:
        _lint_text("description", description, True, issues, max_emoji)
    for member in members:
        if member.get("text"):
            _lint_text("post_text", member["text"], False, issues, max_emoji, own_words=True)

    combined = " ".join([title, description, *(m.get("text") or "" for m in members)])
    if denylist.check("lint", combined):
        issues.append({"rule": "denylist_match", "severity": "error", "field": "draft", "detail": "denylist pattern matched"})

    if story["money"]:
        line = story["money"]["line"]
        if line not in description and not any(line in (m.get("text") or "") for m in members):
            issues.append({"rule": "money_line_missing", "severity": "error", "field": "description",
                           "detail": f"payment rule needs: {line}"})
        for member in members:
            if member.get("text") and MONEY_TERMS_RE.search(member["text"]) and line not in member["text"]:
                issues.append({"rule": "money_line_missing_on_post", "severity": "error", "field": "post_text",
                               "detail": "payment mention without the sandbox line in the post"})
    if story["sponsor"]:
        ambassador = story["sponsor"]["ambassador_line"]
        disclosure = story["sponsor"]["disclosure"]
        if story["kind"] == "repo" and ambassador not in description:
            issues.append({"rule": "sponsor_disclosure_missing", "severity": "error", "field": "description",
                           "detail": "sponsor rule needs the ambassador line"})
        for member in members:
            if member.get("text") and disclosure.lower() not in member["text"].lower():
                issues.append({"rule": "sponsor_disclosure_missing", "severity": "error", "field": "post_text",
                               "detail": "sponsored post lacks the disclosure line"})
    if story["credit"]:
        if story["credit"]["title_phrase"] not in title:
            issues.append({"rule": "credit_missing", "severity": "error", "field": "title", "detail": "upstream credit not in title"})
        if story["credit"]["sentence"] not in description:
            issues.append({"rule": "credit_missing", "severity": "error", "field": "description", "detail": "upstream credit not in description"})
    if "NEEDS_TITLE" in entry["flags"]:
        issues.append({"rule": "needs_title", "severity": "error", "field": "title", "detail": "post has no text to title it"})

    checked = numbers_in(URL_RE.sub("", f"{title} {description}"))
    for number in sorted(checked - allowed_numbers):
        issues.append({"rule": "number_not_in_evidence", "severity": "warning", "field": "description",
                       "detail": f"number {number} is not in the evidence"})
    return issues


def _points(members: list[dict]) -> tuple[int, dict]:
    ordered = sorted(members, key=lambda m: -m["points"])
    main = ordered[0]
    total = main["points"] + (len(members) - 1)
    return total, main


def _hold_reason(story: dict) -> str:
    if story.get("hold_reason"):
        return story["hold_reason"]
    ids = ", ".join(story.get("prior_portal_ids") or []) or "none"
    if "ALREADY_SUBMITTED" in story["flags"]:
        return f"repo link found in a portal X post (portal ids: {ids}). Drop it, or approve it as a new entry."
    if "POSSIBLE_PRIOR_SUBMISSION" in story["flags"]:
        return f"name found in portal titles or X post text (portal ids: {ids}). Check before you submit."
    return "on hold in your profile"


def _entry_for(story: dict, members: list[dict], entry_id: str, ctx: dict) -> dict:
    """One draft: title, description, links, points, evidence, and the linter result."""
    month_name, year, start = ctx["month_name"], ctx["year"], ctx["start"]
    title, title_flags = _title(story, members)
    story["repo_url"] = next((m["link"] for m in members if m["activity"] == "project_public"), None) or \
        next((m["link"] for m in story["members"] if m["activity"] == "project_public"), "")
    description = _description(story, members, month_name, year)
    total, main = _points(members)
    ordered = [main, *[m for m in members if m is not main]]
    links = []
    for index, member in enumerate(ordered):
        links.append({
            "role": "main" if index == 0 else "extra",
            "activity": member["activity"],
            "url": member["link"],
            "points": member["points"] if index == 0 else 1,
            "key": member["key"],
        })
    ev = story.get("evidence", {})
    allowed = numbers_in(json.dumps(ev, default=str)) | numbers_in(story.get("repo_description") or "")
    allowed |= numbers_in(" ".join(m.get("text") or "" for m in members))
    allowed |= numbers_in(f"{month_name} {year} {start.month} {start.day}")
    allowed |= {ev.get("owner_trailer_commits", 0) + ev.get("bot_commits", 0), len(ev.get("pull_requests") or []),
                len(ev.get("releases") or []), len(members), total}
    actions = {m["action"] for m in members}
    action = "update" if "update" in actions else ("new kind" if "new_kind" in actions else "new")
    sponsor, credit = story["sponsor"], story["credit"]
    entry = {
        "id": entry_id,
        "story_id": story["id"],
        "kind": "repo" if story["kind"] == "repo" else "post",
        "name": story.get("name") or "",
        "tier": story["tier"],
        "tier_reasons": story["tier_reasons"],
        "action": action,
        "flags": unique_list([*story["flags"], *title_flags]),
        "title": title,
        "description": description,
        "links": links,
        "points_total": total,
        "evidence_lines": _evidence_lines(story, members),
        "skipped_members": [m["key"] for m in story["members"] if m not in members],
        "matched_portal_ids": sorted({pid for m in members for pid in m.get("matched_portal_ids", [])}),
        "thread_roots": sorted({m["thread_root"] for m in members if m.get("thread_root")}),
        "member_texts": [m["text"] for m in members if m.get("text")],
        "sponsor": ({"ambassador_line": sponsor["ambassador_line"], "disclosure": sponsor["disclosure"]} if sponsor else None),
        "money_line": story["money"]["line"] if story["money"] else None,
        "credit": ({"title_phrase": credit["title_phrase"], "sentence": credit["sentence"]} if credit else None),
        "allowed_numbers": sorted(allowed),
    }
    entry["lint"] = lint_entry(entry, story, members, ctx["profile"], ctx["denylist"], allowed)
    return entry


def unique_list(items):
    seen, out = set(), []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def lint_rules(profile: dict) -> dict:
    """The linter limits and patterns that the review cockpit runs again on every edit."""
    return {
        "title_limit": TITLE_LIMIT,
        "description_limit": DESCRIPTION_LIMIT,
        "link_limit": LINK_LIMIT,
        "max_links": MAX_LINKS,
        "max_emoji": int(profile["voice"].get("max_emoji", 0)),
        "dash_pattern": DASH_RE.pattern,
        "hype_pattern": HYPE_RE.pattern,
        "not_just_pattern": NOT_JUST_RE.pattern,
        "emoji_pattern": EMOJI_RE.pattern,
        "money_terms_pattern": MONEY_TERMS_RE.pattern,
        "scrub_patterns": [{"label": label, "source": pattern.pattern} for label, pattern in SCRUB_PATTERNS],
    }


def skipped_audit(story: dict) -> dict:
    """What was left out and why, with no private denylist text."""
    members = story["members"]
    return {
        "id": story["id"],
        "name": story.get("name") or story["id"],
        "kind": "repo" if story["kind"] == "repo" else "post",
        "tier": story["tier"],
        "portal_ids": sorted({pid for m in members for pid in m.get("matched_portal_ids", [])}),
        "reasons": [{"member": m["key"], "activity": m["activity"],
                     "reason": m.get("reason") or "already_on_portal",
                     "matched_portal_ids": m.get("matched_portal_ids", [])}
                    for m in members if m["action"] == "skip"],
        "evidence_lines": _evidence_lines(story, members)[:12],
        "post_texts": [m["text"] for m in members if m.get("text")][:5],
    }


def build_drafts(candidates: dict, profile: dict, denylist: Denylist) -> dict:
    window = candidates["window"]
    start = date.fromisoformat(window["start"])
    ctx = {"month_name": start.strftime("%B"), "year": start.year, "start": start,
           "profile": profile, "denylist": denylist}
    entries: list[dict] = []
    held_entries: list[dict] = []
    lint_rows: list[dict] = []
    skipped: list[dict] = []
    held: list[dict] = []

    for story in candidates["stories"]:
        if story["decision"] == "skip":
            skipped.append(story)
            continue
        writable = [m for m in story["members"] if m["action"] in WRITABLE_ACTIONS]
        members = [m for m in writable if m["activity"] in PORTAL_POINTS and m["activity"] not in ("bug_report", "product_feedback")]
        sponsor_gap = bool(story["sponsor"]) and any(
            m.get("text") and story["sponsor"]["disclosure"].lower() not in m["text"].lower() for m in members)
        if story["decision"] == "hold" or sponsor_gap:
            if sponsor_gap:
                story["hold_reason"] = SPONSOR_HOLD
            held.append(story)
            if members:
                entry = _entry_for(story, members, f"H-{len(held_entries) + 1:02d}", ctx)
                entry["hold_reason"] = _hold_reason(story)
                held_entries.append(entry)
            continue
        if not writable:
            skipped.append(story)
            continue
        if not members:
            continue
        entry = _entry_for(story, members, f"D-{len(entries) + 1:02d}", ctx)
        for issue in entry["lint"]:
            lint_rows.append({"draft": entry["id"], "story_id": story["id"], **issue})
        entries.append(entry)

    counts = Counter(e["action"] for e in entries)
    severity = Counter(i["severity"] for i in lint_rows)
    summary = {
        "drafts": len(entries),
        "new": counts.get("new", 0),
        "update": counts.get("update", 0),
        "new_kind": counts.get("new kind", 0),
        "tier2": sum(1 for e in entries if e["tier"] == 2),
        "held": len(held),
        "skipped_already_on_portal": len(skipped),
        "lint_errors": severity.get("error", 0),
        "lint_warnings": severity.get("warning", 0),
        "points_total": sum(e["points_total"] for e in entries),
    }
    markdown = render_markdown(candidates, entries, skipped, held, summary)
    review = {
        "schema": REVIEW_SCHEMA,
        "month": window["start"][:7],
        "generated_at": utc_now_iso(),
        "window": window,
        "summary": summary,
        "lint_rules": lint_rules(profile),
        "portal_types": {kind: PORTAL_POINTS[kind] for kind in DRAFTABLE_TYPES},
        "entries": entries,
        "held": held_entries,
        "skipped": [skipped_audit(s) for s in skipped],
    }
    return {"entries": entries, "lint": lint_rows, "summary": summary, "markdown": markdown,
            "denylist_counts": dict(denylist.counts), "review": review}


def render_markdown(candidates: dict, entries: list[dict], skipped: list[dict], held: list[dict], summary: dict) -> str:
    window = candidates["window"]
    month = window["start"][:7]
    out = [
        f"# Guild drafts, {month}",
        "",
        f"Generated {utc_now_iso()} by guild-sub. Nothing here is submitted. Approve, edit, or drop each draft ID. Only approved IDs go to stage 7.",
        "",
        f"- Window: {window['start']} to {window['end']}",
        f"- Drafts: {summary['drafts']} (new {summary['new']}, update {summary['update']}, new kind {summary['new_kind']}), total suggested points {summary['points_total']}",
        f"- Tier 2 drafts that need your decision: {summary['tier2']}",
        f"- Held, not drafted (your decision): {summary['held']}",
        f"- Already on the portal, skipped: {summary['skipped_already_on_portal']}",
        f"- Lint: {summary['lint_errors']} errors, {summary['lint_warnings']} warnings. Fix errors before approval.",
        "",
    ]
    for entry in entries:
        tier = f"Tier {entry['tier']}" + (f" ({', '.join(entry['tier_reasons'])})" if entry["tier_reasons"] else "")
        errors = [i for i in entry["lint"] if i["severity"] == "error"]
        warnings = [i for i in entry["lint"] if i["severity"] == "warning"]
        out += [
            f"## {entry['id']}",
            "",
            "- Decision: [ ] approve  [ ] edit  [ ] drop",
            f"- Action: {entry['action']}. {tier}",
            f"- Flags: {', '.join(entry['flags']) or 'none'}",
            f"- Suggested points: {entry['points_total']}",
            "- Portal form, one row per link (the type is set per link):",
        ]
        for index, link in enumerate(entry["links"], start=1):
            role = "main" if link["role"] == "main" else "extra"
            out.append(f"  {index}. {link['activity']} ({role}, {link['points']} pt): {link['url']}")
        out += [
            f"- Title ({len(entry['title'])}/{TITLE_LIMIT} characters):",
            "",
            "  ```text",
            f"  {entry['title']}",
            "  ```",
            "",
        ]
        if entry["description"]:
            out += [
                f"- Description ({len(entry['description'])}/{DESCRIPTION_LIMIT} characters):",
                "",
                "  ```text",
            ]
            out += [f"  {line}" if line else "  " for line in entry["description"].split("\n")]
            out += ["  ```", ""]
        else:
            out += ["- Description: not required for this type.", ""]
        out.append("- File: none")
        out.append("")
        out.append("Evidence:")
        out += entry["evidence_lines"] or ["- (none)"]
        if entry["skipped_members"]:
            out.append(f"- Already on the portal, left out of this draft: {', '.join(entry['skipped_members'])}")
        out += [
            "",
            f"Lint: {len(errors)} errors, {len(warnings)} warnings"
            + (f". Errors: {', '.join(sorted({i['rule'] for i in errors}))}" if errors else "")
            + (f". Warnings: {', '.join(sorted({i['rule'] for i in warnings}))}" if warnings else ""),
            "",
        ]
    if held:
        out += ["## Held, not drafted (your decision)", ""]
        out += [f"- {s['id']}: {_hold_reason(s)}" for s in held]
        out.append("")
    if skipped:
        out += ["## Skipped, already on the portal", ""]
        for story in skipped:
            ids = sorted({pid for m in story["members"] for pid in m.get("matched_portal_ids", [])})
            out.append(f"- {story['id']} (portal ids: {', '.join(ids) or 'none'})")
        out.append("")
    return "\n".join(out) + "\n"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Build the monthly draft batch and lint it.")
    parser.add_argument("--state-dir", required=True)
    parser.add_argument("--candidates", required=True)
    parser.add_argument("--out", required=True, help="drafts Markdown path")
    parser.add_argument("--json-out", help="structured drafts JSON for the review cockpit")
    parser.add_argument("--lint-out", help="optional lint JSON path")
    args = parser.parse_args(argv)
    try:
        profile = load_profile(args.state_dir)
        candidates = load_json(args.candidates)
        result = build_drafts(candidates, profile, state_denylist(args.state_dir))
    except (ConfigError, ValueError, OSError) as exc:
        print(f"draft_batch: {exc}", file=sys.stderr)
        return 2
    write_text_atomic(args.out, result["markdown"])
    if args.json_out:
        write_json(args.json_out, result["review"])
    if args.lint_out:
        write_json(args.lint_out, {"summary": result["summary"], "lint": result["lint"]})
    print(json.dumps({"summary": result["summary"], "denylist_counts": result["denylist_counts"]}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
