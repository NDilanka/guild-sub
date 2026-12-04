# Stage 7: prefill the portal form (v4)

Purpose: fill the Contributions form for each approved draft in the browser pane. The member's choice in the cockpit sets the mode. In `dry_run`, stop at the review step and the member submits. In `submit_now`, submit each approved draft one at a time in one tab, and stop at the first error.

Use `browse` (anomalyco/browse) in the member's own browser. If `browse` is not set up, use the agent browser pane. Typing and clicks need the page visible.

## Preconditions

- Read the approved file `<state>/drafts/approved-YYYY-MM.json` (schema `guild-sub.approved.v1`). Work only on its `items`. Anything not in the file stays unsubmitted.
- Check the file first: `python scripts/review_server.py --state-dir <state> --month YYYY-MM --check-file <approved file>` must print `"ok": true`. If it does not, stop and tell the member.
- `submit_mode` must be `dry_run` or `submit_now`. Any other value stops the run.
- The portal session is signed in. If it is signed out, stop and tell the member. Do not sign in for them.
- The stage 1 sync is recent. Re-read the list (`portal_read.md`) before you start.
- `browse` closes a tab after 30 minutes of inactivity. Fill one draft in one pass. If the tab closes before you click Continue to review, open the form again and start that draft over. Nothing is submitted until someone clicks Submit contribution.

## Steps, one draft at a time

1. Open the Contributions form on `https://factory.com/guild/submissions`.
2. Fill the fields from the approved item:
   - Title: `title`, exactly as approved.
   - Links: one row per entry in `links`, in order, each with its `url`. A submission holds 1 to 5 links. Bundled items already list their posts as rows.
   - Description: `description`, when the type needs one.
3. Set the type of every link row to that link's `activity`, not only the first row. The portal sometimes suggests `Public project` (5 pts) for an X link. Set that row to the approved type (for example `Social post`, 1 pt). Then check that each row's points match the link's `points` in the file. If the portal offers no matching type, or the points differ, stop and show the member both. Never pick a type to earn more points.
4. Click "Continue to review".
5. Take a snapshot of the review step. Show the member the title, links, types, description, and points.
6. Then follow the mode in the file.

### dry_run

Do not click "Submit contribution". The member reads the review step and clicks it. Go to the next approved item only after the member confirms that this one is submitted or dropped.

### submit_now

The member chose this mode in the cockpit and approved these items. Click "Submit contribution" for this item after the snapshot. Wait for the portal's confirmation. Then re-read the list and confirm the new record appears once. Then go to the next approved item.

Never click "Submit contribution" in `dry_run` mode.

## Stop on any of these, and report the key

- `duplicate_submission`
- `duplicate_link`
- `too_many_pending`
- `submission_locked`
- `description_required`
- `invalid_link`

Also stop on a type or points mismatch (step 3), a missing confirmation after a submit, or a record that appears twice. In `submit_now`, stop at the first error. The items after it stay unsubmitted.

Do not retry an error. Do not edit the draft to get past it. Tell the member which item and which key.

## After the run

1. Re-read the list (`portal_read.md`), then refresh the ledger the way stage 1 does (`scripts/seed_ledger.py`). Confirm each submitted item appears once.
2. Report each item as submitted, left on the review step (`dry_run`), or stopped with its key.

## Never

- Clicking "Submit contribution" in `dry_run` mode.
- Submitting an item that is not in the approved file.
- Changing a type to earn more points.
- Retrying a submit after an error.
- Editing or withdrawing an approved record. Members cannot do this in the portal, so the member asks the Guild Council.
- Signing in to the portal for the member.
