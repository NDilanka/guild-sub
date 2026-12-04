# Stage 1: read the portal ledger (read only)

Purpose: export the member's contribution list from the Guild portal so `seed_ledger.py` can refresh the ledger. Then read the X posts on the portal, so dedupe can see repo links and names inside them. This stage reads. It never writes.

Primary tool: `browse` from [anomalyco/browse](https://github.com/anomalyco/browse), in the member's own browser. The agent browser pane is the fallback.

## Before you start

- The member must be signed in. Do not sign in for them.
- Allowed actions: page loads, scrolling, and reading text. Do not click Continue to review, Submit, Edit, Withdraw, Log out, or any sign-in link. Do not send POST, PUT, or DELETE requests.
- Use a tab you opened, and close it when you finish.

## Steps

1. Open `https://factory.com/guild/submissions` with `browse navigate`. If the page is a sign-in page or shows a session error, set `portal_status` to `signed_out` and stop. Do not open email. Tell the member through the Factory Inbox that the monthly run needs a sign-in.
2. Scroll the contributions list until it stops growing. Read every row: title, every link in the row (a grouped submission has several), status, submitted date, reviewed date, points, and the group ID and index when the page shows them. The list has no status filter, so one pass covers approved and in-review entries.
3. Save the records as a JSON array to `<state>/portal-export.json`. The field shapes are in `rules/portal-schema.md`.
4. Check counts. Compare the record count and the points sum with the page, and with the Perks page total. Record any difference as a finding. Do not change the ledger to match the page.
5. Do not save a partly loaded list as a full export. Scroll again or reload, then read again.
6. Read the portal's X posts. Capture the member's X posts as described in `scan_x_browser.md` (steps 2 to 4), then export with `browse_x_export.py`. It writes `<state>/portal-x-texts.json`, which holds the text and expanded links of each portal post it could read.

## Long lists: chunked read

`browse` output is cut near 100,000 characters, so a long contribution list can come back truncated. Read the list in chunks of 40 records instead:

1. Run `browse execute --file <snippet> --tab <portal tab>` with a small snippet that returns one slice of 40 rows (rows 1 to 40, then 41 to 80, and so on). Keep each slice in the same field shape as `rules/portal-schema.md`. Save each slice as a JSON array in `<state>/portal-chunks/`, named `chunk-001.json`, `chunk-002.json`, and so on, in reading order.
2. Run `python scripts/merge_portal_chunks.py --chunks-dir <state>/portal-chunks --expected-count <rows on the page> --out <state>/portal-export.json`. The script merges the slices in name order, drops repeated ids, and exits with code 2 if the merged count differs from the page count. Then read the list again.
3. Delete `<state>/portal-chunks/` once the merge succeeds. It holds the member's portal data.

## Next

Run `python scripts/seed_ledger.py --input <state>/portal-export.json --state-dir <state> --resolve-short-links`, or pass `--portal-input` and `--portal-x-texts` to `run_monthly.py`. Read `seed-report.json`: `records_in`, `ledger_rows`, `points_approved`, `status_counts`, `duplicate_groups`, `portal_x_posts`, `rows_with_x_text`, and `portal_text_repo_keys`.

## Stop conditions

- The session is signed out.
- The export has fewer rows than the page shows.
- The row count drops compared with the ledger and no withdrawal is known. The seed flags missing rows and never deletes them. Report the drop.
