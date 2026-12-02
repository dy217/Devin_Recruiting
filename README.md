# Relay — LinkedIn recruiting tracker

Recruiting use cases in Devin.

A focused personal recruiting workspace for the connections you already know.
Import LinkedIn's connections CSV or Apple Numbers file, search your network, track six recruiting
stages, save notes, and schedule follow-ups. List and pipeline board views share
the same records. Includes fictional sample data to try without an export.

## Run locally

Python 3.10 or newer is required; no Node or frontend build step is needed.

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python app.py
```

Open http://localhost:8000. The server uses Waitress, not Flask's development
server. Set `PORT` to change the port. Run tests with `.venv/bin/python -m pytest`.
There are no pre-commit hooks in this repository.

## Import your LinkedIn connections

1. Open [LinkedIn's data download settings](https://www.linkedin.com/mypreferences/d/download-my-data).
2. Select **Connections** under “Get a copy of your data” and request the archive.
3. When LinkedIn emails you, download and unzip it.
4. In Relay, click **Import connections** and select **Connections.csv**.

The importer accepts Apple Numbers files and UTF-8 CSVs with commas or
semicolons, including LinkedIn's preamble, a BOM, and quoted multiline fields.
It imports names, profile URLs, email (when available), company, role, and
connected date. Limits: 4 MB per request and 10,000 data rows.

Reimporting a connections export adds new people and refreshes nonblank profile
details for matches by LinkedIn URL or email. When neither is available, a
matching name and company is required. Repeated, invalid, and conflicting rows
are skipped with counts. Existing notes, stages, follow-ups, and archive status
stay intact, and contacts omitted from the file are not removed. Relay does not
connect to or scrape LinkedIn and never asks for your LinkedIn credentials.

## Data, privacy, and backups

- SQLite and the persistent session signing key live in `~/.local/share/relay`,
  outside the repository. Set `RELAY_DATA_DIR` to use a different durable folder.
- A signed, HttpOnly cookie identifies this browser's workspace (SameSite=Lax for
  local HTTP; Secure + SameSite=None for authenticated HTTPS app embeds).
  Different browsers get separate workspaces. This is not a multi-device account
  or a full authentication system. Keep the hosted app behind Devin's sign-in
  proxy; do not expose it on the public internet as an authenticated SaaS.
- Production HTTPS deployments must set `RELAY_SECURE_COOKIE=1`. Leave it unset
  for local HTTP. Every write checks a CSRF token and scopes queries to the
  current workspace. Pages are not cached. External profiles are restricted to
  LinkedIn URLs, and user content is escaped.
- **Backups → Download backup (.json)** saves your pipeline, including archived
  records, notes, stages, and follow-up dates. The file contains private contact
  data. Keep it somewhere safe and download a new copy after important changes.
- Clearing cookies or changing browsers opens an empty workspace; it doesn't
  delete old data from the server, but Relay can't automatically reconnect to
  the old workspace without its cookie. Choose **Restore a backup** in the empty
  workspace to recover the data in your last download. Restoring never
  overwrites existing connections. Relay refuses to download a JSON backup that
  exceeds the 64 MB restore limit. In that case keep the current browser
  cookies and ask the server administrator to create a full server backup. To
  back up the complete server, stop it and copy the entire data directory
  (including `session.key`).
- **Export spreadsheet CSV** is for spreadsheets and escapes formulas. Older
  Relay CSV exports can still be used through **Import connections**, which
  skips duplicates without updating your existing records. Use the JSON backup
  for an exact copy of the pipeline.
- Archive is reversible. Sample removal deletes only fictional sample records.
  Follow-ups show today and overdue contacts, excluding archived and hired people.
  Dates use the server's calendar date. No email reminders are sent.

## Deploy

```sh
RELAY_SECURE_COOKIE=1 PORT=8000 .venv/bin/python app.py
```

Serve behind an HTTPS authenticating proxy. A Devin App deployment is managed by
its Devin session: visits wake a sleeping session, but archiving/ending the
managing session (or its parent) takes the app offline.

To privately prepare an owner's workspace from a supplied file, run:

```sh
.venv/bin/flask --app app:create_app prepare /private/path/Connections.numbers \
  --base-url https://your-app-url --output /private/path/relay-access.md
```

Deliver that private access document only to the owner. The one-use link expires
in seven days and requires a confirmation POST, so link scanners cannot consume
it. It is never printed to server logs by the preparation command. Never commit
the source file, database, or access document. All test fixtures are synthetic.

## Design

No existing brand assets were available in this empty repository. Relay uses
the workbench layout, neutral surfaces, blue primary actions, a custom network
icon, and locally hosted Inter (SIL Open Font License included in `static/`).
The responsive interface works on mobile and desktop, with keyboard-accessible
dialogs, visible focus states, and a focus-trapped connection editor.
