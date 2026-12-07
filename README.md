# Workstead

Less app. More business.

Workstead is a mobile-first customer directory with estimates, invoices, drafts and payment records. Email, Text message and Share pass the PDF to the device’s share sheet when file sharing is supported. Choose a mail or messaging app and enter the recipient shown in Workstead. On other devices, download the PDF and attach it manually using the email or messaging app. Only explicit confirmation records that a document was sent.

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

Workstead uses SQLite without a paid database or messaging dependency. The account database maps authenticated sessions to one business. Each business has a separate SQLite file and connections reject attempts to attach a second database. Keep the entire data directory private to the process account. A new app instance using an empty or ephemeral disk has a separate data store. For backups, stop the process and back up the entire directory, or use a consistent filesystem snapshot that includes SQLite WAL files. Existing data files are opened in place. Keep backups before changing versions or moving to a new host.

## Verify

```sh
python -m unittest discover -s tests -v
```

For the browser workflow, install Python Playwright, Chromium and Poppler’s pdftotext, then run:

```sh
PYTHONPATH=. python tests/browser_workstead.py
```

Both suites use separate temporary databases and test credentials. The Chromium test verifies the generated PDFs, the files passed to the browser share API, the desktop attachment fallback, and explicit sent confirmation. Sending through installed email and messaging apps remains a device-level check.
