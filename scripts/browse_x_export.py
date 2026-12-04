"""Browser mode (B) helper: turn an anomalyco/browse X collection into guild-sub inputs.

Input is one or more JSON lists of post records captured from the member's X search or timeline.
Each record has status_id, created_at, author_handle, text, is_reply, is_retweet, is_quote,
has_media, has_video, and links (a list of {href, shown}). Writes three files:

  x-browser.json         the month's own posts, for scan_x.py (mode browser), with expanded links
  portal-x-texts.json    text and expanded links of posts already on the portal, for seed_ledger.py
  portal-x-missing.json  portal post IDs not in the capture. Open each status page to fill them in.

t.co links are expanded over the network (one read-only HEAD request per link) unless --no-resolve.
Text that matches the denylist is dropped before anything is written. Only counts are printed.

Usage:
  python browse_x_export.py --state-dir <state> --month YYYY-MM --raw <capture.json> [--raw <more.json> ...] \
      --portal-export <portal-export.json> --out-browser <x-browser.json> \
      --out-portal-texts <portal-x-texts.json> --out-missing <portal-x-missing.json> [--no-resolve]
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit

from common import (
    ConfigError,
    Denylist,
    load_json,
    load_profile,
    month_window,
    resolve_short_url,
    state_denylist,
    status_from_url,
    write_json,
)


def union_records(batches: list[list[dict]]) -> dict[str, dict]:
    """One record per status ID. The first capture that has it wins."""
    out: dict[str, dict] = {}
    for batch in batches:
        for rec in batch:
            sid = str(rec.get("status_id") or "").strip()
            if sid.isdigit() and sid not in out:
                out[sid] = rec
    return out


def portal_status_ids(rows: list[dict]) -> list[str]:
    ids: list[str] = []
    for row in rows:
        for link in [row.get("link") or "", *(row.get("links") or [])]:
            sid = status_from_url(link) if link else None
            if sid and sid not in ids:
                ids.append(sid)
    return ids


def _short_hrefs(records: list[dict]) -> list[str]:
    hrefs = set()
    for rec in records:
        for link in rec.get("links") or []:
            href = (link.get("href") or "").strip()
            if urlsplit(href).netloc.lower() == "t.co":
                hrefs.add(href)
    return sorted(hrefs)


def prefetch(records: list[dict], resolver) -> dict[str, str | None]:
    """Expand every distinct t.co link once, in parallel. Without a resolver, nothing is expanded."""
    if resolver is None:
        return {}
    hrefs = _short_hrefs(records)
    with ThreadPoolExecutor(max_workers=8) as pool:
        return dict(zip(hrefs, pool.map(resolver, hrefs)))


def expand_links(links: list[dict], cache: dict, stats: Counter) -> list[str]:
    """Expanded targets in order. A short link that did not resolve stays as it is and is counted."""
    out: list[str] = []
    for link in links or []:
        href = (link.get("href") or "").strip()
        if not href.startswith("https://"):
            continue
        if urlsplit(href).netloc.lower() != "t.co":
            out.append(href)
            continue
        target = cache.get(href)
        if target:
            stats["t_co_resolved"] += 1
            out.append(target)
        else:
            stats["t_co_unresolved"] += 1
            out.append(href)
    return list(dict.fromkeys(out))


def build_outputs(batches: list[list[dict]], profile: dict, denylist: Denylist, month: str,
                  portal_rows: list[dict], resolver=resolve_short_url) -> dict:
    start, end = month_window(month)
    handle = (profile["x"].get("handle") or "").strip().lstrip("@").lower()
    union = union_records(batches)
    stats: Counter = Counter({"records_read": sum(len(b) for b in batches), "unique_posts": len(union)})
    authored = {sid: rec for sid, rec in union.items() if (rec.get("author_handle") or "").lower() == handle}
    stats["author_posts"] = len(authored)
    cache = prefetch(list(authored.values()), resolver)

    month_posts: list[dict] = []
    for sid, rec in sorted(authored.items(), key=lambda kv: kv[1].get("created_at") or ""):
        day = (rec.get("created_at") or "")[:10]
        if not start.isoformat() <= day <= end.isoformat():
            stats["outside_month"] += 1
            continue
        text = rec.get("text") or ""
        links = expand_links(rec.get("links"), cache, stats)
        if denylist.check("x_post", text, *links):
            stats["denylisted_month_posts"] += 1
            continue
        stats["month_kept"] += 1
        stats["month_replies"] += bool(rec.get("is_reply"))
        stats["month_retweets"] += bool(rec.get("is_retweet"))
        stats["month_quotes"] += bool(rec.get("is_quote"))
        stats["month_with_links"] += bool(links)
        month_posts.append({
            "status_id": sid,
            "url": f"https://x.com/{handle}/status/{sid}",
            "created_at": rec.get("created_at"),
            "text": text,
            "conversation_id": None,
            "author_handle": handle,
            "is_reply": bool(rec.get("is_reply")),
            "is_quote": bool(rec.get("is_quote")),
            "is_retweet": bool(rec.get("is_retweet")),
            "expanded_links": links,
            "has_video": bool(rec.get("has_video")),
            "has_media": bool(rec.get("has_media")),
        })

    portal_texts: list[dict] = []
    missing: list[str] = []
    portal_ids = portal_status_ids(portal_rows)
    stats["portal_ids"] = len(portal_ids)
    for sid in portal_ids:
        rec = authored.get(sid)
        if rec is None:
            missing.append(sid)
            continue
        text = rec.get("text") or ""
        links = expand_links(rec.get("links"), cache, Counter())
        if denylist.check("portal_x_text", text, *links):
            stats["denylisted_portal_posts"] += 1
            continue
        portal_texts.append({"status_id": sid, "created_at": rec.get("created_at"), "text": text, "links": links})
    stats["portal_found"] = len(portal_texts)
    stats["portal_missing"] = len(missing)
    return {
        "browser": {"handle": handle, "posts": month_posts},
        "portal_texts": portal_texts,
        "missing": missing,
        "stats": dict(stats),
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Turn an anomalyco/browse X capture into guild-sub inputs.")
    parser.add_argument("--state-dir", required=True)
    parser.add_argument("--month", required=True, help="YYYY-MM")
    parser.add_argument("--raw", action="append", required=True, help="JSON list of captured post records (repeatable)")
    parser.add_argument("--portal-export", required=True)
    parser.add_argument("--out-browser", required=True)
    parser.add_argument("--out-portal-texts", required=True)
    parser.add_argument("--out-missing", required=True)
    parser.add_argument("--no-resolve", action="store_true", help="keep t.co links unexpanded (offline run)")
    args = parser.parse_args(argv)
    try:
        profile = load_profile(args.state_dir)
        denylist = state_denylist(args.state_dir)
        batches = [load_json(path) for path in args.raw]
        portal_rows = load_json(args.portal_export)
        if isinstance(portal_rows, dict):
            portal_rows = portal_rows.get("contributions") or []
        result = build_outputs(batches, profile, denylist, args.month, portal_rows,
                               None if args.no_resolve else resolve_short_url)
    except (ConfigError, ValueError, OSError) as exc:
        print(f"browse_x_export: {exc}", file=sys.stderr)
        return 2
    write_json(args.out_browser, result["browser"])
    write_json(args.out_portal_texts, result["portal_texts"])
    write_json(args.out_missing, result["missing"])
    print(json.dumps(result["stats"], indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
