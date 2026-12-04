# guild-sub (v4.1)

guild-sub prepares a Factory Guild monthly contribution for one member. It finds Built with Droid work in GitHub and X, checks each item against the member's portal ledger so nothing is submitted twice, drafts the portal entries and posts, and opens a review cockpit where the member approves each one. It uses only the Python standard library.

![Review cockpit, dark theme, with placeholder data](docs/preview-dark.png)

![Review cockpit, light theme, with placeholder data](docs/preview-light.png)

The screenshots use placeholder data. Your own values stay in a state folder outside this repo.

## Five-minute setup

1. Copy this folder to your skills folder, for example `~/.factory/skills/guild-sub/`.
2. Create your state folder outside the skill, for example `~/.factory/guild-sub-state/<you>/`.
3. Copy the templates into it:
   - `templates/profile.example.json` as `profile.json`
   - `templates/denylist.example.txt` as `denylist.txt`
   - 2 to 5 of your own approved posts in `voice/samples.md`
4. Edit `profile.json`: your GitHub login, X handle, commit name aliases, repo overrides, money and sponsor rules, and Guild tag.
5. Check the install from the skill folder: `python -B -m unittest discover -s tests -v`. All tests should pass.
6. Run the month (SKILL.md, "Monthly run"). Then open the cockpit: `python scripts/review_server.py --state-dir <state> --month YYYY-MM`.

## Review and hand-off

- The server opens the cockpit in your browser. Approve, edit, drop, or bundle each draft. Pick the submit mode.
- Click the orange button in the bottom bar. In the server view it reads "Submit Approved Now" (Submit now) or "Run Dry-Run (Prefill Only)" (Dry-run). The server writes `drafts/approved-YYYY-MM.json` and stops.
- To preview the layout first, open `samples/review-cockpit-sample.html`. It holds placeholder data only.
- Offline? Open `drafts/YYYY-MM-review.html`. The orange button reads "Submit Now (Save & Copy Go)" or "Dry-Run (Save & Copy Go)". One click saves `approved-YYYY-MM.json` to your downloads and copies the Go command. Move the file to `drafts/`, then paste the command into Droid. "Download JSON only" saves the file without copying.

Submit modes:

- Dry-run (the default): Droid fills each form and stops at "Continue to review". You click "Submit contribution" yourself.
- Submit now: Droid submits each approved draft, one at a time, in one tab. It stops at the first error.

## Requirements

- Python 3, standard library only (tested on Python 3.14).
- The `gh` CLI, signed in, for GitHub scans. Read only.
- The `browse` CLI from anomalyco/browse, or the agent browser pane, for portal sync and X. For X, export the X Analytics posts CSV, then run the thread check (`scripts/scan_x_browser.md`).
- A modern browser (Chrome, Edge, or Firefox) for the cockpit. The cockpit loads nothing from the internet.

## Sharing with a Guild member

- Share this repo, or a ZIP of this folder. Do not share your state folder.
- The folder has no personal values. Each member creates their own state folder (steps 2 to 4).
- The tests include a check that personal values are not in the folder.

## What it will not do

- Submit to the Guild portal unless you choose Submit now and approve the drafts in the cockpit.
- Post to X or any other service.
- Edit or withdraw approved portal records.
- Sign in to the portal, your email, or any other account for you.

## Privacy

Your profile, denylist, voice samples, ledger, drafts, and approved file stay in your state folder. The review server listens on 127.0.0.1 only. It checks each approval against your denylist and for private text, such as local paths, tokens, IP addresses, and email addresses. It reports only labels and counts. Do not copy the state folder into the skill folder or share it.

## License

MIT. See [LICENSE](LICENSE).
