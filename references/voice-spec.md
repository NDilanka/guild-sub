# Voice and compliance checklist

Every draft passes this checklist before the member sees it. The linter in `scripts/draft_batch.py` checks the rules marked (lint).

## Language

- Plain, everyday words. Name a tool only when the reader needs it.
- Short paragraphs, one idea in each.
- Lead with what happened, in one plain sentence.
- No em dashes and no en dashes (lint: `dash`).
- No colon that introduces a point in the middle of a sentence (lint: `mid_sentence_colon`) in the title and description the form publishes. The member's own post text is not checked for it, nor for emoji. An X-only title is taken from the member's first sentence with emoji removed. Colons in URLs and times are fine.
- No hype words such as revolutionary, game-changer, unlock, supercharge, blazing fast, seamless, or 10x (lint: `hype_word`).
- No "not just X, but Y" (lint: `not_just_but`, warning).
- No forced groups of three. No slogan closers.
- No emojis unless the member asks (lint: `emoji`, limit from `voice.max_emoji`).

## Claims and numbers

- Every number traces to a commit, PR, CI run, or clip. Numbers not in the evidence are warned (lint: `number_not_in_evidence`, warning). At most two numbers per paragraph.
- State status honestly: sandbox, beta, unreleased, or demo, whichever is true.
- Never invent a result, number, date, customer, or quote.

## Required lines

- Payment mention: the money line from the profile in the same text (lint: `money_line_missing`, `money_line_missing_on_post`).
- Sponsored work: the disclosure in the post, and the ambassador line in the portal description (lint: `sponsor_disclosure_missing`).
- Upstream work: the credit in the title and the description (lint: `credit_missing`).
- X posts: the Guild tag (lint: `guild_tag_missing`, warning).

## Scrubbing

Remove local drive paths, home directory paths, UUIDs, email addresses, secret tokens, and private IP addresses (lint: `scrub_*`). Remove every denylisted term (lint: `denylist_match`).

## Format limits

- Portal title: 120 characters or fewer (lint: `title_length`). Longer titles are cut and flagged `TITLE_TRUNCATED` for review.
- Portal description: 2,000 characters or fewer (lint: `description_length`).
- Links: 1 to 5, https only, 500 characters or fewer (lint: `link_count`, `link_not_https`, `link_length`).
- X posts: under 280 characters for a short post. Put the link in reply 1, or in the last post of a thread. Never in the first post.

## Member voice

The member's own approved posts in `voice/samples.md` set the tone. Match them, and do not copy them.
