"""Stage 2 (GitHub): scan the member's public repos for Droid signals in a date window.

Uses the gh CLI with GET requests only. The denylist, fork, and fixture-prefix filters run
before any repo is inspected. A denylisted repo is never read. A fork is read only for its owner-authored Droid commits in the window. Denylisted commits are still counted, but their text
is never written out. Pull requests, releases, and READMEs that match are dropped and only counted.

Usage:
  python scan_github.py --state-dir <member state dir> --month 2026-11 --out <file.json>
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections import Counter
from datetime import date
from pathlib import Path
from urllib.parse import quote

from common import (
    FACTORY_TRAILER_RE,
    DROID_TEXT_RE,
    ConfigError,
    Denylist,
    load_profile,
    month_window,
    parse_timestamp,
    state_denylist,
    utc_now_iso,
    write_json,
)

SCHEMA = "guild-sub.github-scan.v1"
REPO_FIELDS = "name,nameWithOwner,isFork,isArchived,defaultBranchRef,pushedAt,description,url,parent"
PER_PAGE = 100
MAX_EVIDENCE = 50
BOT_LOGIN = "factory-droid[bot]"


class GhError(RuntimeError):
    pass


class GhClient:
    """Read-only wrapper over the gh CLI. Every request is a GET."""

    def __init__(self, gh_bin: str = "gh"):
        self.gh_bin = gh_bin

    def _run(self, args: list[str]) -> subprocess.CompletedProcess:
        try:
            return subprocess.run(
                [self.gh_bin, *args],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=180,
            )
        except FileNotFoundError as exc:
            raise GhError("gh CLI not found on PATH") from exc

    def api(self, path: str, accept: str | None = None):
        """Return (status, data). A 404 returns (404, None). Other failures raise GhError."""
        args = ["api", "--method", "GET", path]
        if accept:
            args += ["-H", f"Accept: {accept}"]
        proc = self._run(args)
        if proc.returncode != 0:
            if "HTTP 404" in (proc.stderr or ""):
                return 404, None
            raise GhError(f"gh api request failed for {path.split('?')[0]} (exit {proc.returncode})")
        if accept:
            return 200, proc.stdout
        return 200, json.loads(proc.stdout or "null")

    def list_repos(self, login: str) -> list[dict]:
        proc = self._run(["repo", "list", login, "--visibility", "public", "--limit", "1000", "--json", REPO_FIELDS])
        if proc.returncode != 0:
            raise GhError(f"gh repo list failed (exit {proc.returncode})")
        return json.loads(proc.stdout or "[]")


def _in_window(day_text: str | None, start: date, end: date) -> bool:
    if not day_text:
        return False
    day = parse_timestamp(day_text).date()
    return start <= day <= end


def _parent_repo(repo: dict) -> str | None:
    """Upstream repo of a fork, from gh metadata, as owner/name."""
    parent = repo.get("parent") or {}
    owner = (parent.get("owner") or {}).get("login")
    name = parent.get("name")
    return f"{owner}/{name}" if owner and name else None


def _inspect_repo(client, owner, name, branch, cfg, denylist, start, end, denied, max_commits, commits_only=False):
    base = f"repos/{owner}/{name}"
    author_names = set(cfg["author_aliases"])
    start_iso = f"{start.isoformat()}T00:00:00Z"
    end_iso = f"{end.isoformat()}T23:59:59Z"

    commits: list[dict] = []
    truncated = False
    page = 1
    while True:
        query = (
            f"{base}/commits?sha={quote(branch, safe='')}&since={start_iso}&until={end_iso}"
            f"&per_page={PER_PAGE}&page={page}"
        )
        _, data = client.api(query)
        batch = data or []
        commits.extend(batch)
        if len(batch) < PER_PAGE:
            break
        if len(commits) >= max_commits:
            truncated = True
            break
        page += 1
    commits = commits[:max_commits]

    owner_trailer = bot_commits = other_trailer = 0
    evidence_commits: list[dict] = []
    kept_commits = 0
    for item in commits:
        commit = item.get("commit") or {}
        message = commit.get("message") or ""
        matched = denylist.check("commit", message)
        if matched:
            denied["commit"] += 1
        kept_commits += 1
        login = ((item.get("author") or {}).get("login") or "").lower()
        author_name = ((commit.get("author") or {}).get("name") or "").lower()
        trailer = bool(FACTORY_TRAILER_RE.search(message))
        bot = login == BOT_LOGIN
        owned = login in author_names or author_name in author_names
        if owned and trailer:
            owner_trailer += 1
        elif trailer and not bot:
            other_trailer += 1
        if bot and not commits_only:
            bot_commits += 1
        if (owned and trailer) or (bot and not commits_only):
            if not matched and len(evidence_commits) < MAX_EVIDENCE:
                evidence_commits.append({
                    "sha": item.get("sha", ""),
                    "date": ((commit.get("author") or {}).get("date") or "")[:10],
                    "subject": message.splitlines()[0][:120] if message else "",
                    "by": "bot" if bot else "owner",
                })
    last_sha = commits[0].get("sha") if commits else None
    if commits_only:
        return {
            "owner_trailer_commits": owner_trailer,
            "bot_commits": 0,
            "other_trailer_commits": 0,
            "factory_dir": False,
            "pr_trailer": 0,
            "releases_in_window": 0,
            "readme_mentions_droid": False,
            "commits_in_window": kept_commits,
            "commits_truncated": truncated,
            "last_commit_sha": last_sha,
            "evidence": {"commits": evidence_commits, "pull_requests": [], "releases": []},
        }

    status, _ = client.api(f"{base}/contents/.factory")
    factory_dir = status == 200

    pr_items: list[dict] = []
    pr_trailer = 0
    _, prs = client.api(f"{base}/pulls?state=all&sort=updated&direction=desc&per_page={PER_PAGE}")
    for pr in prs or []:
        title = pr.get("title") or ""
        body = pr.get("body") or ""
        if denylist.check("pull_request", title, body):
            denied["pull_request"] += 1
            continue
        if not (_in_window(pr.get("created_at"), start, end) or _in_window(pr.get("merged_at"), start, end)):
            continue
        has_trailer = bool(FACTORY_TRAILER_RE.search(body))
        if not has_trailer and not DROID_TEXT_RE.search(f"{title} {body}"):
            continue
        if has_trailer:
            pr_trailer += 1
        pr_items.append({
            "key": f"gh-pr:{owner}/{name}#{pr.get('number')}".lower(),
            "number": pr.get("number"),
            "title": title[:120],
            "merged": bool(pr.get("merged_at")),
            "trailer": has_trailer,
            "url": pr.get("html_url"),
        })

    release_items: list[dict] = []
    _, releases = client.api(f"{base}/releases?per_page=30")
    for rel in releases or []:
        published = rel.get("published_at") or rel.get("created_at")
        if not _in_window(published, start, end):
            continue
        name_text = rel.get("name") or ""
        body = rel.get("body") or ""
        if denylist.check("release", name_text, body):
            denied["release"] += 1
            continue
        tag = rel.get("tag_name") or ""
        release_items.append({
            "key": f"gh-release:{owner}/{name}@{tag}".lower(),
            "tag": tag,
            "name": name_text[:120],
            "published_at": published[:10],
            "droid_text": bool(DROID_TEXT_RE.search(f"{name_text} {body}")),
        })

    readme_hit = False
    if kept_commits:
        try:
            _, readme = client.api(f"{base}/readme", accept="application/vnd.github.raw")
        except GhError:
            readme = None
        if readme and not denylist.check("readme", readme):
            readme_hit = bool(re.search(r"\bdroid\b|factory droid|@factoryai", readme, re.I))

    return {
        "owner_trailer_commits": owner_trailer,
        "bot_commits": bot_commits,
        "other_trailer_commits": other_trailer,
        "factory_dir": factory_dir,
        "pr_trailer": pr_trailer,
        "releases_in_window": len(release_items),
        "readme_mentions_droid": readme_hit,
        "commits_in_window": kept_commits,
        "commits_truncated": truncated,
        "last_commit_sha": last_sha,
        "evidence": {
            "commits": evidence_commits,
            "pull_requests": pr_items,
            "releases": release_items,
        },
    }


def scan(client, profile: dict, denylist: Denylist, start: date, end: date) -> dict:
    cfg = profile["github"]
    owner = cfg["login"]
    prefixes = tuple(cfg["exclude_repo_prefixes"])
    excluded: Counter = Counter()
    denied: Counter = Counter()
    repos_out: list[dict] = []
    inspected = 0
    no_signal = 0

    listed = client.list_repos(owner)
    for repo in listed:
        name = repo.get("name") or ""
        full = repo.get("nameWithOwner") or f"{owner}/{name}"
        description = repo.get("description") or ""
        if denylist.check("repo", name, full, description):
            excluded["denylist_repo"] += 1
            continue
        fork_scan = bool(repo.get("isFork")) and not cfg["include_forks"]
        if fork_scan and not cfg["include_forks_with_owner_droid_commits"]:
            excluded["fork"] += 1
            continue
        if prefixes and name.lower().startswith(prefixes):
            excluded["fixture_prefix"] += 1
            continue
        branch = (repo.get("defaultBranchRef") or {}).get("name")
        if not branch:
            excluded["no_default_branch"] += 1
            continue

        inspected += 1
        signals = _inspect_repo(
            client, owner, name, branch, cfg, denylist, start, end, denied, cfg["max_commits_per_repo"],
            commits_only=fork_scan,
        )
        has_signal = bool(
            signals["owner_trailer_commits"]
            or signals["bot_commits"]
            or signals["factory_dir"]
            or signals["pr_trailer"]
            or signals["readme_mentions_droid"]
            or signals["releases_in_window"]
        )
        if not has_signal:
            if fork_scan:
                excluded["fork"] += 1
            else:
                no_signal += 1
            continue
        repos_out.append({
            "key": f"gh:{owner}/{name}".lower(),
            "name": name,
            "url": repo.get("url") or f"https://github.com/{owner}/{name}",
            "default_branch": branch,
            "description": description,
            "pushed_at": repo.get("pushedAt"),
            "is_fork": bool(repo.get("isFork")),
            "parent_repo": _parent_repo(repo),
            **signals,
        })

    return {
        "schema": SCHEMA,
        "generated_at": utc_now_iso(),
        "owner": owner,
        "window": {"start": start.isoformat(), "end": end.isoformat()},
        "repos_listed": len(listed),
        "repos_inspected": inspected,
        "repos_without_signal": no_signal,
        "excluded": dict(excluded),
        "denylist_matched": dict(denied),
        "limits": {
            "default_branch_only": True,
            "max_commits_per_repo": cfg["max_commits_per_repo"],
            "pull_requests": f"{PER_PAGE} most recently updated per repo",
            "releases": "30 most recent per repo",
        },
        "repos": repos_out,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Scan public GitHub repos for Droid signals (read-only).")
    parser.add_argument("--state-dir", required=True)
    window = parser.add_mutually_exclusive_group(required=True)
    window.add_argument("--month", help="YYYY-MM")
    window.add_argument("--start", help="YYYY-MM-DD (use with --end)")
    parser.add_argument("--end", help="YYYY-MM-DD (use with --start)")
    parser.add_argument("--out", required=True)
    parser.add_argument("--gh", default="gh", help="path to the gh CLI")
    args = parser.parse_args(argv)
    try:
        if args.month:
            start, end = month_window(args.month)
        else:
            if not args.end:
                raise ConfigError("--start needs --end")
            start, end = date.fromisoformat(args.start), date.fromisoformat(args.end)
        profile = load_profile(args.state_dir)
        result = scan(GhClient(args.gh), profile, state_denylist(args.state_dir), start, end)
    except (ConfigError, GhError, ValueError, OSError) as exc:
        print(f"scan_github: {exc}", file=sys.stderr)
        return 2
    write_json(args.out, result)
    summary = {k: result[k] for k in ("repos_listed", "repos_inspected", "repos_without_signal", "excluded", "denylist_matched")}
    summary["repos_with_signal"] = len(result["repos"])
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
