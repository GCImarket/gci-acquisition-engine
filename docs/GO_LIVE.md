# Go-live authorization (owner)

Live outreach starts only when **every** item below is true. The engine checks all of them before each send and falls back to dry-run previews if any is missing. `python -m gci_engine status` lists exactly what is still missing.

## Checklist

- [ ] **Sending mailbox chosen** and set in the `SMTP_*` and `IMAP_*` secrets.
- [ ] **DNS authentication** on the sending domain: SPF, DKIM and DMARC (at least `p=none`). Check by sending a test message to a Gmail account and opening "Show original": SPF, DKIM and DMARC should all show PASS.
- [ ] **Postal address** set in `GCI_POSTAL_ADDRESS`. CAN-SPAM requires a valid street address, registered PO box or private mailbox.
- [ ] **Sender identity** set: `GCI_SENDER_NAME`, `GCI_SENDER_EMAIL`, `GCI_REPLY_TO`.
- [ ] **Sales page URLs** set for every enabled division.
- [ ] **Receiver deployed**, with `/health` OK and `GCI_PUBLIC_BASE_URL` pointing to it. Unsubscribe and approval links depend on it.
- [ ] **Templates read and approved:** every file in `templates/` for the enabled divisions. Each claim must be true; edit anything that isn't.
- [ ] **Dry-run previews reviewed:** in the data repository, check `outbox/<date>/*.eml` for at least one batch.
- [ ] Optional but advisable: **attorney review** of the templates. This is especially important for health-care recipients (chiropractic clinics).

## Switching on

1. Edit `config/authorization.json` in the code repository:
    ```json
    {
      "live_outreach_authorized": true,
      "authorized_by": "<owner's full name>",
      "authorized_on": "<YYYY-MM-DD>",
      "sending_mailbox": "<address>",
      "sending_domain": "<domain>",
      "dns_spf_verified": true,
      "dns_dkim_verified": true,
      "dns_dmarc_verified": true,
      "postal_address_confirmed": true,
      "templates_approved": true,
      "divisions_authorized": ["avr"]
    }
    ```
2. Set the Actions variable `LIVE_OUTREACH` to `true`.
3. Start with one division (the AI Visibility Review is the recommended first). Sending ramps automatically: 20 a day in week 1, then 30, 40 and 50.

## Switching off (any time, immediately)

Set `LIVE_OUTREACH` to `false`. The next run goes back to previews. Sending also pauses itself if bounces exceed 5% or complaints exceed 0.1% over 7 days.

## Rules the code enforces on every message

- The recipient approved by the owner in a daily batch, verified, at a US business address, and not on the suppression list.
- Accurate sender, honest subject (no fake `Re:` or `Fwd:`), postal address, reply-to-opt-out line and one-click unsubscribe header.
- No unfilled placeholders, unconfigured links, or claim words such as "guaranteed", "testimonial" or "#1".
- At most 3 emails per prospect, at least 3 business days apart; the sequence stops on any reply, bounce or unsubscribe. A prospect who finished a sequence is not contacted again for 12 months.
- Opt-outs and unsubscribes are applied at the next scheduled run, within hours and well inside the 10-business-day legal limit.
- The AI Visibility Review never sends a generic pitch: if the website check finds no real issue, the prospect is skipped.
- Disabled divisions (PI Practice Engine AI, promotional products) never send.
