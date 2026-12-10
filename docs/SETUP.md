# Setup and deployment

All of these steps use free features. Nothing here requires a purchase.

## 1. Repositories

1. **Code repository:** this one (`GCImarket/gci-acquisition-engine`). It is currently **public**. That's acceptable because it holds no prospect data, but two things follow:
    - In public repositories, GitHub disables scheduled workflows after 60 days with no commits. Making it private avoids that, and private repositories still get 2,000 free Actions minutes a month. This engine uses roughly 300–500.
    - Never commit data, secrets or `.env` files. `.gitignore` already blocks `data/` and `*.sqlite`.
2. **Data repository:** a **private** repository for the database, events, previews, batches and reports. `GCImarket/gci-customer-acquisition-engine` (private, already created) fits this role. Add a `README.md` so it has a `main` branch.
3. **Fine-grained personal access token** (GitHub → Settings → Developer settings → Fine-grained tokens): repository access to the data repository only, with Contents set to Read and write. Use it twice: as `GH_DATA_TOKEN` in Actions and as `GITHUB_DATA_TOKEN` on Render.

## 2. GitHub Actions secrets and variables (code repository → Settings → Secrets and variables → Actions)

| Secrets | Purpose |
| --- | --- |
| `GH_DATA_TOKEN` | Token from step 1.3 |
| `GCI_SIGNING_SECRET` | A long random string, e.g. `python -c "import secrets;print(secrets.token_urlsafe(48))"`. It must match Render. |
| `APOLLO_API_KEY` | Optional. If the Apollo plan doesn't allow API access, import CSV exports instead (section 5) |
| `SYSTEME_API_KEY` | Systeme.io → Settings → MCP & API keys |
| `SMTP_HOST`, `SMTP_PORT`, `SMTP_USERNAME`, `SMTP_PASSWORD` | Outreach mailbox. Also used for the owner's digest and report, which work while outreach is off |
| `IMAP_HOST`, `IMAP_PORT`, `IMAP_USERNAME`, `IMAP_PASSWORD` | Same mailbox, for reply monitoring |

| Variables | Value |
| --- | --- |
| `GCI_DATA_REPO` | `GCImarket/gci-customer-acquisition-engine`. Workflows do nothing until this is set |
| `LIVE_OUTREACH` | `false`. Change it only through docs/GO_LIVE.md |
| `GCI_SENDER_NAME`, `GCI_SENDER_EMAIL`, `GCI_REPLY_TO` | Sender identity |
| `GCI_OWNER_EMAIL` | Where digests and reports go |
| `GCI_POSTAL_ADDRESS` | Printed in every email (CAN-SPAM) |
| `GCI_PUBLIC_BASE_URL` | Render URL, e.g. `https://gci-acquisition-receiver.onrender.com` |
| `GCI_SALES_URL_AVR`, `_GBLC`, `_PI`, `_RSA`, `_PIAI`, `_PROMO` | Existing sales pages. Sends are blocked while any of these is unset |

**Mailbox options at $0:**
- **An existing GCI business mailbox.** It works, but outreach then shares gcimarketinggroup.com's sending reputation; keep volume at the default ramp.
- **A free Gmail account.** Use `smtp.gmail.com:587` and `imap.gmail.com:993` with an app password, which requires 2-step verification.

A Workspace mailbox on a separate domain remains the recommendation, but it needs the owner's authorization because it costs money.

## 3. Render (free web service)

1. Render → New → Blueprint, and select this repository. `render.yaml` creates `gci-acquisition-receiver` on the **free** plan.
2. Set these environment variables:
    - `GCI_SIGNING_SECRET` (same value as in Actions)
    - `STRIPE_WEBHOOK_SECRET`
    - `PAYHIP_API_KEY`
    - `SYSTEME_WEBHOOK_TOKEN` (a random string)
    - `GITHUB_DATA_TOKEN`
    - `GCI_DATA_REPO`
3. Check that `https://<service>.onrender.com/health` returns `{"status": "ok"}`.

This is a separate service. It does not touch the existing PI Practice Engine AI or AI Visibility Review services.

## 4. Webhooks

| Platform | Where | URL | Events |
| --- | --- | --- | --- |
| Stripe | Developers → Webhooks → Add endpoint, in each account that sells GCI products | `<base>/webhooks/stripe` | `checkout.session.completed`, `invoice.paid`, `charge.refunded`. Copy the signing secret to `STRIPE_WEBHOOK_SECRET`. Add `metadata.division` (e.g. `avr`) to Checkout Sessions so unmatched sales still count for the right division |
| Payhip | Settings → Developer → Webhooks | `<base>/webhooks/payhip` | paid, refunded. Verified with the store API key |
| Systeme.io | Settings → Webhooks, or a funnel automation rule "Send webhook" on New sale and Opt-in | `<base>/webhooks/systeme?token=<SYSTEME_WEBHOOK_TOKEN>` | New sale, opt-in |

The receiver writes one JSON file per event to the data repository; the next scheduled run ingests it. The Systeme.io payload shape varies by trigger, so the parser extracts the email and amount defensively and keeps the raw payload. Check the first real event in `events/` in the data repository.

## 5. Prospect sources

- **Apollo saved searches via the API:** add filters per division to `config/settings.json` → `apollo.saved_searches`, for example `"avr": {"person_titles": ["owner"], "organization_locations": ["California, US"], "q_organization_keyword_tags": ["chiropractic"]}`. Each run reveals at most `--max-reveals` emails (default 25) and never spends a credit on someone already known.
- **Apollo CSV export:** with no API access, export a saved search and upload the file to the data repository's `imports/` folder, named `<division>__<anything>.csv` (e.g. `avr__la-clinics.csv`). The next daily run imports it as cold business prospects for that division and moves it to `imports/done/`. Columns are detected automatically (`examples/apollo_export_columns.csv`).
- **Opted-in contacts and past buyers:** `systeme-pull` imports Systeme.io contacts as opted-in. Their unsubscribed and bounced flags go straight to suppression. Payhip and Stripe buyers arrive through webhooks.

## 6. First run

1. Push this repository, then confirm the Tests workflow passes.
2. Actions → Daily pipeline → Run workflow, then check the data repository for `engine.sqlite` and `batches/`.
3. Run `python -m gci_engine --data data status` locally, or read the workflow log, to see the remaining live-outreach blockers.
