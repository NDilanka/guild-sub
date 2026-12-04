# Stage 2, mode B: read X posts in the browser (read only)

Purpose: collect the member's posts for the scan window, the links they wrote, and the text of posts already on the portal. No X API is needed.

Primary tool: `browse` from [anomalyco/browse](https://github.com/anomalyco/browse). It drives the member's own Chrome-family browser through the browse extension, so X uses the member's signed-in session. The agent browser pane is the fallback at the end of this file.

## Rules

- Read only. Do not like, repost, reply, follow, bookmark, or post. Do not click anything that changes an account.
- Read only the member's own posts, their replies, and the posts that portal records link to. Open other accounts only to read the target of a link the member wrote.
- If X shows a sign-in or login wall, stop. Do not sign in. Tell the member to sign in and rerun. For the day-search path, write `{"status": "signin_required", "posts": []}` as the X input and run the normalizer.
- Close the tabs you open when you finish. Leave the member's own tabs alone.
- Raw captures and the exported CSV hold unfiltered text. Keep them in the run folder or the browse file folder, and delete the raw captures after the export. The denylist runs before any count or file is written.

## Fast path: X Analytics CSV (`--x-mode csv`)

The Content tab of X Analytics lists the member's posts for a date range, with text, date, and metrics. One export covers the month and includes replies. Its post text has no links, so the link check is a separate step (steps 4 and 5).

1. Open `https://x.com/i/account_analytics/content` in a browse tab.
2. Set the window. Click "Select date range", click the first day (its label reads like "Sunday, November 1, 2026"), then the last day, then press Escape. The address then shows `from=YYYY-MM-01&to=YYYY-MM-LL`. Check it before you export.
3. Click "Download CSV". The browser saves `account_analytics_content_<from>_<to>.csv` to its downloads folder. Move it to the run folder as `x-analytics-YYYY-MM.csv`.
4. Find the candidates. Run the monthly pipeline once with `--x-mode csv --x-input <run dir>/x-analytics-YYYY-MM.csv` (see SKILL.md, Monthly run). It writes `YYYY-MM-candidates.json` and `YYYY-MM-x_scan.json` to the run folder.
5. Thread check, for the shortlisted posts only:
   a. `python scripts/thread_shortlist.py --candidates <run dir>/YYYY-MM-candidates.json --x-scan <run dir>/YYYY-MM-x_scan.json --state-dir <state> --x-csv <run dir>/x-analytics-YYYY-MM.csv --out <run dir>/thread-shortlist.json`. The list holds the X post of each candidate, Droid or Factory replies without a link, posts with URL clicks in the CSV (a clicked link means the post has one), and posts whose text names a repo candidate or a sponsor from the profile. Check only the IDs that `x-thread-links.json` does not hold yet when you rerun.
   b. Copy `scripts/browse_x_thread.js` to a temporary file. Replace `__HANDLE__` (the handle without @) and `__IDS__` (a JSON array of up to 4 IDs from the shortlist). Run `browse execute --file <that file> --tab <any open tab>`. The script opens each post page and returns the member's posts on it (the post and its own replies), with each post's links and reply flag.
   c. Repeat for every batch of 4 IDs. Save all returned records in one file, `x-thread-links.json`: `{"schema": "guild-sub.x-thread-links.v1", "posts": [{"status_id", "conversation_id", "is_reply", "links"}]}`. Keep the links as the page shows them. t.co links are expanded by the run with `--resolve-short-links`.
   d. A page that returns no member post is listed in `failed_pages`. It may be deleted. Say so in the report.
6. Run the month again with the CSV and the thread file (SKILL.md, Monthly run). Each CSV row stays its own item, and each thread link joins the post it was read from.

The CSV columns this path uses: `Post id`, `Date`, `Post text`, `Post Link`, `Media views`, and `Video views`. Replies are the rows whose text starts with "@". Retweets (text starting with "RT @") are dropped. The other metric columns are not used.

Coverage check (optional): run the day searches below. The post IDs should match the CSV. In the last full November 2026 run they matched exactly (672 posts).

## Alternative: day searches (when the CSV export is not available)

1. Check the setup. `browse status` should show the relay and the extension connected. Open the member's profile with `browse navigate https://x.com/<handle>` and confirm it loads with no sign-in wall. If `browse` is not installed, run `browse install`, or use the fallback.

2. Capture each day of the window with a search. Copy `scripts/browse_x_day.js` to a temporary file, replace `__HANDLE__` with the handle (without @) and `__DAY__` with the day (YYYY-MM-DD), then run `browse execute --file <that file> --tab <search tab>`. The search is `from:<handle> since:<day> until:<day + 1>` with live results. The script scrolls until new posts stop, and writes the day's author posts to `guild-x-day-<day>.json` in the browse file folder. Each call stops after about 60 seconds. Run it again while `"done"` is false. Repeat for every day in the window. X sometimes shows "Something went wrong. Try reloading." after many searches. The script reloads up to four times. If a day still comes back `"empty": true`, wait a few minutes and run that day again. A day that stays empty is a gap: report it.

3. Cover gaps with the profile timeline. Open `https://x.com/<handle>/with_replies`, scroll to the bottom, and save the author's posts as a JSON list in the same record shape as the day captures. Skip this step only when every day came back with posts.

4. Read the portal posts the captures miss. `browse_x_export.py` lists them in `portal-x-missing.json`. For each batch of 4 to 6 IDs, copy `scripts/browse_x_status.js`, replace `__HANDLE__`, `__IDS__` (a JSON array of those IDs), and `__BATCH__` (a batch name), and run it the same way. Each batch writes `x-status-<batch>.json`. An ID can stay missing when X no longer shows the post. Record it and move on.

5. Export. Pass every capture file, then delete the raw captures:

   ```
   python scripts/browse_x_export.py --state-dir <state> --month YYYY-MM \
     --raw <capture-1.json> --raw <capture-2.json> \
     --portal-export <state>/portal-export.json \
     --out-browser <run dir>/x-browser.json \
     --out-portal-texts <state>/portal-x-texts.json \
     --out-missing <run dir>/portal-x-missing.json
   ```

   - The denylist runs before anything is written. The command prints counts only.
   - t.co links expand with one read-only HEAD request each. Add `--no-resolve` to run offline.
   - `run_monthly.py` reads `x-browser.json` through `--x-input` with `--x-mode browser`, and `portal-x-texts.json` through `--portal-x-texts`.

## Output shapes

- `x-analytics-YYYY-MM.csv`: the X Analytics export, read as described in the fast path.
- `x-thread-links.json`: `{"schema": "guild-sub.x-thread-links.v1", "posts": [{"status_id", "conversation_id", "is_reply", "links"}]}`. `conversation_id` is the first post on the page. Each author post on the page has its own entry. CSV rows are not grouped by `conversation_id`: a self-thread stays one item per post, as the portal records it.
- `x-browser.json` (day searches): `{"handle": "<handle>", "posts": [...]}`. Each post has `url`, `status_id`, `created_at` (UTC), `text`, `author_handle`, `is_reply`, `is_quote`, `is_retweet`, `expanded_links`, `has_video`, and `has_media`. `expanded_links` holds the real target of each link, not the shortened t.co address.

## Checks

- Report the posts read, the posts in the window (with replies, quotes, and posts with links), the thread pages checked and failed, the days that came back empty, and the portal posts you could not read.
- If any day is empty or partial, say the scan is partial.
- Spot-check a known project name. Search `from:<handle> <name>` for the window and confirm each hit is in the export or the captures. A hit that is missing is a gap.

## Mode C (pasted links)

If the browser cannot read X, the member can paste status URLs, one per line. A tab and the post text may follow each URL. Save the file and run `python scripts/scan_x.py --state-dir <state> --mode paste --input <file> --month YYYY-MM --out <file>`. Dates come from the status ID.

## Fallback: agent browser pane

If `browse` is not available, use the agent browser pane. Open the Content tab of X Analytics and export the CSV there if the pane allows downloads. Otherwise open `https://x.com/<handle>`, scroll newest first until you pass the window start, and collect the fields listed in the output shapes from each post. For posts in the window that belong to a thread or that the member replied to, open the status page and read the real target of each link. Save `<state>/x-browser.json` (day-search shape) or the CSV and run the normalizer. A single timeline is usually partial, so say so in the report.
