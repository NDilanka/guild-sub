"""Stage 6 review cockpit: one self-contained HTML file for the member's monthly drafts.

The file carries its data, the Factory lockup in both themes, and all of its code, so it opens offline
with no network request. Edits stay in the browser until the member approves them. Approval posts
to review_server.py when the page is served from 127.0.0.1, or downloads approved-YYYY-MM.json.

Usage:
  python render_review_html.py --state-dir <member state dir> --month YYYY-MM \
      [--candidates <candidates.json> | --drafts <drafts.json>] [--out <file.html>]

Default input is drafts/YYYY-MM.json, written by run_monthly.py. Default output is
drafts/YYYY-MM-review.html.
"""

from __future__ import annotations

import argparse
import html
import json
import re
import sys
from pathlib import Path

import draft_batch
from common import SKILL_DIR, ConfigError, load_json, load_profile, state_denylist, write_text_atomic

ASSETS = SKILL_DIR / "assets"
TEMPLATE = SKILL_DIR / "templates" / "review_cockpit.html"
MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
TOKEN_RE = re.compile(r"__[A-Z_]+__")
BRAND_TOKENS = {
    "__LOCKUP_WHITE__": "factory-lockup-white.svg",
    "__LOCKUP_BLACK__": "factory-lockup-black.svg",
}
SCRIPT_ESCAPES = (("<", "\\u003c"), (">", "\\u003e"), ("&", "\\u0026"), ("\u2028", "\\u2028"), ("\u2029", "\\u2029"))


def brand_svg(name: str) -> str:
    text = (ASSETS / name).read_text(encoding="utf-8").strip()
    text = re.sub(r"^<\?xml[^>]*\?>\s*", "", text)
    if not text.startswith("<svg"):
        raise ConfigError(f"brand asset {name} is not an inline SVG")
    return text


def script_json(data: dict) -> str:
    """JSON that cannot close its script tag. The page reads it back with JSON.parse."""
    text = json.dumps(data, ensure_ascii=False)
    for char, escape in SCRIPT_ESCAPES:
        text = text.replace(char, escape)
    return text


def check_review(review) -> None:
    if not isinstance(review, dict) or review.get("schema") != draft_batch.REVIEW_SCHEMA:
        raise ConfigError(f"review data must have schema {draft_batch.REVIEW_SCHEMA}")
    if not MONTH_RE.match(str(review.get("month", ""))):
        raise ConfigError("review data has no valid month")
    for key in ("entries", "held", "skipped", "lint_rules", "portal_types"):
        if key not in review:
            raise ConfigError(f"review data is missing {key}")


def build_html(review: dict, approved_path: str) -> str:
    check_review(review)
    template = TEMPLATE.read_text(encoding="utf-8")
    values = {token: brand_svg(name) for token, name in BRAND_TOKENS.items()}
    values["__MONTH__"] = html.escape(review["month"])
    values["__DATA_JSON__"] = script_json({**review, "approved_path": approved_path})
    missing = sorted(token for token in values if token not in template)
    if missing:
        raise ConfigError(f"review template is missing {', '.join(missing)}")
    return TOKEN_RE.sub(lambda match: values.get(match.group(0), match.group(0)), template)


def render(review: dict, out_path: str | Path, state_dir: str | Path | None = None) -> Path:
    check_review(review)
    name = f"approved-{review['month']}.json"
    approved = str(Path(state_dir) / "drafts" / name) if state_dir else name
    write_text_atomic(out_path, build_html(review, approved))
    return Path(out_path)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Render the monthly review cockpit HTML.")
    parser.add_argument("--state-dir", required=True)
    parser.add_argument("--month", required=True, help="YYYY-MM")
    parser.add_argument("--candidates", help="candidates JSON; the review is built from it")
    parser.add_argument("--drafts", help="drafts JSON from draft_batch.py (default drafts/YYYY-MM.json)")
    parser.add_argument("--out", help="output HTML (default drafts/YYYY-MM-review.html)")
    args = parser.parse_args(argv)
    try:
        if not MONTH_RE.match(args.month):
            raise ConfigError("--month must look like YYYY-MM")
        state = Path(args.state_dir)
        if args.candidates:
            profile = load_profile(state)
            review = draft_batch.build_drafts(load_json(args.candidates), profile, state_denylist(state))["review"]
        else:
            review = load_json(args.drafts or state / "drafts" / f"{args.month}.json")
        if not isinstance(review, dict) or review.get("month") != args.month:
            raise ConfigError(f"review data is not for {args.month}")
        out = render(review, args.out or state / "drafts" / f"{args.month}-review.html", state_dir=state)
    except (ConfigError, ValueError, OSError) as exc:
        print(f"render_review_html: {exc}", file=sys.stderr)
        return 2
    print(json.dumps({"ok": True, "html": str(out), "entries": len(review["entries"]),
                      "held": len(review["held"]), "skipped": len(review["skipped"])}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
