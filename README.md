# Workstead

Less app. More business.

Workstead is a mobile-first customer directory with estimates, invoices, drafts and payment records. Email and Text message open their respective device apps with the recipient and a link to the formatted PDF. Share opens the native file-sharing chooser where supported. Download PDF saves the file for use in any app. Only explicit confirmation records that a document was sent.

## Run locally

Use Python 3.12 or later with SQLite 3.35 or later.

```sh
python -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
python server.py create-business office@example.com
WORKSTEAD_INSECURE_HTTP=1 python server.py
```

Visit http://127.0.0.1:3000. The create command prompts for a password and prints the business ID. The initial business profile is Home Helpers of Northern Mi. Upload the original artwork in **Settings** when available. Create additional authorized users for the same business with:

```sh
python server.py add-user BUSINESS_ID employee@example.com
```

## Host for multiple devices

Run Workstead on a single host behind an HTTPS reverse proxy that sets connection and request timeouts. Use persistent storage via `WORKSTEAD_DATA` and run the process under a dedicated unprivileged account. Keep `WORKSTEAD_INSECURE_HTTP` unset so session cookies require HTTPS. Use the same data path for provisioning and serving. Every device connects to the same HTTPS address and reads from the same database. The app reloads records when opening screens, and version checks detect conflicting changes.

Customer PDF links expire after 30 days. Anyone with the link can read that PDF without signing in, so share it only with the intended recipient. The URL serves the version prepared when sending, even if the estimate is later revised. Keep HTTPS enabled and redact token-bearing `/shared/` paths from reverse proxy request logs. If the app is behind a private access gateway, make only `/shared/` available on a customer-reachable HTTPS host that proxies to the same Workstead process and set `WORKSTEAD_DOCUMENT_ORIGIN` to that origin. The private Codex preview alone requires preview access and cannot serve outside customers.

Workstead uses SQLite without a paid database or messaging dependency. The account database maps authenticated sessions to one business. Each business has a separate SQLite file and connections reject attempts to attach a second database. Keep the entire data directory private to the process account. A new app instance using an empty or ephemeral disk has a separate data store. For backups, stop the process and back up the entire directory, or use a consistent filesystem snapshot that includes SQLite WAL files. Existing data files are opened in place. Keep backups before changing versions or moving to a new host.

## Verify

```sh
python -m unittest discover -s tests -v
```

For the browser workflow, install Python Playwright, Chromium and Poppler’s pdftotext, then run:

```sh
PYTHONPATH=. python tests/browser_workstead.py
```

Both suites use separate temporary databases and test credentials. The Chromium test uses an Android Pixel 7 profile and a desktop profile. It verifies direct email and SMS composer URLs, signed-out PDF access, the file passed to the share API, the download fallback, and explicit sent confirmation. Opening an installed messaging app and sending from it require a physical device check.

## Stripe sandbox payments

Workstead uses hosted Stripe Checkout and Connect direct charges. Each connected business receives its own invoice payments. The integration accepts only sandbox API keys and sandbox events. Existing manual payments continue to work when Stripe is unconfigured.

1. Bind a restricted **sandbox** key to `WORKSTEAD_STRIPE_KEY` using the host's secret store. Grant the minimum Stripe access needed for Accounts v2 and Account Links, Checkout Sessions, and retrieving PaymentIntents with charge details. Grant connected-account read access to Charges and Refunds and Payment Disputes for reconciliation.
2. Route the customer-facing `/shared/` pages, their `/style.css`, `/stripe/onboarding`, and the Stripe webhook path to the running Workstead server. Set `WORKSTEAD_DOCUMENT_ORIGIN` to the customer-reachable HTTPS origin. The private Codex preview gateway cannot take public webhook requests.
3. Set up a sandbox **Connected accounts** webhook destination at `/api/stripe/webhook`. Select `checkout.session.completed`, `checkout.session.async_payment_succeeded`, `checkout.session.async_payment_failed`, and `checkout.session.expired`. Also select `refund.created`, `refund.updated`, `refund.failed`, `charge.refunded`, `charge.dispute.created`, `charge.dispute.updated`, `charge.dispute.closed`, `charge.dispute.funds_withdrawn`, and `charge.dispute.funds_reinstated`. Bind that destination's signing secret as `WORKSTEAD_STRIPE_WEBHOOK_SECRET`. Restart Workstead after binding both credentials. For local tests, Stripe CLI can forward connected-account events to the local endpoint with `stripe listen --forward-connect-to http://127.0.0.1:3000/api/stripe/webhook`.
4. With the same data directory, run `python server.py stripe-onboard BUSINESS_ID` as the Workstead host operator. Open the one-time Stripe onboarding link and complete sandbox onboarding. Rerun the command to generate a fresh link for the same account. An active card-payments capability is required before opening Checkout.
5. Use **Payment link** on an unpaid invoice or send the invoice through Workstead's Email or Text workflow. Complete Checkout with a Stripe sandbox test payment method. The invoice updates after the signed webhook is processed.

Checkout reserves the outstanding balance while Stripe can still collect it. Manual amounts and invoice edits are available again if the attempt expires or fails, subject to the original invoice rules. Checkout retries reuse the same session. Because Stripe payouts and refunds are external, Stripe payment rows cannot be edited through the manual payment-correction form. Issue refunds or manage disputes in Stripe. Verified webhooks update the invoice and its newly generated PDFs. A successful refund or lost dispute reduces the amount credited, and a won dispute retains or restores the payment credit. Workstead pauses collection during pending refunds or open disputes. It preserves the original payment, previously delivered PDFs, and the invoice lock. Check Stripe event deliveries for failures and retry once permissions or connectivity are restored.

Automated tests use the real Stripe signature verifier and fixture responses for the outbound Stripe API. They do not charge a Stripe account.

## Backups and restore

Stop the Workstead service before taking a backup or restoring so that the account registry and its tenant databases are copied from a consistent, quiescent state. Use an existing private parent directory and a new output path:

```sh
python backups.py backup /srv/workstead/data /srv/workstead-backups/copy-001
python backups.py restore /srv/workstead-backups/copy-001 /srv/workstead/restored-data
```

The commands use SQLite's backup API, verify database and foreign-key integrity, and refuse to overwrite an existing destination. A restore clears sessions. A backup contains customer information and signed-link snapshots. Encrypt it at rest, restrict access, and test restoring it before deployment. Store Stripe keys and webhook signing secrets in the host's secret store separately. After restoring a payment-enabled database, reconcile it against Stripe and replay missing events before accepting new payments for affected invoices.

To respond to a potentially exposed account or link, the host operator can run:

```sh
python server.py revoke-sessions USER_EMAIL
python server.py revoke-document-links BUSINESS_ID DOCUMENT_ID
```

The link command invalidates future use of the document's existing Workstead URLs. Previously downloaded PDFs and Stripe Checkout sessions already opened are outside its scope.

## Production deployment checks

- Use a maintained host and a TLS reverse proxy. Bind the Python origin to loopback or a private network accessible only from that proxy. Keep `WORKSTEAD_INSECURE_HTTP` unset. Set client-aware proxy rate limits, request-size and timeout limits, and redact all `/shared/` paths from access logs. Restrict operator and backup access to least privilege.
- Use a durable local volume for `WORKSTEAD_DATA` and a dedicated unprivileged service account. Protect the database and backup directories from other users. Run one Workstead process for a data directory. Use encrypted storage and scheduled, separately stored backups. The Codex preview is a private test environment.
- Configure a customer-reachable HTTPS origin for document links. Configure a dedicated Stripe Connect webhook signing secret on that deployment and monitor delivery failures. Stripe's sandbox restriction is currently enforced in code. Production payment activation needs a separate review and explicit approval.
- Verify certificate renewal, service restart, disk capacity, rate limiting, log redaction, backup rotation, and restore on the actual host before launch. Review account access, incident response, and any applicable requirements for the customer data you plan to store.
- Install the audited dependency versions in a fresh environment and rerun a vulnerability scan after dependency updates. Keep the OS and Python runtime supported and patched.
