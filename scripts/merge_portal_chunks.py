"""Stage 1 helper (optional): merge chunked portal reads into one portal-export.json.

browse output is cut near 100k characters, so the contribution list is read in slices of
40 records. Save each slice as a JSON array in one folder, named so the names sort in reading
order (chunk-001.json, chunk-002.json, ...). This script merges the slices in name order,
drops repeated ids, and stops if the merged count differs from the count on the page.

Usage:
  python merge_portal_chunks.py --chunks-dir <state>/portal-chunks \
      --expected-count <rows on the page> --out <state>/portal-export.json
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from common import ConfigError, write_json


def merge(chunks_dir: Path, expected: int | None) -> tuple[list[dict], dict]:
    files = sorted(chunks_dir.glob("*.json"))
    if not files:
        raise ConfigError(f"no chunk files in {chunks_dir}")
    records: list[dict] = []
    seen: set[str] = set()
    stats = {"chunks": len(files), "records_in": 0, "duplicate_ids_dropped": 0}
    for path in files:
        try:
            chunk = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ConfigError(f"{path.name} is not valid JSON (line {exc.lineno})") from exc
        if not isinstance(chunk, list):
            raise ConfigError(f"{path.name} must hold a JSON array")
        for index, rec in enumerate(chunk, start=1):
            rid = str(rec.get("id") or "").strip() if isinstance(rec, dict) else ""
            if not rid:
                raise ConfigError(f"{path.name}: record {index} has no id")
            stats["records_in"] += 1
            if rid in seen:
                stats["duplicate_ids_dropped"] += 1
                continue
            seen.add(rid)
            records.append(rec)
    stats["records_out"] = len(records)
    if expected is not None and len(records) != expected:
        raise ConfigError(f"merged {len(records)} records but the page shows {expected}; read the list again")
    return records, stats


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Merge chunked portal reads into portal-export.json.")
    parser.add_argument("--chunks-dir", required=True)
    parser.add_argument("--expected-count", type=int, help="rows the portal page shows (checked)")
    parser.add_argument("--out", required=True)
    args = parser.parse_args(argv)
    try:
        records, stats = merge(Path(args.chunks_dir), args.expected_count)
    except (ConfigError, OSError) as exc:
        print(f"merge_portal_chunks: {exc}", file=sys.stderr)
        return 2
    write_json(args.out, records)
    print(json.dumps(stats, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
