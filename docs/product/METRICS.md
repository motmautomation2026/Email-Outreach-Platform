# Outreach metrics

The one definition of every number Outly shows (I-112). The code is
`backend/app/modules/analytics/metrics.py`; the dashboard, campaign analytics, campaign
list and header, and inbox counts all use it. Change a definition there and here together.
The "?" texts in the interface are in `frontend/lib/metrics.ts`.

## Definitions

"Leads" are distinct leads: a lead in two campaigns, or who answers three times, is one
lead of the workspace (and one of each campaign).

| Metric | Definition |
|---|---|
| Contacted | Leads with at least one `SENT` campaign email in the period |
| Emails sent | `SENT` campaign emails. Send-test emails (`CONTROLLED_TEST`) and unconfirmed ones (`UNKNOWN_OUTCOME`) are not counted |
| Reply rate | Leads with a `MATCHED` human reply ÷ contacted |
| Auto-reply rate | Leads with **only** out-of-office or automatic answers ÷ contacted. Shown apart, never part of the reply rate |
| Bounce rate | Leads with a `HARD` bounce ÷ contacted |
| Open rate (approximate) | Leads with a qualified open (known scanners left out) ÷ contacted. Not shown when open tracking is off |
| Unsubscribe rate | Leads who unsubscribed ÷ contacted |

A reply is matched as described in [REPLY_SYNC](../architecture/REPLY_SYNC.md): replies
from a CC'd or another address count for the lead; the same email stored twice counts once.

## When something counts

- By when it happened: accepted by the provider, reply received, bounce reported, email
  opened. Not by when Outly noticed.
- Therefore a reply this week to an email of last month is this week's reply. A rate can
  so exceed the leads contacted in the period; it is capped at 100%.
- Days are the workspace's: `workspaces.defaults.timezone` (an IANA name), otherwise
  Asia/Kolkata. There is no screen for this setting yet.
- In the daily chart a lead's replies, or bounces, stand on the day of the first one in
  the period, so the days add up to the total.
- The previous period has the same length and ends right before; while the current one is
  running, both are cut at the same time of day (today until 14:00 against yesterday until
  14:00). Counts change in percent, rates in percentage points.

"Step N" is the Nth email of the sequence everywhere; waits are not steps
(`campaigns/step_number.py`).

Steps, mailboxes and campaigns count leads within themselves, so a lead who answered two
steps counts in both and the parts can add up to more than the total.

## Colours

| | Green | Orange | Red |
|---|---|---|---|
| Bounce rate | under 2% | 2–5% | over 5% |
| Reply rate | over 3% | 1–3% | under 1% |

No colour while nobody was contacted.

## Inbox

Tabs: **Replies** (a person wrote at least one of the answers), **Auto-replies** (only
automatic answers) and **All**; only conversations that answer an Outly email (I-110).
A tab counts conversations. The line under the tabs counts leads as above, within the
filters: for the whole inbox it equals the dashboard for the same emails, except for
archived conversations. The unread badge counts conversations, not archived, with an
unread human reply.

## Related, but different on purpose

The automatic bounce hold (`SAFETY_AUTO_HOLD_*`) judges a mailbox by emails over its
latest sends and leaves out some bounces (`safety/bounce_reasons.py`). Its rate is not
the one shown here.
