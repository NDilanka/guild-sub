# Guild portal schema

Check the portal form before each monthly run. The portal can change. This file lists what guild-sub expects.

## Contribution types and points

| Type key | Points | Use for | Who logs it |
|---|---|---|---|
| `project_public` | 5 | A public repo or site built with Droid | Member |
| `video` | 3 | A demo, tutorial, or talk | Member |
| `blog` | 3 | A written article or newsletter | Member |
| `project_private` | 3 | A private project. Needs a description. A file can stand in for a link. | Member |
| `text_post` | 1 | A post on X, LinkedIn, or similar | Member |
| `bug_report` | 2 | Tracked from the Guild's bug channel | Not logged by members |
| `product_feedback` | 1 | Tracked from the Guild's bug channel | Not logged by members |
| `event_online` | 2 | Council-recorded event | Council |
| `event_volunteer` | 2 | Council-recorded event | Council |
| `event_inperson` | 4 | Council-recorded event | Council |
| `referral_accepted` | 5 | Council-recorded referral | Council |
| `event_cohost` | 10 | Council-recorded event | Council |

guild-sub drafts only the first five types. Bug reports and feedback are excluded.

## Form fields

| Field | Limit | Rule |
|---|---|---|
| Title | 120 characters | Required |
| Links | 1 to 5, https only, 500 characters each | The main link earns the type's points. Each extra link earns 1 point. |
| File | 50 MB. jpg, jpeg, png, heic, heif, webp, gif, pdf, mp4, mov, webm | Optional |
| Description | 2,000 characters | Required for `project_private` |
| Type | One key per link | The portal suggests a type. The member can change it before submitting. |

## Error keys

Stop on any of these. Do not retry, and do not work around them.

- `duplicate_submission`
- `duplicate_link`
- `too_many_pending`
- `submission_locked`
- `description_required`
- `invalid_link`

## Sign-in

Sign-in uses an emailed one-time link that expires after 15 minutes. The session is cookie based. A 401 response means the session ended. An unattended run stops and tells the member to sign in. It does not sign in.

## Stage 1 export format

`run_monthly.py --portal-input` accepts a JSON list of records, or an object with a `contributions` list. A markdown file that contains a fenced JSON array of records also works. Each record:

```json
{
  "id": "record id",
  "activity": "project_public",
  "title": "Title as submitted",
  "link": "https://github.com/<owner>/<repo>",
  "links": ["https://github.com/<owner>/<repo>"],
  "status": "approved",
  "points": 5,
  "submitted_at": "2026-10-16T08:41:21.511Z",
  "reviewed_at": "2026-10-21T04:04:02.327Z",
  "group_id": "submission group id",
  "group_index": 0
}
```

Export every page. A short export is flagged, and rows missing from it are kept, never deleted.

## Duplicates

Links in one submission group are one submission, so a repo and its site are not duplicates. The same key in two different groups is a duplicate, and the seed flags it.
