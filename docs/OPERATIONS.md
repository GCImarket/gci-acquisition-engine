# Owner's routine (about 15–20 minutes a day)

## Every morning (about 10 minutes)

1. Open the email **"[GCI] N outreach drafts to approve"** (sent around 05:20 Pacific).
2. Read each draft. Click **Approve** or **Reject** on each, or **Approve all**. Every link opens a confirmation page; tap the button to record the decision.
3. Approved emails go out at 08:41 or 13:41 Pacific. Approvals older than 5 days are ignored and those prospects come back in a later batch.

## When a reply arrives (5–10 minutes)

- Replies land in the outreach mailbox. The engine has already stopped that prospect's sequence.
- **Interested:** answer personally, and link the sales page if helpful.
- **Opt-outs, unsubscribes and bounces:** nothing to do; they are suppressed automatically.

## Mondays (about 10 minutes)

- Read **"[GCI] Weekly acquisition report"**: emails sent, replies, interested replies, opt-outs, bounces, purchases and net revenue by division.
- Revenue counts only sales matched to the buyer's email; anything else is listed as unattributed.

## As needed

| You want to | Do this |
| --- | --- |
| Pause all outreach now | Set the Actions variable `LIVE_OUTREACH` to `false` |
| Enable PI Practice Engine AI | After its go/no-go: set `"enabled": true` for `piai` in `config/divisions.json` and add its sales URL. It stays opted-in only |
| Change a message | Edit the file in `templates/`; changes apply to the next batch |
| Remove someone permanently | Actions → Daily pipeline is automatic for replies and unsubscribes; for anyone else run `python -m gci_engine --data data suppress name@company.com`. Suppression is permanent |
| Add prospects | Upload an Apollo CSV export to the data repository's `imports/` folder, named `<division>__<anything>.csv` (e.g. `avr__la-clinics.csv`). The next daily run imports it |
