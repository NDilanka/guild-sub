"""Local review server for the Stage 6 cockpit. It binds to 127.0.0.1 only and stops after one approval.

Usage:
  python review_server.py --state-dir <member state dir> --month YYYY-MM [--html <file>] [--port 0] [--no-open]
  python review_server.py --state-dir <member state dir> --month YYYY-MM --check-file <approved.json>

Each launch makes a random token. The page receives it from the server, and POST /api/approve needs it
in the X-GuildSub-Token header. A valid approval is checked against the member's denylist and the private
text patterns, written atomically to drafts/approved-YYYY-MM.json, printed as one JSON line on stdout, and
then the server stops. Exit codes: 0 approved (or check passed), 1 stopped without approval, 2 bad input.
"""

from __future__ import annotations

import argparse
import hmac
import json
import re
import secrets
import socketserver
import sys
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

import draft_batch
from common import DRAFTABLE_TYPES, ConfigError, Denylist, load_json, scrub_findings, state_denylist, utc_now_iso, write_json

APPROVED_SCHEMA = "guild-sub.approved.v1"
SUBMIT_MODES = ("dry_run", "submit_now")
ID_RE = re.compile(r"^[A-Z]{1,2}-\d{1,4}$")
MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
MAX_BODY = 2_000_000


def check_approved(payload, month: str, denylist: Denylist | None = None) -> dict:
    """Shape and limit checks, then privacy checks. Returns errors, or privacy labels and hit counts.
    Matched text is never returned."""
    errors: list[str] = []
    if not isinstance(payload, dict):
        return {"errors": ["the approved list must be a JSON object"], "labels": [], "denylist_hits": 0}
    if payload.get("schema") != APPROVED_SCHEMA:
        errors.append(f"schema must be {APPROVED_SCHEMA}")
    if payload.get("month") != month:
        errors.append(f"month must be {month}")
    if payload.get("submit_mode") not in SUBMIT_MODES:
        errors.append("submit_mode must be dry_run or submit_now")
    items = payload.get("items")
    if not isinstance(items, list) or not items:
        errors.append("items must be a non-empty list")
        items = []
    seen: set[str] = set()
    texts: list[str] = []
    for index, item in enumerate(items, start=1):
        where = f"items[{index}]"
        if not isinstance(item, dict):
            errors.append(f"{where} must be an object")
            continue
        item_id = item.get("id")
        if not isinstance(item_id, str) or not ID_RE.match(item_id):
            errors.append(f"{where}.id must look like D-01")
        elif item_id in seen:
            errors.append(f"{where}.id repeats {item_id}")
        seen.add(str(item_id))
        title = item.get("title")
        if not isinstance(title, str) or not title.strip():
            errors.append(f"{where}.title is empty")
        elif len(title) > draft_batch.TITLE_LIMIT:
            errors.append(f"{where}.title is longer than {draft_batch.TITLE_LIMIT} characters")
        else:
            texts.append(title)
        description = item.get("description")
        if description is not None:
            if not isinstance(description, str) or len(description) > draft_batch.DESCRIPTION_LIMIT:
                errors.append(f"{where}.description must be text of at most {draft_batch.DESCRIPTION_LIMIT} characters")
            elif description:
                texts.append(description)
        links = item.get("links")
        if not isinstance(links, list) or not 1 <= len(links) <= draft_batch.MAX_LINKS:
            errors.append(f"{where}.links needs 1 to {draft_batch.MAX_LINKS} links")
            continue
        for number, link in enumerate(links, start=1):
            at = f"{where}.links[{number}]"
            if not isinstance(link, dict):
                errors.append(f"{at} must be an object")
                continue
            url = link.get("url")
            if not isinstance(url, str) or not url.startswith("https://") or len(url) > draft_batch.LINK_LIMIT or re.search(r"\s", url):
                errors.append(f"{at}.url must be an https link of at most {draft_batch.LINK_LIMIT} characters with no spaces")
            else:
                texts.append(url)
            if link.get("activity") not in DRAFTABLE_TYPES:
                errors.append(f"{at}.activity is not a portal type")
            points = link.get("points")
            if not isinstance(points, int) or isinstance(points, bool) or points < 0:
                errors.append(f"{at}.points must be a whole number")
    if errors:
        return {"errors": errors, "labels": [], "denylist_hits": 0}
    labels = sorted({label for text in texts for label in scrub_findings(text)})
    hits = sum(1 for text in texts if denylist is not None and denylist.check("approve", text))
    return {"errors": [], "labels": labels, "denylist_hits": hits}


def inject_token(page: str, token: str) -> bytes:
    if "</head>" not in page:
        raise ConfigError("review HTML has no </head>; render it again with render_review_html.py")
    tag = "<script>window.__GUILD_SUB_SERVER__ = " + json.dumps({"token": token, "apiBase": ""}) + ";</script>"
    return page.replace("</head>", tag + "</head>", 1).encode("utf-8")


class ReviewServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, port: int, *, html: str, month: str, state_dir: Path):
        self.token = secrets.token_hex(16)
        self.month = month
        self.approved_path = Path(state_dir) / "drafts" / f"approved-{month}.json"
        self.denylist = state_denylist(state_dir)
        self.page = inject_token(html, self.token)
        self.result: dict | None = None
        self._lock = threading.Lock()
        super().__init__(("127.0.0.1", port), Handler)

    def server_bind(self) -> None:
        socketserver.TCPServer.server_bind(self)
        self.server_name = "127.0.0.1"
        self.server_port = self.server_address[1]

    def approve(self, payload) -> tuple[int, dict]:
        with self._lock:
            if self.result is not None:
                return 409, {"ok": False, "error": "already_approved"}
            checked = check_approved(payload, self.month, self.denylist)
            if checked["errors"]:
                return 400, {"ok": False, "error": "invalid", "errors": checked["errors"]}
            if checked["labels"] or checked["denylist_hits"]:
                return 422, {"ok": False, "error": "private_text", "labels": checked["labels"],
                             "denylist_hits": checked["denylist_hits"]}
            record = {"schema": APPROVED_SCHEMA, "month": self.month, "submit_mode": payload["submit_mode"],
                      "approved_at": utc_now_iso(), "items": payload["items"]}
            write_json(self.approved_path, record)
            self.result = {"ok": True, "path": str(self.approved_path), "count": len(record["items"]),
                           "submit_mode": record["submit_mode"]}
            return 200, self.result


class Handler(BaseHTTPRequestHandler):
    server_version = "guild-sub-review"
    sys_version = ""

    def log_message(self, format, *args) -> None:  # no request log: it would carry the token-bearing page path
        return

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, data: dict) -> None:
        self._send(status, (json.dumps(data) + "\n").encode("utf-8"), "application/json; charset=utf-8")

    def _local_host(self) -> bool:
        return (self.headers.get("Host") or "").lower().split(":")[0] in ("127.0.0.1", "localhost")

    def do_GET(self) -> None:
        if not self._local_host():
            self._json(403, {"ok": False, "error": "host_not_allowed"})
            return
        path = urlsplit(self.path).path
        if path in ("/", "/index.html"):
            self._send(200, self.server.page, "text/html; charset=utf-8")
        elif path == "/api/health":
            self._json(200, {"ok": True, "month": self.server.month})
        else:
            self._json(404, {"ok": False, "error": "not_found"})

    def do_POST(self) -> None:
        if not self._local_host():
            self._json(403, {"ok": False, "error": "host_not_allowed"})
            return
        if urlsplit(self.path).path != "/api/approve":
            self._json(404, {"ok": False, "error": "not_found"})
            return
        sent = (self.headers.get("X-GuildSub-Token") or "").encode("utf-8")
        if not hmac.compare_digest(sent, self.server.token.encode("ascii")):
            self._json(403, {"ok": False, "error": "forbidden"})
            return
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            length = -1
        if length < 0 or length > MAX_BODY:
            self._json(413 if length > MAX_BODY else 400, {"ok": False, "error": "bad_length"})
            return
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._json(400, {"ok": False, "error": "invalid_json"})
            return
        status, body = self.server.approve(payload)
        self._json(status, body)
        if status == 200:
            threading.Thread(target=self.server.shutdown, daemon=True).start()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Serve the Stage 6 review cockpit on 127.0.0.1 until one approval arrives.")
    parser.add_argument("--state-dir", required=True)
    parser.add_argument("--month", required=True, help="YYYY-MM")
    parser.add_argument("--html", help="review HTML (default drafts/YYYY-MM-review.html)")
    parser.add_argument("--port", type=int, default=0, help="port to bind (0 picks a free port)")
    parser.add_argument("--no-open", action="store_true", help="do not open the browser")
    parser.add_argument("--check-file", help="check an approved JSON file (for example an offline download) and exit")
    args = parser.parse_args(argv)
    try:
        if not MONTH_RE.match(args.month):
            raise ConfigError("--month must look like YYYY-MM")
        state = Path(args.state_dir)
        if args.check_file:
            checked = check_approved(load_json(args.check_file), args.month, state_denylist(state))
            ok = not (checked["errors"] or checked["labels"] or checked["denylist_hits"])
            print(json.dumps({"ok": ok, **checked}))
            return 0 if ok else 2
        html_path = Path(args.html) if args.html else state / "drafts" / f"{args.month}-review.html"
        if not html_path.exists():
            raise ConfigError(f"{html_path} not found: run run_monthly.py or render_review_html.py first")
        server = ReviewServer(args.port, html=html_path.read_text(encoding="utf-8"), month=args.month, state_dir=state)
    except (ConfigError, ValueError, OSError) as exc:
        print(f"review_server: {exc}", file=sys.stderr)
        return 2
    url = f"http://127.0.0.1:{server.server_address[1]}/"
    print(f"Review server at {url} (approve once in the page, or press Ctrl+C to stop)", file=sys.stderr)
    if not args.no_open:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    if server.result is None:
        print("review_server: stopped without an approval", file=sys.stderr)
        return 1
    print(json.dumps(server.result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
