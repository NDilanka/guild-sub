"""Stage 1 helper: seed or refresh the member's ledger.jsonl from portal records.

Input is either portal-analysis.md (the first fenced JSON array of records is used) or a
standalone JSON export: a list of records, or an object with a "contributions" list.
Re-running is safe. Rows match by portal id, so nothing is added twice.

Usage:
  python seed_ledger.py --input portal-analysis.md --state-dir <member state dir>
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path
from urllib.parse import urlsplit

from common import (
    PORTAL_POINTS,
    ConfigError,
    key_for_url,
    load_profile,
    read_jsonl,
    resolve_short_url,
    state_denylist,
    write_json,
    write_jsonl,
)

FENCE_RE = re.compile(r"```json[ \t]*\n(.*?)\n```", re.S)


class SeedError(ValueError):
    pass


def load_records(path: Path) -> tuple[list, str]:
    if not path.exists():
        raise SeedError(f"input not found: {path}")
    raw = path.read_text(encoding="utf-8")
    if path.suffix.lower() == ".md":
        for block in FENCE_RE.findall(raw):
            try:
                data = json.loads(block)
            except json.JSONDecodeError:
                continue
            if isinstance(data, list) and data and all(isinstance(r, dict) for r in data):
                return data, "markdown-json-fence"
        raise SeedError("no JSON array of portal records found in the markdown file")
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise SeedError(f"input is not valid JSON (line {exc.lineno})") from exc
    if isinstance(data, dict) and isinstance(data.get("contributions"), list):
        data = data["contributions"]
    if not isinstance(data, list):
        raise SeedError("JSON export must be a list of records or an object with a contributions list")
    return data, "json-export"


def build_row(rec: dict, aliases: dict, expand=None) -> tuple[dict, Counter]:
    """Turn one portal record into a ledger row. Raises ValueError for unusable records."""
    portal_id = str(rec.get("id") or "").strip()
    if not portal_id:
        raise ValueError("record has no id")
    activity = rec.get("activity")
    if activity not in PORTAL_POINTS:
        raise ValueError(f"unknown activity {activity!r}")

    links: list[str] = []
    for value in [rec.get("link"), *(rec.get("links") or [])]:
        if isinstance(value, str) and value.strip() and value.strip() not in links:
            links.append(value.strip())

    notes: Counter = Counter()
    keys: list[str] = []
    for url in links:
        expanded = None
        if urlsplit(url).netloc.lower() == "t.co":
            notes["tco_links"] += 1
            if expand:
                expanded = expand(url)
                notes["tco_resolved" if expanded else "tco_unresolved"] += 1
        key = key_for_url(url, aliases, expanded)
        if key and key not in keys:
            keys.append(key)
        if key and key != key_for_url(url, None, expanded):
            notes["keys_remapped_by_alias"] += 1
    if not keys:
        keys = [f"portal:{portal_id}"]

    portal_keys = rec.get("dedupe_keys")
    if isinstance(portal_keys, list) and set(portal_keys) != set(keys):
        notes["keys_differ_from_portal_export"] += 1

    try:
        points = int(rec.get("points"))
    except (TypeError, ValueError):
        points = PORTAL_POINTS[activity]

    row = {
        "portal_id": portal_id,
        "activity": activity,
        "title": rec.get("title") or "",
        "link": links[0] if links else None,
        "keys": keys,
        "status": rec.get("status") or "unknown",
        "points": points,
        "submitted_at": rec.get("submitted_at"),
        "reviewed_at": rec.get("reviewed_at"),
        "group_id": rec.get("group_id"),
        "group_index": rec.get("group_index"),
        "source": "portal-seed",
        "dup_of": None,
        "dup_key": None,
    }
    conversation = str(rec.get("conversation_id") or "").strip()
    if conversation:
        row["conversation_id"] = conversation
        row["thread_root"] = f"x:{conversation}"
    return row, notes


def merge_rows(existing: list[dict], incoming: list[dict]) -> tuple[list[dict], Counter]:
    """Merge by portal id. Rows missing from a newer export are kept and flagged, never deleted."""
    by_id: dict[str, dict] = {}
    for row in incoming:
        by_id.setdefault(row["portal_id"], row)
    stats: Counter = Counter()
    merged: list[dict] = []
    seen: set[str] = set()
    for old in existing:
        pid = old.get("portal_id")
        seen.add(pid)
        new = by_id.get(pid)
        if new is None:
            old["seen_in_last_export"] = False
            stats["missing_from_export"] += 1
            merged.append(old)
            continue
        updated = {**old, **new, "seen_in_last_export": True}
        if updated != old:
            stats["updated"] += 1
        merged.append(updated)
    for pid, row in by_id.items():
        if pid not in seen:
            row["seen_in_last_export"] = True
            merged.append(row)
            stats["added"] += 1
    return merged, stats


def _same_submission(a: dict, b: dict) -> bool:
    return bool(a.get("group_id")) and a.get("group_id") == b.get("group_id")


def mark_duplicates(rows: list[dict]) -> None:
    """Flag a row whose (activity, canonical key) already appears on an earlier row in another submission.

    Two links in one submission group, such as a repo and its site, are one submission, not a duplicate.
    """
    first: dict[tuple[str, str], dict] = {}
    for row in sorted(rows, key=lambda r: (r.get("submitted_at") or "", r["portal_id"])):
        row["dup_of"] = None
        row["dup_key"] = None
        for key in row["keys"]:
            prior = first.get((row["activity"], key))
            if prior and not _same_submission(prior, row):
                row["dup_of"], row["dup_key"] = prior["portal_id"], key
                break
        for key in row["keys"]:
            first.setdefault((row["activity"], key), row)


def load_x_texts(path: Path) -> dict:
    """Portal X posts as {status_id: {"text", "links"}}, from the portal-x-texts.json list that browse_x_export.py writes."""
    if not path.exists():
        raise SeedError(f"x texts not found: {path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise SeedError(f"x texts file is not valid JSON (line {exc.lineno})") from exc
    if not isinstance(data, list):
        raise SeedError("x texts file must be a JSON list")
    out: dict = {}
    for post in data:
        if isinstance(post, dict) and post.get("status_id"):
            entry = {"text": post.get("text") or "", "links": list(post.get("links") or [])}
            if post.get("conversation_id"):
                entry["conversation_id"] = str(post["conversation_id"])
            out[str(post["status_id"])] = entry
    return out


def attach_portal_x_texts(rows: list[dict], x_texts: dict, aliases: dict, denylist=None) -> Counter:
    """Read the text of posts already on the portal.

    A repo link inside one of those posts goes into text_keys, for dedupe. The text goes into
    x_text, for name matching. Text that matches the denylist is dropped before it is stored.
    """
    stats: Counter = Counter()
    kept: dict[str, dict] = {}
    for status_id, post in x_texts.items():
        if denylist is not None and denylist.check("portal_x_text", post["text"], *post["links"]):
            stats["denylisted_posts"] += 1
            continue
        kept[status_id] = post
    for row in rows:
        texts: list[str] = []
        keys: list[str] = []
        for key in row["keys"]:
            post = kept.get(key[2:]) if key.startswith("x:") else None
            if post is None:
                continue
            if post["text"]:
                texts.append(post["text"])
            if post.get("conversation_id") and not row.get("thread_root"):
                row["conversation_id"] = post["conversation_id"]
                row["thread_root"] = f"x:{post['conversation_id']}"
            for url in post["links"]:
                repo = key_for_url(url, aliases)
                if repo and repo.startswith("gh:") and repo not in keys:
                    keys.append(repo)
        row["text_keys"] = keys
        row["x_text"] = "\n".join(texts)
        stats["rows_with_x_text"] += bool(texts)
        stats["text_keys"] += len(keys)
    return stats


def seed(input_path, ledger_path, aliases: dict, expand=None, x_texts=None, denylist=None) -> dict:
    records, source = load_records(Path(input_path))
    rows: list[dict] = []
    rejected: Counter = Counter()
    notes: Counter = Counter()
    for rec in records:
        if not isinstance(rec, dict):
            rejected["record is not an object"] += 1
            continue
        try:
            row, row_notes = build_row(rec, aliases, expand)
        except ValueError as exc:
            rejected[str(exc)] += 1
            continue
        rows.append(row)
        notes.update(row_notes)

    merged, stats = merge_rows(read_jsonl(ledger_path), rows)
    mark_duplicates(merged)
    x_stats = attach_portal_x_texts(merged, x_texts or {}, aliases, denylist)
    write_jsonl(ledger_path, merged)

    groups: dict[tuple[str, str], list[dict]] = {}
    for row in merged:
        for key in row["keys"]:
            groups.setdefault((row["activity"], key), []).append(row)
    duplicate_groups = [
        {"activity": activity, "key": key, "portal_ids": [r["portal_id"] for r in members]}
        for (activity, key), members in sorted(groups.items())
        if len(members) > 1 and not all(_same_submission(members[0], m) for m in members[1:])
    ]
    return {
        "source": source,
        "records_in": len(records),
        "seeded": len(rows),
        "rejected": sum(rejected.values()),
        "rejected_reasons": dict(rejected),
        "ledger_rows": len(merged),
        "added": stats["added"],
        "updated": stats["updated"],
        "missing_from_export": stats["missing_from_export"],
        "status_counts": dict(Counter(r["status"] for r in merged)),
        "points_approved": sum(r["points"] for r in merged if r["status"] == "approved"),
        "canonical_keys": len({k for r in merged for k in r["keys"]}),
        "keys_remapped_by_alias": notes["keys_remapped_by_alias"],
        "keys_differ_from_portal_export": notes["keys_differ_from_portal_export"],
        "tco_links": notes["tco_links"],
        "tco_resolved": notes["tco_resolved"],
        "duplicate_rows": sum(1 for r in merged if r["dup_of"]),
        "duplicate_groups": duplicate_groups,
        "portal_x_posts": len(x_texts or {}),
        "portal_x_posts_denylisted": x_stats["denylisted_posts"],
        "rows_with_x_text": x_stats["rows_with_x_text"],
        "portal_text_repo_keys": x_stats["text_keys"],
        "rows_with_thread_root": sum(1 for r in merged if r.get("thread_root")),
    }


def cached_short_link_resolver():
    """Expand t.co links over the network, once per URL per run."""
    cache: dict[str, str | None] = {}

    def expand(url: str) -> str | None:
        if url not in cache:
            cache[url] = resolve_short_url(url)
        return cache[url]

    return expand


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Seed or refresh ledger.jsonl from portal records.")
    parser.add_argument("--input", required=True, help="portal-analysis.md or a JSON export")
    parser.add_argument("--state-dir", required=True, help="member state folder with profile.json")
    parser.add_argument("--ledger", help="ledger path (default: <state-dir>/ledger.jsonl)")
    parser.add_argument("--resolve-short-links", action="store_true", help="expand t.co links over the network")
    parser.add_argument("--x-texts", help="portal-x-texts.json (default: <state-dir>/portal-x-texts.json when present)")
    args = parser.parse_args(argv)

    state = Path(args.state_dir)
    x_path = Path(args.x_texts) if args.x_texts else state / "portal-x-texts.json"
    try:
        profile = load_profile(state)
        x_texts = load_x_texts(x_path) if (args.x_texts or x_path.exists()) else None
        report = seed(
            args.input,
            Path(args.ledger) if args.ledger else state / "ledger.jsonl",
            profile["url_aliases"],
            cached_short_link_resolver() if args.resolve_short_links else None,
            x_texts=x_texts,
            denylist=state_denylist(state),
        )
    except (ConfigError, SeedError, OSError) as exc:
        print(f"seed_ledger: {exc}", file=sys.stderr)
        return 2
    write_json(state / "seed-report.json", report)
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
