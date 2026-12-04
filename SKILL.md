---
name: guild-sub
description: Prepares a member's monthly Factory Guild contributions. Scans public GitHub repos and X posts for Droid-built work, checks them against the portal ledger for duplicates, drafts portal entries and posts with lint checks, and prefills the portal form up to "Continue to review". Use when a member asks to prepare, check, or submit Guild contributions, find Built with Droid work, or run the monthly Guild submission.
---

# guild-sub

Prepares one member's monthly Factory Guild contributions. The AI reads, matches, and drafts. The member approves every draft in a review cockpit. Stage 7 clicks "Submit contribution" only when the member picks Submit now. The default, Dry-run, stops at the review step.

## Guardrails

- Read only on GitHub, X, email, and the Guild portal. The one write is the browser prefill in stage 7. It stops at "Continue to review" unless the member chose Submit now.
- Run the denylist before anything is listed. Log counts for denylisted items, never their text.
- Every number in a draft traces to evidence. Scrub local paths, IDs, tokens, private IPs, and email addresses.
- Member values never go in this folder. They belong in the member state folder.
- Bug reports and product feedback are excluded. The Guild tracks them from its bug channel.
- Credit upstream work by name (`credit_overrides` in the profile).
- Payment mentions need the money line in the same text (`money_rules`).
- Sponsored work needs the sponsor disclosure in the text (`sponsor_rules`).
- Public Guild posts tag the handle in `guild_tag`.
- The review cockpit and its local server never reach the portal, X, or GitHub. They show drafts and write the approved file.
- If the portal session has ended, stop and tell the member. Do not sign in for them.

## Setup (once per member)

1. Keep this folder as it is. Personal values go in the state folder, not in the scripts or rules.
2. Create a state folder outside the skill, for example `~/.factory/guild-sub-state/<member>/`.
3. Copy the templates into it:
   - `templates/profile.example.json` to `profile.json`. Fill in the GitHub login, X handle, commit name aliases, repo overrides, money and sponsor rules, and the Guild tag.
   - `templates/denylist.example.txt` to `denylist.txt`. Add your private exclusion patterns.
   - Write 2 to 5 of your own approved posts in `voice/samples.md`.
4. Run the tests from this folder: `python -m unittest discover -s tests -v`.

Requirements: Python 3 with the standard library only (tested on Python 3.14). The GitHub scan needs the `gh` CLI, signed in. Portal sync and X mode B use the `browse` CLI from anomalyco/browse in the member's own browser (primary). The agent browser pane is the fallback. The review cockpit needs a modern browser (Chrome, Edge, or Firefox). It loads no external files.

## Stage order

| Stage | What happens | Who | How |
|---|---|---|---|
| 1. Portal ledger sync | Read the member's contribution list and seed the ledger | AI, read only | `scripts/portal_read.md`, then `scripts/seed_ledger.py` |
| 2. Source scanning | Find Droid work in GitHub and X | AI | `scripts/scan_github.py`; X by `scripts/scan_x_browser.md` (mode B: X Analytics CSV plus a browse thread check; day searches as fallback) or pasted links (mode C) through `scripts/scan_x.py` |
| 3. Classification | Tier 1 candidate or Tier 2 (member decides) | AI; member on Tier 2 | `scripts/classify_and_dedupe.py`, rules in `rules/tiers.md` |
| 4. Dedupe and clustering | Skip, update, new kind, or new, against the ledger | AI; member on soft matches | `scripts/classify_and_dedupe.py` |
| 5. Drafting and lint | Title, links, description, and post text with voice and compliance checks | AI | `scripts/draft_batch.py` |
| 6. Approval | Approve, edit, drop, or bundle each draft ID in the review cockpit | Member | `scripts/render_review_html.py` writes `drafts/YYYY-MM-review.html`; `scripts/review_server.py` writes `drafts/approved-YYYY-MM.json` |
| 7. Portal prefill | Fill the form. Stop at "Continue to review" (Dry-run), or submit each approved draft in one tab (Submit now) | AI, then member | `scripts/submit_v1.md` |

Stages 1 to 5 run unattended through `run_monthly.py`, which also writes the cockpit. Stages 6 and 7 need the member.

Mode A (X API) is not run in v1. The scanner reads the same JSON shape for modes A and B.

## Monthly run

```
python scripts/run_monthly.py --state-dir <state> --month YYYY-MM \
  --portal-input <state>/portal-export.json --portal-status signed_in \
  --x-mode csv --x-input <run dir>/x-analytics-YYYY-MM.csv --x-thread-links <run dir>/x-thread-links.json \
  --portal-x-texts <state>/portal-x-texts.json \
  --resolve-short-links
```

- `--resolve-short-links` expands t.co links over the network (one read-only request per link) so their dedupe keys stay resolved on each reseed.
- `--portal-x-texts` gives the text and links of posts already on the portal (from `browse_x_export.py`). Dedupe then sees repos linked from those posts, and repo names in them.
- `--x-mode csv` reads the X Analytics posts CSV, the fast path for a month. Its text has no links, so `--x-thread-links` adds the links that the browse thread check read on the post pages. Each CSV row stays its own item. `--x-thread-links` works only with `csv`.
- `--portal-status signed_out` stops the run before any scan (exit code 3). Tell the member to sign in, then rerun.
- Leave out `--x-input` to skip X. The summary says X was not scanned.
- `--github-input <file>` reuses an earlier GitHub scan. `--skip-github` skips GitHub.
- Exit codes: 0 ok, 2 bad input or config, 3 stopped on portal sign-out.

Outputs:
- `drafts/YYYY-MM.md`: drafts, lint results, and approval boxes, as readable text.
- `drafts/YYYY-MM.json`: the same drafts as structured data for the cockpit.
- `drafts/YYYY-MM-review.html`: the review cockpit. One self-contained file, opens offline.
- `runs/YYYY-MM-DD/`: scan, candidate, lint, and summary files.
- `ledger.jsonl` and `seed-report.json`: the ledger after the portal sync.

## Review and hand-off (stage 6)

Start the cockpit with one command:

```
python scripts/review_server.py --state-dir <state> --month YYYY-MM
```

The server listens on 127.0.0.1 only. Each launch gets a new random token, and the page sends it back with the approval. The server stops after one valid approval, or on Ctrl+C. The orange button in the bottom bar follows the selected mode: "Submit Approved Now" for Submit now, "Run Dry-Run (Prefill Only)" for Dry-run.

Without the server, open `drafts/YYYY-MM-review.html` in any browser. The orange button ("Submit Now (Save & Copy Go)" or "Dry-Run (Save & Copy Go)") saves `approved-YYYY-MM.json` to your downloads and copies the Go command. "Download JSON only" saves the file without copying. Move the file to `drafts/approved-YYYY-MM.json` and check it before stage 7:

```
python scripts/review_server.py --state-dir <state> --month YYYY-MM --check-file <file>
```

The approved file has schema `guild-sub.approved.v1`, the month, the submit mode, and the approved items with their links and types. The server and the check refuse text that matches the denylist or looks private, such as local paths, tokens, IPs, and email addresses. They report only labels and counts, never the matched text.

## What the member does

1. Open the cockpit. Check every Tier 2 draft, every held story, and every lint error. A held story with `ALREADY_SUBMITTED` has a repo link in a portal post. One with `POSSIBLE_PRIOR_SUBMISSION` has the repo name in a portal title or post. The draft lists the portal IDs to compare. A follow-up X post in a thread that is already on the portal is skipped (`thread_root_already_submitted`). A fork kept as Tier 2 (`fork_with_owner_droid_commits`) needs its parent repo credited by name (flag `UPSTREAM_CREDIT`).
2. Approve, edit, or drop each draft. Bundle related X posts into one entry of 1 to 5 links. Check the type of every link, not only the first. The portal sometimes suggests `Public project` (5 pts) for an X link, and the right type is `Social post` (1 pt). The cockpit shows the points for each type as you change it.
3. Choose the submit mode. Dry-run (the default) fills each form and stops at the review step, and you click "Submit contribution" yourself. Submit now (1 tab, sequential) lets the agent submit each approved draft, one at a time, in one tab. It stops at the first error.
4. Click the orange button in the bottom bar. In the server view it reads "Submit Approved Now" or "Run Dry-Run (Prefill Only)". Offline, one click saves `approved-YYYY-MM.json` and copies the Go command. Move the file to `drafts/`, then paste the command to the agent. The agent then runs stage 7 for the approved IDs.

## Files

- `scripts/common.py`: canonical keys, URL handling, denylist, profile, file helpers.
- `scripts/merge_portal_chunks.py`: optional. Merges portal reads taken in chunks of 40 into `portal-export.json`.
- `scripts/seed_ledger.py`: stage 1 ledger seed from a portal export.
- `scripts/scan_github.py`: stage 2 GitHub scan through `gh`, read only.
- `scripts/scan_x.py`: stage 2 X normalizer for csv, browser, and pasted input.
- `scripts/browse_x_export.py`: turns browse X captures into `x-browser.json`, `portal-x-texts.json`, and `portal-x-missing.json`.
- `scripts/browse_x_day.js` and `scripts/browse_x_status.js`: browse snippets for day searches and portal status pages.
- `scripts/browse_x_thread.js`: browse snippet for the thread check (the member's posts and links on each post page).
- `scripts/thread_shortlist.py`: lists the X posts that the thread check should open: candidates, Droid or Factory replies, posts with URL clicks, and posts that name a repo or a sponsor.
- `scripts/classify_and_dedupe.py`: stages 3 and 4.
- `scripts/draft_batch.py`: stage 5 drafts and lint. Writes the Markdown and the structured draft data.
- `scripts/render_review_html.py`: stage 6 cockpit. Writes one self-contained HTML file with the drafts embedded.
- `scripts/review_server.py`: stage 6 hand-off. A local server on 127.0.0.1 that writes the approved file, and a `--check-file` check for downloads.
- `scripts/run_monthly.py`: stages 2 to 5 in one command, then the cockpit.
- `scripts/portal_read.md`, `scripts/scan_x_browser.md`, `scripts/submit_v1.md`: browse runbooks (agent browser pane as fallback).
- `assets/`: the Factory lockup, in white and black, as inline SVG.
- `templates/review_cockpit.html`: the cockpit page (markup, styles, and script). The renderer fills in the data and the marks.
- `samples/review-cockpit-sample.html`: the cockpit with placeholder data, to preview the layout. It holds no member values.
- `rules/`: tiers, portal schema, guidelines, and the shipped denylist (comments only).
- `references/voice-spec.md`: voice and compliance checklist.
- `templates/`: profile, denylist, draft, portal description, and cockpit templates.
- `tests/test_guild_sub.py`: unit tests, including the cockpit renderer, the hand-off server, and the shareability checks.
