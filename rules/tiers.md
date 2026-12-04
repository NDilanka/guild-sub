# Built with Droid tiers

## Tier 1: automatic candidate

A public, owned repo with activity inside the scan window, and at least one of:

- T1-A: a commit by the member that carries the Factory Droid co-author trailer (`Co-authored-by: factory-droid[bot] <...>`).
- T1-B: a commit authored by `factory-droid[bot]`.
- T1-C: a committed `.factory/` folder. A lone `AGENTS.md` does not count.
- T1-D: a pull request body with the Droid trailer.

Tier 1 still needs a clip or a real result before a Guild post.

## Tier 2: the member decides

Each reason appears in the draft and in the run summary.

- `upstream_derived`: a port, a sync, or copied upstream code. Credit the source by name.
- `release_only`: release binaries with no source in the window.
- `readme_claim_only`: the README says Droid built it, with no Tier 1 signal.
- `sponsored_work`: needs the sponsor disclosure.
- `payment_repo`: needs the money line in every text that mentions payments.
- `single_commit_needs_clip`: one commit, so a clip or result is needed.
- `post_without_project_link`: an X post about Droid with no project link.
- `fork_with_owner_droid_commits`: a fork kept because it has an owner-authored commit with the Droid trailer in the window. The draft credits the parent repo by name (flag `UPSTREAM_CREDIT`).
- A profile repo override supplies its own reason.

A Tier 2 story is still drafted and flagged `TIER_2`. A repo override with `"hold": true` is not drafted at all.

## Hard exclusions

These are never listed. The run summary counts them and never names them.

- A denylist match in a repo name, path, commit, PR, release, or post (`denylist_repo`, `denylist`).
- A fork with no owner-authored commit that carries the Droid trailer in the window (`fork`). Only those commits are read, and only after the denylist. Setting `include_forks_with_owner_droid_commits` to false excludes every fork.
- A repo whose name starts with an excluded prefix in the profile (`profile_exclude`).
- A fixture prefix from the scanner (`fixture_prefix`).
- A repo with no Droid signal in the window (`no_droid_signal`).
- An X post that matches only a weak term such as "factory" (`keyword_only`), or no Droid term at all (`not_droid_related`).
- Bug reports and product feedback, which the Guild tracks elsewhere (`tracked_from_ext_guild`, `tracked_elsewhere_type`).
- X replies without a link (`reply_without_link`), short replies (`short_reply`), quote posts without proof (`quote_without_receipt`), retweets, posts outside the window (`outside_window`), posts by someone else (`not_author`), and duplicates within the scan (`duplicate`).

## Matching rules

- R1, hard link: a post or PR that cites a repo joins that repo's story.
- R2, family: a repo named `<base>-demo`, `<base>-research`, or `<base>-releases` joins the base story with a `FAMILY_CONFIRM` flag. The member confirms.
- R3, thread: in API mode, posts in one conversation form one story. The main link is the last post or reply 1. CSV rows are not grouped: each post is its own item, and thread links only add the links on that post.
- R4, soft text match: a repo name in post text with no link. Listed for the member only. Never merged.
- R5, thread root: an X post is skipped with `thread_root_already_submitted` when its thread is already on the portal. The thread is on the portal when its root (`x:<conversation_id>`) or another post in the thread is in the ledger. A new thread still drafts.
- Sponsor and money rules match by key prefix or exact key, from the profile.
