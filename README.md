# GCI Customer Acquisition Engine

The customer acquisition system for GCI Marketing Group™'s six divisions. It finds and verifies business prospects, removes duplicates, sorts them by division, and writes personalized emails from real data. It holds every new contact for the owner's daily approval, then sends compliant sequences, watches replies, records purchases from Stripe, Payhip and Systeme.io, and emails a weekly results report.

**Live outreach is OFF.** Until the owner completes [`config/authorization.json`](config/authorization.json) and sets `LIVE_OUTREACH=true`, the sender only writes exact previews to the private data repository. See [docs/GO_LIVE.md](docs/GO_LIVE.md).

**Cost: $0 a month.** The engine uses only the Python standard library and runs on existing free tiers: GitHub Actions, a free Render web service, Apollo Free and Systeme.io Free.

## Divisions

| Key | Division | Price | Outreach | Status |
| --- | --- | --- | --- | --- |
| `avr` | AI Visibility Review and Action Plan™ | $297 | Cold business email, personalized from an automated check of the prospect's public website | Enabled |
| `gblc` | The Global Black Legacy Collection™ | Payhip | Cold business email to schools, libraries, churches and museums (Black History Month window: Dec 14, 2026 to Feb 15, 2027) | Enabled |
| `pi` | PI Practice Engine™ | $1,297 | Cold business email to chiropractic clinic owners | Enabled |
| `rsa` | Realtor Success Academy™ | $697 | Cold business email to brokers and team leaders | Enabled |
| `piai` | PI Practice Engine™ AI | Proposed $249/month | Opted-in contacts only, through Systeme.io | Disabled until go/no-go and live Stripe approval |
| `promo` | Promotional products | Catalog | Opted-in customers only | Disabled until a catalog and order process exist |

The divisions are defined in [`config/divisions.json`](config/divisions.json) and the message templates in [`templates/`](templates/).

## How it works

```
Apollo (search / CSV) ─┐                         ┌─ owner approves daily batch (email links)
Systeme.io opt-ins ────┼─> verify ─> dedupe ─> segment ─> site check ─> draft ─┤
Past buyers ───────────┘                                                       └─> send (SMTP, capped, auto-stop) ─> replies (IMAP)
Stripe / Payhip / Systeme.io webhooks ─> receiver (Render free) ─> events ─> purchases matched by email ─> weekly report
```

| Schedule (GitHub Actions) | What runs |
| --- | --- |
| Daily, 05:17 Pacific | Ingest events, pull contacts, verify, segment, site checks, build and email the approval batch |
| Weekdays, 08:41 and 13:41 Pacific | Apply approvals and unsubscribes, send due emails (dry run until authorized) |
| Every 2 hours on weekdays | Read replies: opt-outs and bounces are suppressed, interested replies stop the sequence |
| Mondays, 07:07 Pacific | Weekly report to the owner; tag buyers in Systeme.io |

All prospect data lives in a **separate private data repository**, never in this code repository.

## Commands

```
python -m gci_engine --data DATA_DIR <command>
  import-csv FILE --consent cold_b2b|opted_in|customer [--division avr|gblc|pi|rsa]
  apollo-pull | systeme-pull | systeme-tag
  import-dropped | ingest | verify | segment | sitecheck | batch | approve | send | replies | report [--email] | status | daily
  suppress EMAIL [--reason TEXT]
```

`status` lists exactly what still blocks live outreach.

## Tests

```
python -m unittest discover -s tests -t .
```

There are 45 tests: verification and de-duplication, segmentation, site-check parsing, message composition, every compliance rule, the approval flow, dry-run and live sending with a fake SMTP server, reply classification, Stripe, Payhip and Systeme.io webhook signatures, the HTTP receiver, purchase attribution, reports and the command line. All test people and companies are synthetic, on reserved example domains.

## Documentation

- [docs/SETUP.md](docs/SETUP.md): deployment and configuration (for ChatGPT, the implementation coordinator)
- [docs/GO_LIVE.md](docs/GO_LIVE.md): the owner's authorization checklist
- [docs/OPERATIONS.md](docs/OPERATIONS.md): the owner's daily and weekly routine
