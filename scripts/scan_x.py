"""Stage 2 (X): normalize X posts into x_scan.json from one of three sources.

  --mode api      X API v2 JSON from a timeline call (mode A). Accepts {"data": [...], "includes": {...}} or a list.
  --mode browser  JSON exported by the browse runbook in scripts/scan_x_browser.md (mode B, default).
  --mode csv      The posts CSV from X Analytics (Content tab, Download CSV). Mode B, the fast path for a month.
                  Its post text has no links, so pass --thread-links for the links read on the post pages.
  --mode paste    Text file with one X status URL per line, optionally followed by a tab and the post text (mode C).

All four produce the same x_scan.json. Posts outside the window, retweets, and denylisted
posts are dropped and counted. Denylisted text is never written out.

Usage:
  python scan_x.py --state-dir <member state dir> --mode browser --input <file.json> --month 2026-11 --out <file.json>
  python scan_x.py --state-dir <member state dir> --mode csv --input <x-analytics.csv> --month 2026-11 --out <file.json> \
      [--thread-links <x-thread-links.json> --resolve-short-links]
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import re
import sys
from collections import Counter
from datetime import date
from pathlib import Path

from common import (
    ConfigError,
    canonical_url,
    key_for_url,
    load_json,
    load_profile,
    month_window,
    parse_timestamp,
    resolve_short_url,
    snowflake_time,
    state_denylist,
    status_from_url,
    unique,
    utc_now_iso,
    write_json,
)

SCHEMA = "guild-sub.x-scan.v1"
THREAD_SCHEMA = "guild-sub.x-thread-links.v1"
MODES = ("api", "browser", "csv", "paste")
CSV_COLUMNS = ("Post id", "Post text", "Post Link")
SHORT_REPLY_CHARS = 200
URL_IN_TEXT_RE = re.compile(r"https?://[^\s<>\"]+")


def _api_posts(payload) -> list[dict]:
    if isinstance(payload, dict):
        tweets = payload.get("data") or []
        included = payload.get("includes") or {}
    else:
        tweets, included = payload or [], {}
    if isinstance(tweets, dict):
        tweets = [tweets]
    media_types = {m.get("media_key"): m.get("type") for m in included.get("media") or []}
    posts = []
    for tweet in [*tweets, *(included.get("tweets") or [])]:
        refs = {r.get("type") for r in tweet.get("referenced_tweets") or []}
        urls = [u.get("expanded_url") or u.get("url") for u in (tweet.get("entities") or {}).get("urls") or []]
        media_keys = (tweet.get("attachments") or {}).get("media_keys") or []
        types = {media_types.get(k) for k in media_keys}
        posts.append({
            "status_id": str(tweet.get("id") or ""),
            "created_at": tweet.get("created_at"),
            "text": tweet.get("text") or "",
            "conversation_id": str(tweet.get("conversation_id") or tweet.get("id") or ""),
            "author_id": str(tweet.get("author_id") or ""),
            "is_reply": "replied_to" in refs,
            "is_quote": "quoted" in refs,
            "is_retweet": "retweeted" in refs,
            "links": [u for u in urls if u],
            "has_video": bool(types & {"video", "animated_gif"}),
            "has_media": bool(media_keys),
            "date_source": "api",
        })
    return posts


def _browser_posts(payload) -> tuple[list[dict], list[str]]:
    warnings: list[str] = []
    if isinstance(payload, dict):
        if payload.get("status") == "signin_required":
            return [], ["X showed a sign-in or login wall. No posts were read."]
        raw = payload.get("posts") or []
    else:
        raw = payload or []
    posts = []
    for item in raw:
        posts.append({
            "status_id": item.get("status_id") or status_from_url(item.get("url") or ""),
            "url": item.get("url"),
            "created_at": item.get("created_at"),
            "text": item.get("text") or "",
            "conversation_id": item.get("conversation_id"),
            "author_handle": item.get("author_handle") or "",
            "is_reply": bool(item.get("is_reply")),
            "is_quote": bool(item.get("is_quote")),
            "is_retweet": bool(item.get("is_retweet")),
            "links": list(item.get("expanded_links") or []),
            "has_video": bool(item.get("has_video")),
            "has_media": bool(item.get("has_media")),
            "date_source": "browser",
        })
    return posts, warnings


def _paste_posts(text: str) -> tuple[list[dict], int]:
    posts, invalid = [], 0
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        url, _, body = line.partition("\t")
        status_id = status_from_url(url)
        if not status_id:
            invalid += 1
            continue
        posts.append({
            "status_id": status_id,
            "url": url.strip(),
            "created_at": None,
            "text": body.strip(),
            "conversation_id": status_id,
            "is_reply": False,
            "is_quote": False,
            "is_retweet": False,
            "links": [],
            "has_video": False,
            "has_media": False,
            "date_source": "snowflake",
        })
    return posts, invalid


def _int(value) -> int:
    try:
        return int(str(value or "0").replace(",", "").strip() or 0)
    except ValueError:
        return 0


def _urls_in(text: str) -> list[str]:
    urls = [match.group().rstrip(".,;:!?)") for match in URL_IN_TEXT_RE.finditer(text)]
    return [url for url in urls if "pic.twitter.com/" not in url]


def load_thread_links(path: Path, resolver=None) -> dict[str, dict]:
    """Links and reply flags read on post pages (browse thread check), keyed by status ID.

    A t.co link is expanded with the resolver when one is given. Several entries for one ID are merged.
    """
    payload = load_json(path)
    if not isinstance(payload, dict) or payload.get("schema") != THREAD_SCHEMA:
        raise ConfigError(f"{path.name} is not a {THREAD_SCHEMA} file")
    out: dict[str, dict] = {}
    for item in payload.get("posts") or []:
        sid = str(item.get("status_id") or "").strip()
        if not sid.isdigit():
            continue
        entry = out.setdefault(sid, {"links": [], "conversation_id": None, "is_reply": None})
        for url in item.get("links") or []:
            if resolver and "//t.co/" in url:
                url = resolver(url) or url
            if url:
                entry["links"].append(url)
        entry["conversation_id"] = entry["conversation_id"] or (str(item.get("conversation_id") or "") or None)
        if item.get("is_reply") is not None:
            entry["is_reply"] = bool(item["is_reply"])
    return out


def _csv_posts(text: str, thread: dict[str, dict]) -> list[dict]:
    """Rows of the X Analytics posts CSV. Replies and retweets are told apart from the text; links come from thread.

    Each row stays its own post. Thread pages give links per post, and grouping by conversation would fold a
    whole self-thread into one portal entry, while the portal records each post in a series separately.
    """
    reader = csv.DictReader(io.StringIO(text, newline=""))
    missing = [column for column in CSV_COLUMNS if column not in (reader.fieldnames or [])]
    if missing:
        raise ConfigError("the CSV has no " + ", ".join(missing) + " column. Export the posts table from X Analytics.")
    posts = []
    for row in reader:
        sid = (row.get("Post id") or "").strip()
        body = row.get("Post text") or ""
        extra = thread.get(sid, {})
        is_reply = extra.get("is_reply")
        posts.append({
            "status_id": sid,
            "url": (row.get("Post Link") or "").strip() or None,
            "created_at": None,
            "text": body,
            "is_reply": body.lstrip().startswith("@") or bool(is_reply),
            "is_quote": False,
            "is_retweet": body.startswith("RT @"),
            "links": [*_urls_in(body), *extra.get("links", [])],
            "has_video": _int(row.get("Video views")) > 0,
            "has_media": _int(row.get("Media views")) > 0 or _int(row.get("Video views")) > 0,
        })
    return posts


def normalize(mode: str, raw_posts: list[dict], profile: dict, denylist, start: date, end: date,
              warnings: list[str] | None = None, invalid: int = 0) -> dict:
    handle = (profile["x"].get("handle") or "").strip().lstrip("@").lower()
    user_id = str(profile["x"].get("user_id") or "")
    markers = [m.lower() for m in profile["x"]["sponsored_markers"] if m]
    aliases = profile["url_aliases"]
    excluded: Counter = Counter({"invalid": invalid})
    counts: Counter = Counter()
    out_warnings = list(warnings or [])
    seen: set[str] = set()
    posts: list[dict] = []

    for raw in raw_posts:
        sid = str(raw.get("status_id") or "").strip()
        if not sid.isdigit():
            excluded["invalid"] += 1
            continue
        if sid in seen:
            excluded["duplicate"] += 1
            continue
        seen.add(sid)

        created_text = raw.get("created_at")
        if created_text:
            created = parse_timestamp(created_text)
            date_source = raw.get("date_source") or mode
            if abs((created - snowflake_time(sid)).total_seconds()) > 86400:
                counts["date_mismatch_vs_status_id"] += 1
        else:
            created = snowflake_time(sid)
            date_source = "snowflake"
        if not (start <= created.date() <= end):
            excluded["outside_window"] += 1
            continue

        text = raw.get("text") or ""
        if raw.get("is_retweet") or text.startswith("RT @"):
            excluded["retweet"] += 1
            continue
        author = (raw.get("author_handle") or "").strip().lstrip("@").lower()
        if handle and author and author != handle:
            excluded["not_author"] += 1
            continue
        if user_id and raw.get("author_id") and str(raw["author_id"]) != user_id:
            excluded["not_author"] += 1
            continue

        links = unique(canonical_url(u) for u in raw.get("links") or [] if u)
        if denylist.check("x_post", text, *links):
            excluded["denylist"] += 1
            continue
        keys = unique(key_for_url(u, aliases) for u in links)
        counts["unexpanded_short_links"] += sum(1 for u in links if "//t.co/" in u)

        is_reply = bool(raw.get("is_reply"))
        has_link = bool(keys)
        noise = None
        if is_reply and not has_link:
            noise = "reply_without_link"
        elif raw.get("is_quote") and not has_link and not raw.get("has_media"):
            noise = "quote_without_receipt"
        elif is_reply and len(text) < SHORT_REPLY_CHARS and not raw.get("has_media") and all(k.startswith("x:") for k in keys):
            noise = "short_reply"

        conversation = str(raw.get("conversation_id") or sid)
        url = canonical_url(raw["url"]) if raw.get("url") else f"https://x.com/{handle or 'i'}/status/{sid}"
        posts.append({
            "key": f"x:{sid}",
            "status_id": sid,
            "url": url,
            "created_at": created.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "date_source": date_source,
            "conversation_id": conversation,
            "thread_key": f"x-thread:{conversation}",
            "is_reply": is_reply,
            "has_video": bool(raw.get("has_video")),
            "has_media": bool(raw.get("has_media")),
            "text": text,
            "links": links,
            "link_keys": keys,
            "noise": noise is not None,
            "noise_reason": noise,
            "sponsored": any(m in text.lower() for m in markers),
        })

    posts.sort(key=lambda p: (p["created_at"], p["status_id"]))
    threads: dict[str, dict] = {}
    for post in posts:
        thread = threads.setdefault(post["thread_key"], {
            "key": post["thread_key"],
            "conversation_id": post["conversation_id"],
            "root": post["key"],
            "post_keys": [],
            "link_keys": [],
        })
        thread["post_keys"].append(post["key"])
        if not post["noise"]:
            thread["link_keys"].extend(post["link_keys"])
    for thread in threads.values():
        thread["link_keys"] = unique(thread["link_keys"])

    return {
        "schema": SCHEMA,
        "mode": mode,
        "generated_at": utc_now_iso(),
        "handle": handle or None,
        "window": {"start": start.isoformat(), "end": end.isoformat()},
        "posts": posts,
        "threads": list(threads.values()),
        "excluded": dict(excluded),
        "counts": {
            "posts_kept": len(posts),
            "noise": sum(1 for p in posts if p["noise"]),
            "sponsored": sum(1 for p in posts if p["sponsored"]),
            "with_links": sum(1 for p in posts if p["link_keys"]),
            **dict(counts),
        },
        "warnings": out_warnings,
    }


def load_input(mode: str, path: Path, thread: dict[str, dict] | None = None) -> tuple[list[dict], list[str], int]:
    if mode == "paste":
        posts, invalid = _paste_posts(path.read_text(encoding="utf-8"))
        return posts, [], invalid
    if mode == "csv":
        return _csv_posts(path.read_text(encoding="utf-8-sig"), thread or {}), [], 0
    payload = load_json(path)
    if mode == "api":
        return _api_posts(payload), [], 0
    posts, warnings = _browser_posts(payload)
    return posts, warnings, 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Normalize X posts (api, browser, csv, or paste) into x_scan.json.")
    parser.add_argument("--state-dir", required=True)
    parser.add_argument("--mode", choices=MODES, default="browser")
    parser.add_argument("--input", required=True)
    window = parser.add_mutually_exclusive_group(required=True)
    window.add_argument("--month", help="YYYY-MM")
    window.add_argument("--start", help="YYYY-MM-DD (use with --end)")
    parser.add_argument("--end", help="YYYY-MM-DD (use with --start)")
    parser.add_argument("--thread-links", help="x-thread-links.json from the browse thread check (csv mode only)")
    parser.add_argument("--resolve-short-links", action="store_true", help="expand t.co links in --thread-links")
    parser.add_argument("--out", required=True)
    args = parser.parse_args(argv)
    try:
        if args.month:
            start, end = month_window(args.month)
        else:
            if not args.end:
                raise ConfigError("--start needs --end")
            start, end = date.fromisoformat(args.start), date.fromisoformat(args.end)
        profile = load_profile(args.state_dir)
        thread = None
        if args.thread_links:
            if args.mode != "csv":
                raise ConfigError("--thread-links only applies to --mode csv")
            thread = load_thread_links(Path(args.thread_links), resolve_short_url if args.resolve_short_links else None)
        raw_posts, warnings, invalid = load_input(args.mode, Path(args.input), thread)
        result = normalize(args.mode, raw_posts, profile, state_denylist(args.state_dir), start, end, warnings, invalid)
    except (ConfigError, ValueError, OSError) as exc:
        print(f"scan_x: {exc}", file=sys.stderr)
        return 2
    write_json(args.out, result)
    print(json.dumps({"mode": result["mode"], "excluded": result["excluded"], "counts": result["counts"],
                      "warnings": result["warnings"]}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
