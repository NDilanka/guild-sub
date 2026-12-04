"""Shared helpers for guild-sub: canonical keys, denylist, profile, and JSONL I/O.

Standard library only. Member values come from the profile and denylist in the member's
state directory. Nothing in this file names a person, repo, or handle.
"""

from __future__ import annotations

import calendar
import copy
import hashlib
import json
import os
import re
import tempfile
import urllib.request
from collections import Counter
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

SKILL_DIR = Path(__file__).resolve().parent.parent
DEFAULT_DENYLIST = SKILL_DIR / "rules" / "denylist.default.txt"
SNOWFLAKE_EPOCH_MS = 1288834974657
X_HOSTS = {"x.com", "twitter.com", "mobile.twitter.com"}
X_STATUS_RE = re.compile(r"^/(?:[A-Za-z0-9_]+|i/web)/status(?:es)?/(\d+)")
SLACK_ARCHIVE_RE = re.compile(r"^/archives/([A-Za-z0-9]+)/(p\d+)")
FACTORY_TRAILER_RE = re.compile(r"(?im)^co-authored-by:\s*factory-droid\[bot\]")
DROID_TEXT_RE = re.compile(r"\bdroid\b|factory droid|@factoryai|factory-droid", re.I)

# Points per portal contribution type (rules/portal-schema.md).
PORTAL_POINTS = {
    "project_public": 5,
    "video": 3,
    "blog": 3,
    "project_private": 3,
    "text_post": 1,
    "bug_report": 2,
    "product_feedback": 1,
    "event_online": 2,
    "event_volunteer": 2,
    "event_inperson": 4,
    "referral_accepted": 5,
    "event_cohost": 10,
}
# Types the monthly flow may draft. Bug reports and feedback are tracked from #ext-guild.
DRAFTABLE_TYPES = ("project_public", "video", "blog", "project_private", "text_post")
TRACKED_ELSEWHERE_TYPES = ("bug_report", "product_feedback")

PROFILE_DEFAULTS = {
    "member": "",
    "github": {
        "login": "",
        "author_aliases": [],
        "exclude_repo_prefixes": [],
        "include_forks": False,
        "include_forks_with_owner_droid_commits": True,
        "max_commits_per_repo": 1200,
    },
    "x": {
        "handle": "",
        "user_id": "",
        "droid_terms": ["droid", "@factoryai", "@droid", "factory-droid"],
        "weak_terms": ["factory"],
        "sponsored_markers": [],
    },
    "guild_tag": "@FactoryAI",
    "url_aliases": {},
    "repo_overrides": {},
    "credit_overrides": {},
    "money_rules": [],
    "sponsor_rules": [],
    "voice": {"max_emoji": 0},
}


class ConfigError(ValueError):
    """A member file is missing or invalid. Messages name the file, never its contents."""


class DenylistError(ConfigError):
    pass


# ---------------------------------------------------------------- time helpers

def month_window(month: str) -> tuple[date, date]:
    """Return the first and last day of a YYYY-MM month."""
    try:
        year_text, month_text = month.split("-")
        year, mon = int(year_text), int(month_text)
        last = calendar.monthrange(year, mon)[1]
    except ValueError as exc:
        raise ConfigError(f"month must look like YYYY-MM, got {month!r}") from exc
    return date(year, mon, 1), date(year, mon, last)


def parse_timestamp(text: str) -> datetime:
    """Parse an ISO 8601 timestamp such as 2026-10-16T08:41:21.511Z into aware UTC."""
    value = text.strip().replace("Z", "+00:00")
    moment = datetime.fromisoformat(value)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def snowflake_time(status_id: str) -> datetime:
    """Post time encoded in an X status ID (no network call needed)."""
    millis = (int(status_id) >> 22) + SNOWFLAKE_EPOCH_MS
    return datetime.fromtimestamp(millis / 1000, tz=timezone.utc)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------- URLs and keys

def _host(netloc: str) -> str:
    host = netloc.lower().rsplit("@", 1)[-1].split(":")[0]
    return host[4:] if host.startswith("www.") else host


def canonical_url(url: str) -> str:
    """Lowercase scheme and host, map twitter.com to x.com, drop query, fragment, slash, and .git."""
    parts = urlsplit(url.strip())
    host = _host(parts.netloc)
    if host in X_HOSTS:
        host = "x.com"
    path = parts.path.rstrip("/")
    if path.endswith(".git"):
        path = path[:-4]
    return f"{(parts.scheme or 'https').lower()}://{host}{path}"


def status_from_url(url: str) -> str | None:
    parts = urlsplit(url.strip())
    if _host(parts.netloc) not in X_HOSTS:
        return None
    match = X_STATUS_RE.match(parts.path)
    return match.group(1) if match else None


def key_for_url(url: str | None, aliases: dict | None = None, expanded: str | None = None) -> str | None:
    """Canonical dedupe key for one link.

    expanded is the resolved target of a short link such as t.co. Aliases map url keys to
    canonical keys, for example a project site to its repo.
    """
    if not url or not url.strip():
        return None
    target = urlsplit((expanded or url).strip())
    host = _host(target.netloc)
    path = target.path or ""
    if host in X_HOSTS:
        match = X_STATUS_RE.match(path)
        if match:
            return f"x:{match.group(1)}"
    elif host == "github.com":
        segs = [s for s in path.split("/") if s]
        if len(segs) >= 2:
            name = segs[1][:-4] if segs[1].endswith(".git") else segs[1]
            repo = f"{segs[0]}/{name}".lower()
            if len(segs) >= 4 and segs[2] == "pull" and segs[3].isdigit():
                return f"gh-pr:{repo}#{segs[3]}"
            if len(segs) >= 4 and segs[2] == "commit":
                return f"gh-commit:{repo}@{segs[3].lower()}"
            if len(segs) >= 5 and segs[2] == "releases" and segs[3] == "tag":
                return f"gh-release:{repo}@{segs[4]}"
            return f"gh:{repo}"
    elif host.endswith("slack.com"):
        match = SLACK_ARCHIVE_RE.match(path)
        if match:
            return f"slack:{match.group(1)}/{match.group(2)}"
    key = f"url:{host}{path.rstrip('/')}".lower()
    if key.endswith(".git"):
        key = key[:-4]
    if aliases and key in aliases:
        return aliases[key]
    return key


def sha256_key(path: str | os.PathLike) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return f"sha256:{digest.hexdigest()}"


def resolve_short_url(url: str, timeout: float = 8.0) -> str | None:
    """Follow redirects with a HEAD request. Returns the final URL, or None if it fails."""
    try:
        request = urllib.request.Request(url, method="HEAD", headers={"User-Agent": "guild-sub/1"})
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.geturl()
    except Exception:  # network failures are expected offline; the caller keeps the short key
        return None


def unique(items):
    seen, out = set(), []
    for item in items:
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out


# ---------------------------------------------------------------- text helpers

def term_pattern(terms) -> re.Pattern | None:
    alts = "|".join(re.escape(t) for t in terms if t)
    if not alts:
        return None
    return re.compile(rf"(?<![A-Za-z0-9])(?:{alts})(?![A-Za-z0-9])", re.I)


def numbers_in(text: str) -> set[int]:
    return {int(match.replace(",", "")) for match in re.findall(r"\d[\d,]*\d|\d", text or "")}


def first_sentence(text: str, limit: int) -> str:
    """First sentence of a text, cut at a word boundary to at most limit characters."""
    line = " ".join((text or "").split())
    cut = re.split(r"(?<=[.!?])\s", line, maxsplit=1)[0].rstrip(".")
    if len(cut) <= limit:
        return cut
    return cut[:limit].rsplit(" ", 1)[0].rstrip(" ,;")


SCRUB_PATTERNS = [
    ("local_drive_path", re.compile(r"\b[A-Za-z]:\\\S+")),
    ("home_directory_path", re.compile(r"/(?:Users|home)/[A-Za-z0-9._-]+/")),
    ("uuid", re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")),
    ("email_address", re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")),
    ("secret_token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|xox[abprs]-[A-Za-z0-9-]{10,}|sk-[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16})\b")),
    ("private_ip", re.compile(r"\b(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}|192\.168\.\d{1,3}\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3})\b")),
]


def scrub_findings(text: str) -> list[str]:
    """Labels of private-looking strings in text. Never returns the matched text."""
    return [label for label, pattern in SCRUB_PATTERNS if pattern.search(text or "")]


# ---------------------------------------------------------------- denylist

def load_pattern_file(path: Path) -> list[re.Pattern]:
    """Compile one pattern per line. Blank lines and # comments are skipped. Errors name the line only."""
    if not Path(path).exists():
        return []
    patterns = []
    for lineno, raw in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        body = re.split(r"\s+#", line, maxsplit=1)[0].strip()
        try:
            patterns.append(re.compile(body, re.I | re.M))
        except re.error as exc:
            raise DenylistError(f"{path}:{lineno}: invalid pattern (contents not shown): {exc.msg}") from exc
    return patterns


class Denylist:
    """Private exclusion patterns.

    Checks return booleans and count hits per category. Matched text is never stored
    or printed, so the counts are the only record.
    """

    def __init__(self, patterns=()):
        self._patterns = list(patterns)
        self.counts: Counter = Counter()

    @classmethod
    def from_files(cls, *paths) -> "Denylist":
        patterns: list[re.Pattern] = []
        for path in paths:
            patterns.extend(load_pattern_file(Path(path)))
        return cls(patterns)

    def __len__(self) -> int:
        return len(self._patterns)

    def hits(self, *texts) -> bool:
        for text in texts:
            if not text:
                continue
            if any(pattern.search(text) for pattern in self._patterns):
                return True
        return False

    def check(self, category: str, *texts) -> bool:
        """True if any text matches. A match increments counts[category]."""
        if self.hits(*texts):
            self.counts[category] += 1
            return True
        return False


# ---------------------------------------------------------------- profile

def _merge(defaults: dict, override: dict) -> dict:
    out = copy.deepcopy(defaults)
    for name, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(name), dict):
            out[name] = _merge(out[name], value)
        else:
            out[name] = value
    return out


def load_profile(state_dir: str | os.PathLike) -> dict:
    path = Path(state_dir) / "profile.json"
    if not path.exists():
        raise ConfigError(f"missing {path}: copy templates/profile.example.json there and fill it in")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ConfigError(f"{path} is not valid JSON (line {exc.lineno})") from exc
    profile = _merge(PROFILE_DEFAULTS, raw)
    gh = profile["github"]
    gh["login"] = str(gh.get("login") or "").strip()
    if not gh["login"]:
        raise ConfigError("profile.json needs github.login")
    gh["author_aliases"] = unique([a.lower() for a in [gh["login"], *gh["author_aliases"]]])
    gh["exclude_repo_prefixes"] = [p.lower() for p in gh["exclude_repo_prefixes"]]
    profile["url_aliases"] = {k.lower(): v.lower() for k, v in profile["url_aliases"].items()}
    profile["repo_overrides"] = {k.lower(): v for k, v in profile["repo_overrides"].items()}
    profile["credit_overrides"] = {k.lower(): v for k, v in profile["credit_overrides"].items()}
    return profile


def state_denylist(state_dir: str | os.PathLike) -> Denylist:
    """Skill default patterns plus the member's own denylist.txt."""
    return Denylist.from_files(DEFAULT_DENYLIST, Path(state_dir) / "denylist.txt")


# ---------------------------------------------------------------- JSON and JSONL I/O

def write_text_atomic(path: str | os.PathLike, text: str) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=target.name, suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)
    os.replace(tmp, target)


def write_json(path: str | os.PathLike, data) -> None:
    write_text_atomic(path, json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n")


def load_json(path: str | os.PathLike):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ConfigError(f"{path} is not valid JSON (line {exc.lineno})") from exc


def read_jsonl(path: str | os.PathLike) -> list[dict]:
    target = Path(path)
    if not target.exists():
        return []
    rows = []
    for lineno, line in enumerate(target.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError as exc:
            raise ConfigError(f"{target}:{lineno}: invalid JSON line") from exc
    return rows


def write_jsonl(path: str | os.PathLike, rows: list[dict]) -> None:
    body = "".join(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n" for row in rows)
    write_text_atomic(path, body)
