"""Relay: a small, browser-isolated recruiting workspace."""

import csv
import hashlib
import io
import json
import os
import re
import secrets
import sqlite3
import tempfile
import uuid
import zipfile
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import click
from flask import (
    Flask, abort, flash, g, make_response, redirect, render_template,
    request, session, url_for,
)

STAGES = ("Prospect", "Contacted", "Screening", "Interviewing", "Offer", "Hired")
PROFILE_FIELDS = ("first_name", "last_name", "email", "company", "position", "url", "connected_on")
TRACKING_FIELDS = ("stage", "follow_up", "notes")
FIELDS = (*PROFILE_FIELDS, *TRACKING_FIELDS)
SNOOZE_DAYS = {"tomorrow": 1, "3days": 3, "week": 7, "2weeks": 14}


def local_today(tz_name):
    """Today's date in the browser's time zone, so follow-ups flip at the user's midnight."""
    if tz_name and len(tz_name) <= 64:
        try:
            return datetime.now(ZoneInfo(tz_name)).date()
        except Exception:
            pass
    return date.today()


def nice_date(value, today=None):
    try:
        day = date.fromisoformat(value)
    except (TypeError, ValueError):
        return value
    label = f"{day:%b} {day.day}"
    return label if today is None or day.year == today.year else f"{label}, {day.year}"
HEADERS = ("First Name", "Last Name", "Email Address", "Company", "Position", "URL",
           "Connected On", "Stage", "Follow Up", "Notes", "Archived")
BACKUP_FORMAT = "relay-backup-v1"
CONTACT_FIELD_LIMIT = 1000
BACKUP_URL_LIMIT = CONTACT_FIELD_LIMIT + len("https://www.") - len("http://")


def profile_url(value):
    value = value.strip()
    if not value:
        return ""
    parsed = urlparse(value)
    if (parsed.scheme not in ("http", "https") or parsed.username or parsed.password
            or parsed.hostname not in ("linkedin.com", "www.linkedin.com")
            or not parsed.path.startswith(("/in/", "/pub/"))):
        raise ValueError("Use a LinkedIn profile URL starting with https://www.linkedin.com/in/.")
    return "https://www.linkedin.com" + parsed.path.rstrip("/")


def clean_contact(values, *, url_limit=CONTACT_FIELD_LIMIT):
    result = {key: str(values.get(key) or "").strip() for key in FIELDS}
    if not result["first_name"] and not result["last_name"]:
        raise ValueError("Add a first or last name.")
    field_limits = {"notes": 20000, "url": url_limit}
    for key, value in result.items():
        if len(normalize_line_endings(value)) > field_limits.get(key, CONTACT_FIELD_LIMIT):
            raise ValueError(f"{key.replace('_', ' ').capitalize()} is too long.")
    result["url"] = profile_url(result["url"])
    result["email"] = result["email"].lower()
    if result["email"] and ("@" not in result["email"] or "\n" in result["email"]):
        raise ValueError("Enter a valid email address.")
    result["stage"] = result["stage"] or "Prospect"
    if result["stage"] not in STAGES:
        raise ValueError("Choose a valid recruiting stage.")
    if result["follow_up"]:
        try:
            result["follow_up"] = date.fromisoformat(result["follow_up"]).isoformat()
        except ValueError:
            raise ValueError("Use a valid follow-up date (YYYY-MM-DD).") from None
    return result


def normalize_line_endings(value):
    return value.replace("\r\n", "\n").replace("\r", "\n")


def identity_keys(contact):
    keys = set()
    if contact["url"]:
        keys.add(("url", contact["url"].casefold()))
    if contact["email"]:
        keys.add(("email", contact["email"].casefold()))
    if not keys:
        keys.add(("name", *(contact[k].casefold() for k in ("first_name", "last_name", "company"))))
    return keys


def read_backup(raw):
    try:
        backup = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        raise ValueError("This file isn't a readable Relay backup. Choose the original .json backup.") from None
    if not isinstance(backup, dict) or backup.get("format") != BACKUP_FORMAT:
        raise ValueError("This file isn't a supported Relay backup. Older Relay CSV exports go under Import connections.")
    rows = backup.get("contacts")
    if not isinstance(rows, list) or not rows:
        raise ValueError("This backup doesn't contain any connections to restore.")
    contacts = []
    for row_number, row in enumerate(rows, 1):
        try:
            if (not isinstance(row, dict) or not all(isinstance(row.get(key), str) for key in FIELDS)
                    or type(row.get("archived")) is not int or row["archived"] not in (0, 1)
                    or row.get("source") not in ("Manual", "LinkedIn import", "Sample")):
                raise ValueError
            for key in FIELDS:
                row[key].encode("utf-8")
            if row["url"] in ("https://www.linkedin.com/in", "https://www.linkedin.com/pub"):
                row = dict(row, url=row["url"] + "/")
            contact = clean_contact(row, url_limit=BACKUP_URL_LIMIT)
        except ValueError:
            raise ValueError(f"Connection {row_number:,} is invalid. Nothing was restored. Try the original backup file.") from None
        contacts.append(dict(contact, archived=row["archived"], source=row["source"]))
    return contacts


def connection_table(content):
    malformed = False
    for delimiter in (",", ";"):
        rows = csv.reader(io.StringIO(content, newline=""), delimiter=delimiter, strict=True)
        try:
            for _, row in zip(range(30), rows):
                headers = [cell.strip().lower() for cell in row]
                if "first name" in headers and "last name" in headers:
                    return headers, list(rows)
        except csv.Error:
            malformed = True
    if malformed:
        raise ValueError("This CSV could not be read. Check the quoting or export the connections table again.")
    raise ValueError("Couldn't find First Name and Last Name columns. Choose LinkedIn's Connections.csv or a Numbers export of that table.")


def read_connections(raw):
    """Accept LinkedIn's preamble, UTF-8 BOM, quoted fields and Relay backups."""
    try:
        content = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ValueError("Save the connections file as a UTF-8 CSV and try again.") from None
    headers, rows = connection_table(content)
    mapping = dict(zip((h.lower() for h in HEADERS), (*FIELDS, "archived")))
    is_backup = any(mapping.get(header) in (*TRACKING_FIELDS, "archived") for header in headers)
    contacts, skipped = [], 0
    data_rows = [row for row in rows if any(cell.strip() for cell in row)]
    if len(data_rows) > 10000:
        raise ValueError("Import up to 10,000 connections at a time.")
    for row in data_rows:
        if len(row) != len(headers):
            skipped += 1
            continue
        values = {mapping[h]: v for h, v in zip(headers, row) if h in mapping}
        # Spreadsheet-safe exports prefix formulas with an apostrophe; restore on round trip.
        values = {k: v[1:] if v.startswith(("'=", "'+", "'-", "'@")) else v
                  for k, v in values.items()}
        try:
            contact = clean_contact(values)
            contact["archived"] = int(values.get("archived", "").lower() in ("1", "true", "yes"))
            contacts.append(contact)
        except ValueError:
            skipped += 1
    if not contacts:
        raise ValueError("No valid connections found. Check the names, profile URLs, and dates in the file.")
    return contacts, skipped, is_backup


def read_numbers(raw):
    """Convert a bounded Numbers archive to the same CSV import pipeline."""
    from numbers_parser import Document

    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            if (len(archive.infolist()) > 3000
                    or sum(item.file_size for item in archive.infolist()) > 64 * 1024 * 1024):
                raise ValueError("This Numbers document is too large. Export its connections table as CSV instead.")
    except zipfile.BadZipFile:
        raise ValueError("This Numbers file couldn't be opened. Export it as CSV in Numbers and try again.") from None
    try:
        with tempfile.TemporaryDirectory(prefix="relay-import-") as folder:
            path = Path(folder) / "connections.numbers"
            path.write_bytes(raw)
            document = Document(str(path))
            for sheet in document.sheets:
                for table in sheet.tables:
                    if table.num_rows > 10030 or table.num_cols > 100:
                        continue
                    rows = table.rows(values_only=True)
                    if any("first name" in [str(v).strip().lower() for v in row]
                           and "last name" in [str(v).strip().lower() for v in row] for row in rows[:30]):
                        output = io.StringIO(newline="")
                        writer = csv.writer(output)
                        for row in rows:
                            writer.writerow([v.isoformat()[:10] if isinstance(v, date) else v for v in row])
                        return read_connections(output.getvalue().encode("utf-8"))
    except ValueError:
        raise
    except Exception:
        raise ValueError("This Numbers file couldn't be read. In Numbers, use File → Export To → CSV and try again.") from None
    raise ValueError("No connections table found. Include First Name and Last Name columns, with up to 10,000 connections.")


def create_app(test_config=None):
    app = Flask(__name__)
    data_dir = Path(os.environ.get("RELAY_DATA_DIR", str(Path.home() / ".local/share/relay")))
    if test_config:
        data_dir = Path(test_config.get("DATA_DIR", data_dir))
    data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    key_file = data_dir / "session.key"
    try:
        fd = os.open(key_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        pass
    else:
        with os.fdopen(fd, "w") as file:
            file.write(secrets.token_hex(32))
    app.config.update(
        SECRET_KEY=key_file.read_text(), DATABASE=str(data_dir / "relay.sqlite3"),
        MAX_CONTENT_LENGTH=4 * 1024 * 1024, SESSION_COOKIE_HTTPONLY=True,
        MAX_BACKUP_SIZE=64 * 1024 * 1024,
        SESSION_COOKIE_SAMESITE="None" if os.environ.get("RELAY_SECURE_COOKIE", "0") == "1" else "Lax",
        PERMANENT_SESSION_LIFETIME=timedelta(days=365),
        SESSION_COOKIE_SECURE=os.environ.get("RELAY_SECURE_COOKIE", "0") == "1",
    )
    if test_config:
        app.config.update(test_config)

    def db():
        if "db" not in g:
            g.db = sqlite3.connect(app.config["DATABASE"], timeout=15)
            g.db.row_factory = sqlite3.Row
            g.db.create_function("casefold", 1, str.casefold, deterministic=True)
            g.db.execute("PRAGMA journal_mode=WAL")
        return g.db

    @app.teardown_appcontext
    def close_db(error=None):
        connection = g.pop("db", None)
        if connection is not None:
            connection.close()

    with app.app_context():
        db().executescript("""
            CREATE TABLE IF NOT EXISTS contacts (
                id TEXT PRIMARY KEY, workspace TEXT NOT NULL,
                first_name TEXT NOT NULL, last_name TEXT NOT NULL,
                email TEXT NOT NULL DEFAULT '', company TEXT NOT NULL DEFAULT '',
                position TEXT NOT NULL DEFAULT '', url TEXT NOT NULL DEFAULT '',
                connected_on TEXT NOT NULL DEFAULT '', stage TEXT NOT NULL DEFAULT 'Prospect',
                follow_up TEXT NOT NULL DEFAULT '', notes TEXT NOT NULL DEFAULT '',
                archived INTEGER NOT NULL DEFAULT 0, source TEXT NOT NULL DEFAULT 'Manual',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS contacts_workspace ON contacts(workspace);
            CREATE INDEX IF NOT EXISTS contacts_list_order
                ON contacts(workspace, archived, updated_at DESC, first_name, last_name, id);
            CREATE TABLE IF NOT EXISTS workspace_invites (
                token_hash TEXT PRIMARY KEY, workspace TEXT NOT NULL,
                expires_on TEXT NOT NULL
            );
        """)

    @app.before_request
    def workspace():
        if request.path.startswith("/static/"):
            return
        if request.endpoint == "restore_backup":
            request.max_content_length = app.config["MAX_BACKUP_SIZE"] + 64 * 1024
        session.permanent = True
        if "workspace" not in session:
            session["workspace"] = secrets.token_hex(32)
            session["csrf"] = secrets.token_hex(32)
        g.workspace = session.get("workspace_id") or hashlib.sha256(session["workspace"].encode()).hexdigest()
        g.today = local_today(request.cookies.get("relay_tz"))
        if request.method == "POST" and not secrets.compare_digest(
                request.form.get("csrf", ""), session.get("csrf", "")):
            abort(400, "This form expired. Reload the page and try again.")

    @app.after_request
    def headers(response):
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self'; "
            "img-src 'self' data:; base-uri 'self'; form-action 'self'; frame-ancestors 'self' https://*.devin.ai"
        )
        if not request.path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    def get_contact(contact_id):
        contact = db().execute("SELECT * FROM contacts WHERE id=? AND workspace=?",
                               (contact_id, g.workspace)).fetchone()
        if contact is None:
            abort(404)
        return contact

    def insert(contact, source):
        contact_id = uuid.uuid4().hex
        columns = ("id", "workspace", *FIELDS, "archived", "source")
        values = (contact_id, g.workspace, *(contact[k] for k in FIELDS),
                  contact.get("archived", 0), source)
        db().execute(f"INSERT INTO contacts ({','.join(columns)}) VALUES ({','.join('?' for _ in columns)})", values)
        return contact_id

    def existing_keys():
        rows = db().execute("SELECT * FROM contacts WHERE workspace=?", (g.workspace,)).fetchall()
        return {key for row in rows for key in identity_keys(row)}

    @app.cli.command("prepare")
    @click.argument("source", type=click.Path(exists=True, dir_okay=False))
    @click.option("--base-url", required=True, help="The deployed HTTPS App URL.")
    @click.option("--output", required=True, type=click.Path(), help="Private file outside Git for the one-use access link.")
    def prepare(source, base_url, output):
        """Privately preload a workspace and write its one-use activation link."""
        raw = Path(source).read_bytes()
        if len(raw) > app.config["MAX_CONTENT_LENGTH"]:
            raise click.ClickException("File is larger than 4 MB.")
        try:
            contacts, skipped, _ = read_numbers(raw) if source.lower().endswith(".numbers") else read_connections(raw)
        except ValueError as error:
            raise click.ClickException(str(error)) from None
        workspace_secret = secrets.token_hex(32)
        token = secrets.token_urlsafe(32)
        g.workspace = hashlib.sha256(workspace_secret.encode()).hexdigest()
        keys = set()
        imported = 0
        for contact in contacts:
            contact_keys = identity_keys(contact)
            if keys & contact_keys:
                continue
            insert(contact, "LinkedIn import")
            keys.update(contact_keys)
            imported += 1
        db().execute("INSERT INTO workspace_invites VALUES (?,?,?)", (
            hashlib.sha256(token.encode()).hexdigest(), "id:" + g.workspace,
            (date.today() + timedelta(days=7)).isoformat()))
        destination = Path(output).expanduser()
        # Never print the capability link to logs or commit it to the repository.
        fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as file:
            file.write(f"# Your Relay recruiting workspace\n\n[Open your prepared workspace]({base_url.rstrip('/')}/open/{token})\n\n")
            file.write(f"{imported:,} connections are ready. Click **Open my workspace** to link them to your browser. This private, one-use link expires in seven days; do not forward it.\n\n")
            file.write("After activation, use the normal Relay app link in the same browser. Export a backup before clearing cookies or changing browsers.\n")
        db().commit()
        click.echo(f"Prepared {imported} connections; {len(contacts) - imported} duplicates and {skipped} invalid rows skipped. Access link written to the private output file.")

    @app.route("/open/<token>", methods=["GET", "POST"])
    def open_workspace(token):
        token_hash = hashlib.sha256(token.encode()).hexdigest()
        invite = db().execute("SELECT * FROM workspace_invites WHERE token_hash=? AND expires_on>=?",
                              (token_hash, date.today().isoformat())).fetchone()
        if not invite:
            return render_template("error.html", message="This private access link has expired or was already used. If you activated it, open Relay in the same browser."), 404
        if request.method != "POST":
            return render_template("open.html")
        # Consume atomically, so a link can never claim two browsers concurrently.
        result = db().execute("DELETE FROM workspace_invites WHERE token_hash=?", (token_hash,))
        if result.rowcount != 1:
            abort(400, "This workspace has already been opened.")
        # Keep any contacts already created in this browser instead of stranding
        # their only workspace credential when activating the imported network.
        destination = (invite["workspace"][3:] if invite["workspace"].startswith("id:")
                       else hashlib.sha256(invite["workspace"].encode()).hexdigest())
        if destination != g.workspace:
            db().execute("UPDATE contacts SET workspace=? WHERE workspace=?", (destination, g.workspace))
        db().commit()
        session["workspace_id"] = destination
        session["csrf"] = secrets.token_hex(32)
        flash("Your imported connections are ready. Welcome to your workspace.", "success")
        return redirect(url_for("index"))

    @app.template_filter("nice_date")
    def nice_date_filter(value):
        return nice_date(value, g.get("today"))

    @app.template_filter("days_overdue")
    def days_overdue(value):
        try:
            return (g.today - date.fromisoformat(value)).days
        except (TypeError, ValueError):
            return 0

    def list_state(params):
        view = params.get("view", "all")
        if view not in ("all", "followups", "archived"):
            view = "all"
        stage = params.get("stage", "")
        page_number = re.fullmatch(r"([+-]?[0-9]+)(?:\.0+)?", params.get("page", "1").strip())
        try:
            page = max(1, int(page_number[1])) if page_number else 1
        except ValueError:
            page = 1
        return dict(view=view, q=params.get("q", "").strip(), stage=stage if stage in STAGES else "",
                    layout="board" if params.get("layout") == "board" else "list", page=page)

    due_filter = "follow_up != '' AND follow_up <= ? AND stage != 'Hired'"

    @app.get("/")
    def index():
        return render_index(request.args)

    def render_index(args, draft=None, status=200):
        state = list_state(args)
        view, query, stage, layout = (state[key] for key in ("view", "q", "stage", "layout"))
        today = g.today.isoformat()
        where = "workspace=? AND archived=?"
        params = [g.workspace, int(view == "archived")]
        if view == "followups":
            where += " AND " + due_filter
            params.append(today)
        search = """ AND instr(casefold(first_name || ' ' || last_name || ' ' || company
                     || ' ' || position || ' ' || email || ' ' || notes), ?) > 0"""
        if query:
            where += search
            params.append(query.casefold())
        connection = db()
        stage_counts = dict.fromkeys(STAGES, 0)
        stage_counts.update(connection.execute(f"SELECT stage, count(*) FROM contacts WHERE {where} GROUP BY stage", params))
        filtered_count = stage_counts[stage] if stage else sum(stage_counts.values())
        if stage:
            where += " AND stage=?"
            params.append(stage)
        per_page = 60 if layout == "board" else 50
        pages = max(1, (filtered_count + per_page - 1) // per_page)
        page = min(state["page"], pages)
        offset = (page - 1) * per_page
        order = "updated_at DESC, first_name, last_name, id"
        if view == "followups":
            order = "follow_up, " + order
        contacts = connection.execute(f"""
            SELECT id, first_name, last_name, email, company, position, url, connected_on, stage, follow_up, source,
                   substr(notes, 1, 300) AS notes
            FROM contacts WHERE {where} ORDER BY {order} LIMIT ? OFFSET ?
        """, (*params, per_page, offset)).fetchall()
        stats = connection.execute(f"""
            SELECT count(CASE WHEN archived=0 THEN 1 END) AS total,
                   count(CASE WHEN archived=0 AND {due_filter} THEN 1 END) AS due_count,
                   count(CASE WHEN archived=0 AND stage IN ('Contacted','Screening','Interviewing','Offer') THEN 1 END) AS conversations,
                   count(CASE WHEN archived=0 AND stage='Hired' THEN 1 END) AS hired,
                   count(CASE WHEN archived=1 THEN 1 END) AS archived_count,
                   count(CASE WHEN source='Sample' THEN 1 END) AS has_demo
            FROM contacts WHERE workspace=?
        """, (today, g.workspace)).fetchone()
        upcoming, upcoming_total = [], 0
        if view == "followups":
            upcoming_where = "workspace=? AND archived=0 AND stage != 'Hired' AND follow_up > ? AND follow_up <= ?"
            upcoming_params = [g.workspace, today, (g.today + timedelta(days=7)).isoformat()]
            if query:
                upcoming_where += search
                upcoming_params.append(query.casefold())
            if stage:
                upcoming_where += " AND stage=?"
                upcoming_params.append(stage)
            upcoming = connection.execute(f"""
                SELECT id, first_name, last_name, company, position, stage, follow_up FROM contacts
                WHERE {upcoming_where} ORDER BY follow_up, first_name, last_name, id LIMIT 50
            """, upcoming_params).fetchall()
            upcoming_total = connection.execute(f"SELECT COUNT(*) FROM contacts WHERE {upcoming_where}",
                                                upcoming_params).fetchone()[0]
        selected = get_contact(args["person"]) if args.get("person") else None
        return render_template("index.html", contacts=contacts, selected=selected, stages=STAGES,
                               view=view, query=query, stage=stage, layout=layout, today=today,
                               filtered_count=filtered_count, stage_counts=stage_counts,
                               page=page, pages=pages, offset=offset, upcoming=upcoming, upcoming_total=upcoming_total,
                               draft=draft, log_mode=bool(args.get("log")),
                               has_contacts=bool(stats["total"] or stats["archived_count"]), **dict(stats)), status

    @app.post("/contacts")
    def add_contact():
        try:
            contact = clean_contact(request.form)
            if identity_keys(contact) & existing_keys():
                raise ValueError("This connection is already in your workspace.")
        except ValueError as error:
            flash(str(error), "error")
            return redirect(url_for("index", dialog="add"))
        contact_id = insert(contact, "Manual")
        db().commit()
        flash("Connection added.", "success")
        return redirect(url_for("index", person=contact_id))

    @app.post("/contacts/<contact_id>")
    def update_contact(contact_id):
        previous = get_contact(contact_id)
        state = list_state(request.args)
        try:
            contact = clean_contact(request.form)
        except ValueError as error:
            flash(str(error), "error")
            return redirect(url_for("index", person=contact_id, **state))
        if contact["stage"] == request.form.get("original_stage"):
            del contact["stage"]
        for field in contact:
            if normalize_line_endings(contact[field]) == normalize_line_endings(previous[field]):
                contact[field] = previous[field]
        db().execute(f"UPDATE contacts SET {','.join(k + '=?' for k in contact)}, updated_at=CURRENT_TIMESTAMP WHERE id=? AND workspace=?",
                     (*contact.values(), contact_id, g.workspace))
        db().commit()
        flash("Changes saved.", "success")
        return redirect(url_for("index", person=contact_id, **state))

    @app.post("/contacts/<contact_id>/archive")
    def archive_contact(contact_id):
        contact = get_contact(contact_id)
        db().execute("UPDATE contacts SET archived=?, updated_at=CURRENT_TIMESTAMP WHERE id=? AND workspace=?",
                     (int(not contact["archived"]), contact_id, g.workspace))
        db().commit()
        flash("Connection restored." if contact["archived"] else "Connection archived. Find it in Archive.", "success")
        return redirect(url_for("index", **list_state(request.args)))

    def next_follow_up(choice, contact):
        if choice in SNOOZE_DAYS:
            return (g.today + timedelta(days=SNOOZE_DAYS[choice])).isoformat()
        if choice == "none":
            return ""
        if choice == "date":
            try:
                return date.fromisoformat(request.form.get("next_date", "")).isoformat()
            except ValueError:
                raise ValueError("Pick a valid follow-up date.") from None
        if choice in ("", "keep"):
            return contact["follow_up"]
        raise ValueError("Choose when to follow up next.")

    def follow_up_message(name, follow_up):
        return f"{name} is off your follow-ups for now." if not follow_up else f"Next follow-up with {name}: {nice_date(follow_up, g.today)}."

    @app.post("/contacts/<contact_id>/log")
    def log_conversation(contact_id):
        contact = get_contact(contact_id)
        state = list_state(request.args)
        note = request.form.get("note", "").strip()
        stage = request.form.get("stage") or contact["stage"]
        entry = f"{nice_date(g.today.isoformat())}, {g.today.year} — {note}" if note else ""
        try:
            follow_up = next_follow_up(request.form.get("next", "keep"), contact)
            if stage not in STAGES:
                raise ValueError("Choose a valid recruiting stage.")
            if not note and follow_up == contact["follow_up"] and stage == contact["stage"]:
                raise ValueError("Write a quick note or choose a next follow-up.")
            if entry and len(contact["notes"]) + len(entry) + 2 > 20000:
                raise ValueError("Notes are too long. Trim older notes in Edit details first.")
        except ValueError as error:
            draft = {"note": note, "next": request.form.get("next", "keep"), "next_date": request.form.get("next_date", ""),
                     "stage": stage, "error": str(error)}
            return render_index({**{k: str(v) for k, v in state.items()}, "person": contact_id, "log": "1"}, draft, 400)
        db().execute("UPDATE contacts SET notes=CASE WHEN ?='' THEN notes WHEN notes='' THEN ? ELSE ? || char(10) || char(10) || notes END, "
                     "follow_up=?, stage=?, updated_at=CURRENT_TIMESTAMP WHERE id=? AND workspace=?",
                     (entry, entry, entry, follow_up, stage, contact_id, g.workspace))
        db().commit()
        name = f"{contact['first_name']} {contact['last_name']}".strip()
        flash(("Note saved. " if note else "") + follow_up_message(name, follow_up), "success")
        return redirect(url_for("index", **state))

    @app.post("/contacts/<contact_id>/follow-up")
    def reschedule(contact_id):
        contact = get_contact(contact_id)
        state = list_state(request.args)
        try:
            follow_up = next_follow_up(request.form.get("next", ""), contact)
        except ValueError as error:
            flash(str(error), "error")
            return redirect(url_for("index", **state))
        db().execute("UPDATE contacts SET follow_up=?, updated_at=CURRENT_TIMESTAMP WHERE id=? AND workspace=?",
                     (follow_up, contact_id, g.workspace))
        db().commit()
        flash(follow_up_message(f"{contact['first_name']} {contact['last_name']}".strip(), follow_up), "success")
        return redirect(url_for("index", **state))

    @app.post("/contacts/stage")
    def move_contacts():
        state = list_state(request.args)
        ids = request.form.getlist("contact_id")
        stage = request.form.get("target_stage")
        if not 1 <= len(ids) <= 50 or stage not in STAGES:
            flash("Select connections on this page and choose a stage.", "error")
        else:
            placeholders = ",".join("?" for _ in ids)
            cursor = db().execute(f"""
                UPDATE contacts SET stage=?, updated_at=CURRENT_TIMESTAMP
                WHERE workspace=? AND archived=0 AND stage != ? AND id IN ({placeholders})
            """, (stage, g.workspace, stage, *ids))
            db().commit()
            count = cursor.rowcount
            if count:
                flash(f"Moved {count} connection{'s' if count != 1 else ''} to {stage}.", "success")
            else:
                flash("No selected connections needed a stage change.", "error")
        return redirect(url_for("index", **state))

    @app.post("/import")
    def import_contacts():
        file = request.files.get("file")
        try:
            if not file or not file.filename:
                raise ValueError("Choose a connections CSV or Apple Numbers file to import.")
            raw = file.read()
            contacts, skipped, is_backup = read_numbers(raw) if file.filename.lower().endswith(".numbers") else read_connections(raw)
        except ValueError as error:
            flash(str(error), "error")
            return redirect(url_for("index", dialog="import"))
        urls_by_email, emails_without_url = {}, set()
        if not is_backup:
            for contact in contacts:
                email = contact["email"].casefold()
                if not email:
                    continue
                if contact["url"]:
                    urls_by_email.setdefault(email, set()).add(contact["url"].casefold())
                else:
                    emails_without_url.add(email)
        disputed_emails = {email for email, urls in urls_by_email.items() if len(urls) > 1}

        connection = db()
        connection.execute("BEGIN IMMEDIATE")
        existing = {}
        for row in connection.execute("SELECT * FROM contacts WHERE workspace=?", (g.workspace,)):
            for key in identity_keys(row):
                existing.setdefault(key, {})[row["id"]] = row

        imported = updated = duplicates = conflicts = 0
        seen_keys, matched_ids = set(), set()
        for contact in contacts:
            contact_keys = identity_keys(contact)
            matches = {row_id: row for key in contact_keys for row_id, row in existing.get(key, {}).items()}
            if is_backup and matches:
                duplicates += 1
                continue
            if len(matches) > 1:
                conflicts += 1
                continue
            row = next(iter(matches.values()), None)
            if contact["email"].casefold() in disputed_emails:
                if row is None or not contact["url"] or not contact_keys <= identity_keys(row):
                    conflicts += 1
                    continue
            if row is not None and row["url"] and contact["url"] and row["url"].casefold() != contact["url"].casefold():
                conflicts += 1
                continue
            if seen_keys & contact_keys or matches.keys() & matched_ids:
                duplicates += 1
                continue
            seen_keys.update(contact_keys)
            if row is None:
                insert(contact, "LinkedIn import")
                imported += 1
                continue
            matched_ids.add(row["id"])
            seen_keys.update(identity_keys(row))
            changes = {key: contact[key] for key in PROFILE_FIELDS if contact[key] and contact[key] != row[key]}
            if row["email"].casefold() in emails_without_url:
                changes.pop("email", None)
            if not changes:
                duplicates += 1
                continue
            connection.execute(
                f"UPDATE contacts SET {','.join(key + '=?' for key in changes)}, updated_at=CURRENT_TIMESTAMP WHERE id=? AND workspace=?",
                (*changes.values(), row["id"], g.workspace),
            )
            updated += 1
        connection.commit()
        summary = (
            f"Imported {imported} connection{'s' if imported != 1 else ''}. "
            f"Updated {updated}. {duplicates} already in your workspace or repeated in this file. "
            f"{skipped} invalid row{'s' if skipped != 1 else ''} skipped."
        )
        if conflicts:
            summary += f" Skipped {conflicts} with conflicting profiles or emails."
        if duplicates or updated or conflicts:
            summary += " Your recruiting progress was kept."
        flash(summary, "success")
        return redirect(url_for("index"))

    @app.get("/export")
    def export_contacts():
        output = io.StringIO(newline="")
        writer = csv.writer(output)
        writer.writerow(HEADERS)
        for contact in db().execute("SELECT * FROM contacts WHERE workspace=? ORDER BY created_at, id", (g.workspace,)):
            values = [contact[k] for k in FIELDS] + [str(contact["archived"])]
            # Avoid spreadsheet formula execution in downloaded CSVs.
            writer.writerow(["'" + v if v.lstrip().startswith(("=", "+", "-", "@")) else v for v in values])
        response = make_response("\ufeff" + output.getvalue())
        response.headers["Content-Type"] = "text/csv; charset=utf-8"
        response.headers["Content-Disposition"] = 'attachment; filename="relay-connections.csv"'
        return response

    @app.get("/backup")
    def download_backup():
        rows = db().execute(
            "SELECT * FROM contacts WHERE workspace=? ORDER BY created_at, id", (g.workspace,)
        )
        contacts = [{key: row[key] for key in (*FIELDS, "archived", "source")} for row in rows]
        if not contacts:
            return backup_error("This workspace has no connections to back up.")
        response = app.json.response(format=BACKUP_FORMAT, contacts=contacts)
        if response.content_length > app.config["MAX_BACKUP_SIZE"]:
            return backup_error("This workspace is too large for a restorable download. No file was downloaded. Keep your cookies and ask the server administrator for a full server backup.")
        response.headers["Content-Disposition"] = 'attachment; filename="relay-backup.json"'
        return response

    @app.post("/backup/restore")
    def restore_backup():
        file = request.files.get("file")
        try:
            if not file or not file.filename:
                raise ValueError("Choose a Relay .json backup to restore.")
            limit = app.config["MAX_BACKUP_SIZE"]
            raw = file.read(limit + 1)
            if len(raw) > limit:
                raise ValueError("This backup is too large to restore.")
            contacts = read_backup(raw)
            connection = db()
            with connection:
                connection.execute("BEGIN IMMEDIATE")
                if connection.execute("SELECT 1 FROM contacts WHERE workspace=?", (g.workspace,)).fetchone():
                    raise ValueError("Restore into an empty workspace. Open Relay in a private window or another browser.")
                for contact in contacts:
                    insert(contact, contact["source"])
        except ValueError as error:
            return backup_error(str(error))
        count = len(contacts)
        flash(f"Restored {count:,} connection{'s' if count != 1 else ''} from your backup.", "success")
        return redirect(url_for("index"))

    def backup_error(message):
        flash(message, "backup-error")
        return redirect(url_for("index", dialog="backup"))

    @app.post("/sample")
    def sample():
        if db().execute("SELECT 1 FROM contacts WHERE workspace=?", (g.workspace,)).fetchone():
            return redirect(url_for("index"))
        examples = [
            ("Maya", "Chen", "Northstar", "Senior product designer", "Interviewing", -1, "Discussed design systems experience. Share the role brief before the next conversation."),
            ("Alex", "Rivera", "Forma", "Staff software engineer", "Contacted", 0, "Interested in infrastructure and developer experience roles."),
            ("Jordan", "Taylor", "Linear Labs", "Engineering manager", "Screening", 2, "Schedule a 30-minute introduction next week."),
            ("Priya", "Shah", "Evergreen", "Product manager", "Prospect", None, "Strong background in B2B products."),
            ("Sam", "Morgan", "Aperture", "Frontend engineer", "Offer", 3, "Follow up on offer questions."),
            ("Emma", "Wilson", "Orbit", "Talent partner", "Hired", None, "Start date confirmed."),
            ("Daniel", "Park", "Northstar", "Data scientist", "Prospect", None, ""),
        ]
        for first, last, company, position, stage, offset, notes in examples:
            insert(clean_contact(dict(first_name=first, last_name=last, company=company,
                                      position=position, stage=stage, notes=notes,
                                      follow_up=(g.today + timedelta(days=offset)).isoformat() if offset is not None else "")), "Sample")
        db().commit()
        flash("Sample connections added. These are fictional people; remove them whenever you're ready.", "success")
        return redirect(url_for("index"))

    @app.post("/sample/clear")
    def clear_sample():
        db().execute("DELETE FROM contacts WHERE workspace=? AND source='Sample'", (g.workspace,))
        db().commit()
        flash("Sample connections removed. Your own connections are unchanged.", "success")
        return redirect(url_for("index"))

    @app.errorhandler(413)
    def too_large(error):
        if request.endpoint == "restore_backup":
            return backup_error("This backup is too large to restore.")
        return render_template("error.html", message="This file is too large. Choose a CSV or Numbers file smaller than 4 MB."), 413

    @app.errorhandler(400)
    @app.errorhandler(404)
    def bad_request(error):
        return render_template("error.html", message=error.description), error.code

    return app


if __name__ == "__main__":
    from waitress import serve
    serve(create_app(), host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))
