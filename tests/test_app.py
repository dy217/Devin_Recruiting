import csv
import io
import json
import sqlite3
from datetime import date, timedelta
from urllib.parse import parse_qs, urlsplit

import pytest

from app import create_app, read_connections


@pytest.fixture
def app(tmp_path):
    return create_app({"TESTING": True, "DATA_DIR": tmp_path})


@pytest.fixture
def client(app):
    client = app.test_client()
    client.get("/")
    return client


def post(client, path, data=None, follow_redirects=True):
    with client.session_transaction() as session:
        token = session["csrf"]
    return client.post(path, data={"csrf": token, **(data or {})}, follow_redirects=follow_redirects)


def records(app):
    with sqlite3.connect(app.config["DATABASE"]) as connection:
        connection.row_factory = sqlite3.Row
        return [dict(row) for row in connection.execute("SELECT * FROM contacts")]


def test_empty_workspace_and_sample_lifecycle(client, app):
    assert b"Your network, with a next step." in client.get("/").data
    response = post(client, "/sample")
    assert response.status_code == 200
    assert b"Maya Chen" in response.data
    assert len(records(app)) == 7
    post(client, "/sample")
    assert len(records(app)) == 7
    post(client, "/contacts", {"first_name": "Real", "last_name": "Connection"})
    response = post(client, "/sample/clear")
    assert [row["first_name"] for row in records(app)] == ["Real"]
    assert b"Maya Chen" not in response.data


def test_linkedin_preamble_bom_and_quoted_multiline():
    raw = '\ufeffNotes:\nConnections exported by LinkedIn\n\nFirst Name,Last Name,URL,Email Address,Company,Position,Connected On\nMaya,Chen,https://www.linkedin.com/in/maya-chen/,MAYA@example.com,"Acme, Inc.","Engineer\nand designer",01 Dec 2026\n'
    contacts, skipped, _ = read_connections(raw.encode())
    assert skipped == 0
    assert contacts[0]["company"] == "Acme, Inc."
    assert contacts[0]["position"] == "Engineer\nand designer"
    assert contacts[0]["email"] == "maya@example.com"
    assert contacts[0]["url"] == "https://www.linkedin.com/in/maya-chen"


def test_import_deduplicates_and_preserves_notes(client, app):
    raw = b"First Name,Last Name,URL,Email Address,Company\nMaya,Chen,https://www.linkedin.com/in/maya,maya@example.com,Acme\nMaya,Chen,https://www.linkedin.com/in/maya/,maya@example.com,Acme\n"
    response = post(client, "/import", {"file": (io.BytesIO(raw), "Connections.csv")})
    assert b"Imported 1 connection." in response.data
    assert b"1 already in your workspace" in response.data
    contact = records(app)[0]
    post(client, f'/contacts/{contact["id"]}', {**contact, "stage": "Interviewing", "notes": "Keep this note"})
    post(client, "/import", {"file": (io.BytesIO(raw), "Connections.csv")})
    assert len(records(app)) == 1
    assert records(app)[0]["notes"] == "Keep this note"
    assert records(app)[0]["stage"] == "Interviewing"


def test_numbers_csv_handles_semicolons_and_old_mac_line_endings(client, app):
    raw = (
        '\ufeffConnections table\rFirst Name;Last Name;URL;Email Address;Company;Position;Connected On;Extra\r'
        'Léo;Example;;;“Example”;"Head of ""Product""; Design";4/12/24;ignored\r'
        'Léo;Example;;;“Example”;"Head of ""Product""; Design";4/12/24;ignored\r'
        ';;;;No name;;;\r;;;;;;;\r'
    )
    response = post(client, "/import", {"file": (io.BytesIO(raw.encode()), "Numbers export.csv")})
    assert b"Imported 1 connection." in response.data
    assert b"1 already in your workspace or repeated in this file" in response.data
    assert b"1 invalid row skipped." in response.data
    contact, = records(app)
    assert contact["first_name"] == "Léo"
    assert contact["position"] == 'Head of "Product"; Design'
    assert contact["connected_on"] == "4/12/24"


def test_reimport_refreshes_profiles_without_overwriting_progress_or_removing_contacts(client, app):
    header = b"First Name,Last Name,URL,Email Address,Company,Position\n"
    initial = header + (
        b"Ava,Fable,https://www.linkedin.com/in/ava,ava@example.test,Old Lab,Engineer\n"
        b"Noor,Fiction,,,Paper Work,Designer\n"
    )
    post(client, "/import", {"file": (io.BytesIO(initial), "Connections.csv")})
    ava = next(contact for contact in records(app) if contact["first_name"] == "Ava")
    path = f'/contacts/{ava["id"]}'
    post(client, path, {**ava, "stage": "Interviewing", "notes": "Keep this", "follow_up": "2026-12-31"})
    post(client, f"{path}/archive")
    fresh = header + (
        b"Ava,Fable,https://www.linkedin.com/in/ava/,,New Lab,Staff Engineer\n"
        b"Ava,Fable,https://www.linkedin.com/in/ava/,,Ignore repeat,Director\n"
        b"Rin,Invented,,rin@example.test,Ink Studio,Strategist\n"
    )
    response = post(client, "/import", {"file": (io.BytesIO(fresh), "Connections.csv")})
    assert b"Imported 1 connection. Updated 1. 1 already in your workspace or repeated in this file." in response.data
    contacts = {contact["first_name"]: contact for contact in records(app)}
    assert contacts.keys() == {"Ava", "Noor", "Rin"}
    assert contacts["Ava"]["id"] == ava["id"]
    assert contacts["Ava"]["company"] == "New Lab"
    assert contacts["Ava"]["position"] == "Staff Engineer"
    assert contacts["Ava"]["email"] == "ava@example.test"
    assert contacts["Ava"]["stage"] == "Interviewing"
    assert contacts["Ava"]["notes"] == "Keep this"
    assert contacts["Ava"]["follow_up"] == "2026-12-31"
    assert contacts["Ava"]["archived"] == 1
    response = post(client, "/import", {"file": (io.BytesIO(fresh), "Connections.csv")})
    assert b"Imported 0 connections. Updated 0. 3 already in your workspace or repeated in this file." in response.data

    backup = (
        b"First Name,Last Name,URL,Company,Notes\n"
        b"Ava,Fable,https://www.linkedin.com/in/ava,Backup Lab,Old notes\n"
    )
    response = post(client, "/import", {"file": (io.BytesIO(backup), "relay-connections.csv")})
    assert b"Imported 0 connections. Updated 0." in response.data
    assert next(contact for contact in records(app) if contact["first_name"] == "Ava") == contacts["Ava"]


def test_reimport_skips_conflicting_identities(client, app):
    header = b"First Name,Last Name,URL,Email Address,Company\n"
    initial = header + (
        b"Ava,Fable,https://www.linkedin.com/in/ava,ava@example.test,Old Lab\n"
        b"Rin,Invented,https://www.linkedin.com/in/rin,rin@example.test,Ink Studio\n"
    )
    post(client, "/import", {"file": (io.BytesIO(initial), "Connections.csv")})
    original = records(app)
    conflicts = header + (
        b"Ava,Fable,https://www.linkedin.com/in/ava,rin@example.test,Other Lab\n"
        b"Kate,Example,https://www.linkedin.com/in/kate,ava@example.test,Other Lab\n"
    )
    response = post(client, "/import", {"file": (io.BytesIO(conflicts), "Connections.csv")})
    assert b"Skipped 2 with conflicting profiles or emails." in response.data
    assert records(app) == original


@pytest.mark.parametrize("reverse", [False, True])
def test_reimport_rejects_an_email_claimed_by_distinct_profiles(client, app, reverse):
    header = b"First Name,Last Name,URL,Email Address,Company\n"
    initial = header + b"Ava,Fable,https://www.linkedin.com/in/ava,ava@example.test,Old Lab\n"
    post(client, "/import", {"file": (io.BytesIO(initial), "Connections.csv")})
    original = records(app)
    rows = [
        b"Ava,Fable,https://www.linkedin.com/in/ava,shared@example.test,New Lab\n",
        b"Rin,Invented,https://www.linkedin.com/in/rin,shared@example.test,Ink Studio\n",
    ]
    raw = header + b"".join(reversed(rows) if reverse else rows)
    response = post(client, "/import", {"file": (io.BytesIO(raw), "Connections.csv")})
    assert b"Skipped 2 with conflicting profiles or emails." in response.data
    assert records(app) == original


@pytest.mark.parametrize("reverse", [False, True])
def test_reimport_refreshes_the_saved_owner_of_a_disputed_email(client, app, reverse):
    header = b"First Name,Last Name,URL,Email Address,Company,Position\n"
    initial = header + b"Ava,Fable,https://www.linkedin.com/in/ava,ava@example.test,Old Lab,Engineer\n"
    post(client, "/import", {"file": (io.BytesIO(initial), "Connections.csv")})
    original, = records(app)
    rows = [
        b"Ava,Fable,https://www.linkedin.com/in/ava,ava@example.test,New Lab,Staff Engineer\n",
        b"Rin,Invented,https://www.linkedin.com/in/rin,ava@example.test,Ink Studio,Designer\n",
    ]
    raw = header + b"".join(reversed(rows) if reverse else rows)
    response = post(client, "/import", {"file": (io.BytesIO(raw), "Connections.csv")})
    refreshed, = records(app)
    assert refreshed["company"] == "New Lab"
    assert refreshed["position"] == "Staff Engineer"
    assert refreshed["id"] == original["id"]
    assert b"Imported 0 connections. Updated 1." in response.data
    assert b"Skipped 1 with conflicting profiles or emails." in response.data


def test_reimport_does_not_split_a_profile_when_the_file_also_uses_its_old_email(client, app):
    header = b"First Name,Last Name,URL,Email Address,Company\n"
    initial = header + b"Ava,Fable,https://www.linkedin.com/in/ava,old@example.test,Old Lab\n"
    post(client, "/import", {"file": (io.BytesIO(initial), "Connections.csv")})
    contact, = records(app)
    post(client, f'/contacts/{contact["id"]}', {**contact, "stage": "Interviewing", "notes": "Keep this"})
    raw = header + (
        b"Ava,Fable,https://www.linkedin.com/in/ava,new@example.test,New Lab\n"
        b"Ava,Fable,,old@example.test,Old Lab\n"
    )
    post(client, "/import", {"file": (io.BytesIO(raw), "Connections.csv")})
    only_contact, = records(app)
    assert only_contact["company"] == "New Lab"
    post(client, "/import", {"file": (io.BytesIO(raw), "Connections.csv")})
    assert records(app) == [only_contact]
    assert only_contact["id"] == contact["id"]
    assert only_contact["email"] == "old@example.test"
    assert only_contact["notes"] == "Keep this"
    assert only_contact["stage"] == "Interviewing"

    unambiguous = header + b"Ava,Fable,https://www.linkedin.com/in/ava,new@example.test,New Lab\n"
    post(client, "/import", {"file": (io.BytesIO(unambiguous), "Connections.csv")})
    refreshed, = records(app)
    assert refreshed["id"] == contact["id"]
    assert refreshed["email"] == "new@example.test"


@pytest.mark.parametrize("raw", [b"not,a,connections,file", b"\xff\xfe", b'First Name,Last Name\n"unterminated,field', b"First Name,Last Name\n,\n"])
def test_bad_imports_are_friendly_and_atomic(client, app, raw):
    response = post(client, "/import", {"file": (io.BytesIO(raw), "bad.csv")})
    assert response.status_code == 200
    assert b'notice error' in response.data
    import_dialog = response.data.split(b'<dialog id="import-dialog"', 1)[1].split(b"</dialog>", 1)[0]
    assert b'data-auto-open' in import_dialog
    assert b'class="notice error" role="alert"' in import_dialog
    assert records(app) == []


def test_import_skips_invalid_rows_and_unsafe_profile_urls(client, app):
    raw = b"First Name,Last Name,URL\nValid,Person,https://www.linkedin.com/in/valid\nUnsafe,Person,javascript:alert(1)\nMissing,Column\n"
    response = post(client, "/import", {"file": (io.BytesIO(raw), "Connections.csv")})
    assert b"2 invalid rows skipped" in response.data
    assert len(records(app)) == 1


def test_edit_search_filter_archive_and_persistence(client, app):
    post(client, "/contacts", {"first_name": "Ada", "last_name": "Lovelace", "company": "Example", "position": "Engineer"})
    contact = records(app)[0]
    values = {**contact, "stage": "Screening", "follow_up": date.today().isoformat(), "notes": "Interested in developer tools"}
    response = post(client, f'/contacts/{contact["id"]}', values)
    assert b"Changes saved." in response.data
    assert b"Interested in developer tools" in response.data
    assert b"Ada Lovelace" in client.get("/?view=followups").data
    assert b"Ada Lovelace" in client.get("/?q=developer").data
    assert b"Ada Lovelace" not in client.get("/?stage=Hired").data
    assert b"Ada Lovelace" in client.get("/?layout=board").data
    response = post(client, f'/contacts/{contact["id"]}/archive')
    assert b"Ada Lovelace" not in response.data
    assert b"Ada Lovelace" in client.get("/?view=archived").data
    assert b"Ada Lovelace" not in client.get("/?view=followups").data
    post(client, f'/contacts/{contact["id"]}/archive')
    # A new app process keeps the same data and session signing key.
    restarted = create_app({"TESTING": True, "DATA_DIR": app.config["DATA_DIR"]})
    assert restarted.config["SECRET_KEY"] == app.config["SECRET_KEY"]
    assert records(restarted)[0]["notes"] == "Interested in developer tools"
    assert records(app)[0]["archived"] == 0


def test_future_and_hired_contacts_not_due(client, app):
    post(client, "/contacts", {"first_name": "Future", "follow_up": (date.today() + timedelta(days=1)).isoformat()})
    post(client, "/contacts", {"first_name": "Hired", "stage": "Hired", "follow_up": "2020-01-01"})
    assert b"all caught up" in client.get("/?view=followups").data


def test_browser_workspaces_and_csrf_are_isolated(client, app):
    post(client, "/contacts", {"first_name": "Private", "notes": "Secret note"})
    contact = records(app)[0]
    other = app.test_client()
    assert b"Secret note" not in other.get("/").data
    assert other.get(f'/?person={contact["id"]}').status_code == 404
    assert post(other, f'/contacts/{contact["id"]}', {"first_name": "Intruder"}).status_code == 404
    assert post(other, f'/contacts/{contact["id"]}/archive').status_code == 404
    assert b"Private" not in other.get("/export").data
    assert client.post("/sample").status_code == 400
    assert client.post("/sample", data={"csrf": "invalid"}).status_code == 400
    assert b"form expired" in client.post("/sample").data
    assert records(app)[0]["first_name"] == "Private"


def test_export_import_round_trip_and_formula_protection(client, app):
    post(client, "/contacts", {"first_name": "=1+1", "last_name": "Test", "stage": "Offer", "follow_up": "2026-12-31", "notes": "Line one, with comma\nLine two"})
    contact = records(app)[0]
    post(client, f'/contacts/{contact["id"]}/archive')
    exported = client.get("/export")
    assert exported.headers["Content-Type"] == "text/csv; charset=utf-8"
    assert b"'=1+1" in exported.data
    rows = list(csv.DictReader(io.StringIO(exported.data.decode("utf-8-sig"))))
    assert rows[0]["Notes"] == "Line one, with comma\nLine two"
    other = app.test_client()
    other.get("/")
    post(other, "/import", {"file": (io.BytesIO(exported.data), "relay-connections.csv")})
    copied = records(app)[1]
    for key in ("first_name", "last_name", "stage", "follow_up", "notes", "archived"):
        assert copied[key] == records(app)[0][key]


def test_backup_restores_every_record_after_duplicate_profile_edit_and_cookie_clear(client, app):
    post(client, "/sample")
    first = {
        "first_name": "Rhea", "last_name": "Fictional", "stage": "Offer",
        "email": "rhea@example.com", "url": "https://www.linkedin.com/in/rhea-synthetic",
        "follow_up": "2026-12-31", "notes": "'=Keep the apostrophe\nAnd the next line",
    }
    post(client, "/contacts", first)
    post(client, "/contacts", {"first_name": "Dara"})
    dara = next(contact for contact in records(app) if contact["first_name"] == "Dara")
    post(client, f'/contacts/{dara["id"]}', {**first, "first_name": "Dara"})
    post(client, f'/contacts/{dara["id"]}/archive')
    backup = client.get("/backup")
    assert backup.headers["Content-Disposition"] == 'attachment; filename="relay-backup.json"'
    expected = sorted(backup.json["contacts"], key=lambda contact: contact["first_name"])
    assert len(expected) == 9
    archived = next(contact for contact in expected if contact["first_name"] == "Dara")
    assert archived["archived"] == 1
    assert archived["notes"] == first["notes"]

    client.delete_cookie(app.config["SESSION_COOKIE_NAME"])
    empty = client.get("/")
    assert b"Restore a backup" in empty.data
    assert b"Rhea Fictional" not in empty.data
    response = post(client, "/backup/restore", {"file": (io.BytesIO(backup.data), "relay-backup.json")})
    assert b"Restored 9 connections from your backup." in response.data
    copied = client.get("/backup").json["contacts"]
    assert sorted(copied, key=lambda contact: contact["first_name"]) == expected
    assert len(records(app)) == 18
    post(client, "/sample/clear")
    assert sorted(c["first_name"] for c in client.get("/backup").json["contacts"]) == ["Dara", "Rhea"]


def test_backup_restore_is_atomic_and_never_overwrites(client, app):
    post(client, "/contacts", {"first_name": "New"})
    backup = client.get("/backup")
    other = app.test_client()
    other.get("/")
    invalid = backup.json
    invalid["contacts"].append(dict(invalid["contacts"][0], stage="Incorrect"))
    response = post(other, "/backup/restore", {"file": (io.BytesIO(json.dumps(invalid).encode()), "bad.json")})
    assert b"Connection 2 is invalid. Nothing was restored." in response.data
    assert len(records(app)) == 1
    post(other, "/contacts", {"first_name": "Existing"})
    response = post(other, "/backup/restore", {"file": (io.BytesIO(backup.data), "relay-backup.json")})
    assert b"Restore into an empty workspace." in response.data
    assert [row["first_name"] for row in records(app)] == ["New", "Existing"]


def test_backup_restores_maximum_length_profile_url_after_normalization(client, app):
    prefix = "http://linkedin.com/in/"
    slug = "x" * (1000 - len(prefix))
    response = post(client, "/contacts", {"first_name": "Long URL", "url": prefix + slug})
    assert b"Connection added." in response.data
    backup = client.get("/backup")
    expected_url = "https://www.linkedin.com/in/" + slug
    assert backup.json["contacts"][0]["url"] == expected_url
    assert len(expected_url) == 1005

    other = app.test_client()
    other.get("/")
    response = post(other, "/backup/restore", {"file": (io.BytesIO(backup.data), "relay-backup.json")})
    assert b"Restored 1 connection" in response.data
    assert other.get("/backup").json == backup.json


def test_backup_restores_duplicate_profiles_brought_together_by_activation(client, app, tmp_path):
    url = "https://www.linkedin.com/in/fictional-activation"
    source = tmp_path / "prepared.csv"
    source.write_text("First Name,Last Name,URL,Company\n"
                      f"Rhea,Fictional,{url},Prepared Company\n")
    invite = tmp_path / "private-access.md"
    result = app.test_cli_runner().invoke(args=[
        "prepare", str(source), "--base-url", "https://relay.example", "--output", str(invite),
    ])
    assert result.exit_code == 0, result.output
    link = "/open/" + invite.read_text().split("/open/", 1)[1].split(")", 1)[0]
    post(client, "/contacts", {
        "first_name": "Rhea", "last_name": "Fictional", "url": url,
        "company": "Browser Company", "stage": "Offer", "follow_up": "2026-12-31",
        "notes": "Fictional interview\nDiscussed next steps",
    })
    contact = next(row for row in records(app) if row["source"] == "Manual")
    post(client, f'/contacts/{contact["id"]}/archive')

    assert b"Your imported connections are ready." in post(client, link).data
    backup = client.get("/backup")
    contacts = {row["source"]: row for row in backup.json["contacts"]}
    assert len(backup.json["contacts"]) == 2
    assert contacts["Manual"]["url"] == contacts["LinkedIn import"]["url"] == url
    assert contacts["Manual"]["notes"] == "Fictional interview\nDiscussed next steps"
    assert contacts["Manual"]["stage"] == "Offer"
    assert contacts["Manual"]["follow_up"] == "2026-12-31"
    assert contacts["Manual"]["archived"] == 1
    assert contacts["LinkedIn import"]["company"] == "Prepared Company"

    other = app.test_client()
    other.get("/")
    response = post(other, "/backup/restore", {"file": (io.BytesIO(backup.data), "relay-backup.json")})
    assert b"Restored 2 connections" in response.data
    restored = other.get("/backup").json["contacts"]
    assert len(restored) == 2
    assert {row["source"]: row for row in restored} == contacts


def test_backup_download_and_restore_share_the_same_file_size_limit(client, app):
    post(client, "/contacts", {"first_name": "Sized", "notes": "x" * 1000})
    file = client.get("/backup").data
    app.config.update(MAX_CONTENT_LENGTH=512, MAX_BACKUP_SIZE=len(file))
    assert client.get("/backup").data == file
    other = app.test_client()
    assert b"Restore a backup" in other.get("/").data
    response = post(other, "/backup/restore", {"file": (io.BytesIO(file + b" "), "oversized.json")})
    assert b"This backup is too large to restore." in response.data
    assert len(records(app)) == 1
    assert b"Restored 1 connection" in post(
        other, "/backup/restore", {"file": (io.BytesIO(file), "relay-backup.json")}
    ).data
    app.config["MAX_BACKUP_SIZE"] = len(file) - 1
    download = client.get("/backup")
    assert "Content-Disposition" not in download.headers
    response = client.get(download.location)
    assert b"No file was downloaded. Keep your cookies" in response.data


def test_validation_xss_and_large_file(client, app):
    assert b"valid follow-up" in post(client, "/contacts", {"first_name": "Date", "follow_up": "not-a-date"}).data
    assert b"valid recruiting stage" in post(client, "/contacts", {"first_name": "Stage", "stage": "Invalid"}).data
    assert records(app) == []
    response = post(client, "/contacts", {"first_name": '<script>alert("x")</script>'})
    assert b'<script>alert("x")</script>' not in response.data
    assert b'&lt;script&gt;' in response.data
    app.config["MAX_CONTENT_LENGTH"] = 1024
    assert post(client, "/import", {"file": (io.BytesIO(b"x" * 2000), "large.csv")}).status_code == 413


def test_numbers_import_with_synthetic_document(client, app, tmp_path):
    from numbers_parser import Document

    document = Document()
    table = document.sheets[0].tables[0]
    for col, value in enumerate(("First Name", "Last Name", "URL", "Company", "Position")):
        table.write(0, col, value)
    for col, value in enumerate(("Synthetic", "Contact", "https://www.linkedin.com/in/synthetic", "Example", "Engineer")):
        table.write(1, col, value)
    path = tmp_path / "synthetic.numbers"
    document.save(str(path))
    response = post(client, "/import", {"file": (io.BytesIO(path.read_bytes()), "synthetic.numbers")})
    assert b"Imported 1 connection." in response.data
    assert records(app)[0]["first_name"] == "Synthetic"


def test_invalid_numbers_is_friendly(client, app):
    response = post(client, "/import", {"file": (io.BytesIO(b"not numbers"), "bad.numbers")})
    assert response.status_code == 200
    assert b'notice error' in response.data
    assert records(app) == []


def test_pagination_covers_all_contacts(client, app):
    lines = ["First Name,Last Name,Company"] + [f"Person{i:03},Example,Acme" for i in range(125)]
    post(client, "/import", {"file": (io.BytesIO("\n".join(lines).encode()), "synthetic.csv")})
    first = client.get("/").data
    second = client.get("/?page=2").data
    third = client.get("/?page=3").data
    assert b"1\xe2\x80\x9350 of 125 connections" in first
    assert b"51\xe2\x80\x93100 of 125 connections" in second
    assert b"101\xe2\x80\x93125 of 125 connections" in third
    assert b"Person000" in first and b"Person000" not in second
    assert b"Person124" in third
    assert client.get("/?page=invalid").status_code == 200
    assert b"1\xe2\x80\x9360 of 125 connections" in client.get("/?layout=board").data


def test_page_jump_accepts_whole_number_decimals_but_not_junk(client):
    lines = ["First Name,Last Name"] + [f"Person{i:03},Example" for i in range(51)]
    post(client, "/import", {"file": (io.BytesIO("\n".join(lines).encode()), "synthetic.csv")})
    for page in ("2.0", "2.00"):
        assert "51–51 of 51 connections".encode() in client.get("/", query_string={"page": page}).data
    for page in ("2.5", "2junk", "2_0", "NaN"):
        assert "1–50 of 51 connections".encode() in client.get("/", query_string={"page": page}).data


def test_search_across_large_workspace_keeps_unicode_and_stage_counts(client, app):
    lines = ["First Name,Last Name,Company,Stage,Notes"]
    lines += [f"Person{i:04},Example,Acme,Prospect," for i in range(4500)]
    lines += ["Straße,Example,Acme,Screening,Ask about 100% remote",
              "Björn,Example,Acme,Contacted,Ask about 100% remote"]
    post(client, "/import", {"file": (io.BytesIO("\n".join(lines).encode()), "synthetic.csv")})
    assert b"Page 90 of 91" in client.get("/?page=90").data
    result = client.get("/", query_string={"q": "100% REMOTE", "stage": "Screening"}).data
    assert "Straße Example".encode() in result and "Björn Example".encode() not in result
    assert b"Contacted (1)" in result and b"Screening (1)" in result
    assert "Straße Example".encode() in client.get("/?q=STRASSE").data


def test_bulk_stage_move_updates_only_active_selected_workspace_contacts(client, app):
    post(client, "/contacts", {"first_name": "Selected", "notes": "Keep\nthese notes", "follow_up": "2026-12-01"})
    post(client, "/contacts", {"first_name": "Also selected"})
    post(client, "/contacts", {"first_name": "Unselected"})
    post(client, "/contacts", {"first_name": "Archived"})
    other = app.test_client()
    other.get("/")
    post(other, "/contacts", {"first_name": "Other workspace"})
    ids = {row["first_name"]: row["id"] for row in records(app)}
    post(client, f'/contacts/{ids["Archived"]}/archive')
    path = "/contacts/stage?view=all&q=selected&stage=Prospect&layout=list&page=2"
    data = {"contact_id": [ids[name] for name in ("Selected", "Also selected", "Archived", "Other workspace")]}
    assert client.post(path, data={**data, "target_stage": "Screening"}).status_code == 400
    assert b"choose a stage" in post(client, path, {**data, "target_stage": "bogus"}).data
    response = post(client, path, {**data, "target_stage": "Screening"}, follow_redirects=False)
    assert parse_qs(urlsplit(response.location).query) == {
        "view": ["all"], "q": ["selected"], "stage": ["Prospect"], "layout": ["list"], "page": ["2"],
    }
    assert b"Moved 2 connections to Screening." in client.get(response.location).data
    rows = {row["first_name"]: row for row in records(app)}
    assert rows["Selected"]["stage"] == rows["Also selected"]["stage"] == "Screening"
    assert rows["Selected"]["notes"] == "Keep\nthese notes"
    assert rows["Selected"]["follow_up"] == "2026-12-01"
    assert all(rows[name]["stage"] == "Prospect" for name in ("Unselected", "Archived", "Other workspace"))


def test_stale_drawer_preserves_bulk_move_unless_stage_was_edited(client, app):
    post(client, "/contacts", {"first_name": "Test"})
    contact = records(app)[0]
    drawer = client.get("/", query_string={"person": contact["id"]}).data
    assert b'<input type="hidden" name="original_stage" value="Prospect">' in drawer
    post(client, "/contacts/stage", {"contact_id": contact["id"], "target_stage": "Screening"})

    path = f'/contacts/{contact["id"]}'
    form = {**contact, "original_stage": "Prospect", "notes": "New notes"}
    assert b"Changes saved." in post(client, path, form).data
    updated = records(app)[0]
    assert (updated["stage"], updated["notes"]) == ("Screening", "New notes")

    assert b"Changes saved." in post(client, path, {**form, "stage": "Contacted"}).data
    assert records(app)[0]["stage"] == "Contacted"


def test_drawer_stage_edit_preserves_multiline_fields_and_results_context(client, app):
    post(client, "/contacts", {"first_name": "Test", "company": "Acme\nLab",
                               "position": "Engineer\nPlatform", "notes": "One\nTwo"})
    contact = records(app)[0]
    context = "view=all&q=acme&stage=Prospect&layout=board&page=1"
    detail = client.get(f'/?person={contact["id"]}&{context}').data
    assert b'<textarea name="position"' in detail and b"Engineer\nPlatform</textarea>" in detail
    assert b'<textarea name="company"' in detail and b"Acme\nLab</textarea>" in detail
    response = post(client, f'/contacts/{contact["id"]}?{context}', {
        **contact, "stage": "Contacted", "company": "Acme\r\nLab",
        "position": "Engineer\r\nPlatform", "notes": "One\r\nTwo",
    }, follow_redirects=False)
    assert parse_qs(urlsplit(response.location).query) == {
        **parse_qs(context), "person": [contact["id"]],
    }
    updated = records(app)[0]
    assert updated["stage"] == "Contacted"
    assert all(updated[field] == contact[field] for field in ("position", "company", "notes"))


def test_stage_edit_accepts_multiline_fields_at_character_limit(client, app):
    notes = "N" * 9999 + "\n" + "N" * 10000
    position = "A" * 499 + "\n" + "B" * 500
    post(client, "/contacts", {"first_name": "Test", "notes": notes, "position": position})
    contact = records(app)[0]
    path = f'/contacts/{contact["id"]}'
    form = {**contact, "stage": "Contacted", "notes": notes.replace("\n", "\r\n"),
            "position": position.replace("\n", "\r\n")}
    assert b"Notes is too long." in post(client, path, {**form, "notes": form["notes"] + "N", "position": position}).data
    assert b"Changes saved." in post(client, path, form).data
    updated = records(app)[0]
    assert (updated["stage"], updated["notes"], updated["position"]) == ("Contacted", notes, position)


def test_editor_keeps_result_page_and_shows_feedback(client):
    lines = ["First Name,Last Name,Company"] + [f"Person{i:03},Example,Acme" for i in range(65)]
    post(client, "/import", {"file": (io.BytesIO("\n".join(lines).encode()), "synthetic.csv")})
    listing = client.get("/?q=Acme&page=2").data
    for css_class in (b"person-link", b"icon-button"):
        href = listing.split(b'class="' + css_class + b'" href="', 1)[1].split(b'"', 1)[0]
        assert b"q=Acme" in href and b"page=2" in href
    detail = client.get(href.decode().replace("&amp;", "&")).data.split(b'<section class="drawer"', 1)[1]
    close = detail.split(b'class="icon-button" href="', 1)[1].split(b'"', 1)[0]
    assert b"q=Acme" in close and b"page=2" in close

    response = post(client, "/contacts", {"first_name": "Juniper", "last_name": "Example"})
    page, editor = response.data.split(b'<section class="drawer"', 1)
    assert b"Connection added." not in page and b"Connection added." in editor


def test_private_preparation_and_one_use_activation(app, tmp_path):
    source = tmp_path / "synthetic.csv"
    source.write_text("First Name,Last Name\nPrepared,Contact\nPrepared,Contact\n")
    output = tmp_path / "private-access.md"
    result = app.test_cli_runner().invoke(args=["prepare", str(source), "--base-url", "https://relay.example", "--output", str(output)])
    assert result.exit_code == 0, result.output
    assert "Prepared 1 connections" in result.output
    import re
    link = re.search(r'https://relay.example(/open/[^)]+)', output.read_text()).group(1)
    assert link not in result.output
    owner = app.test_client()
    assert b"Prepared Contact" not in owner.get("/").data
    assert b"Open my workspace" in owner.get(link).data
    # GETs (including scanners) do not consume the link.
    assert owner.get(link).status_code == 200
    assert owner.head(link).status_code == 200
    assert owner.get(link).status_code == 200
    post(owner, "/contacts", {"first_name": "Existing", "last_name": "Work", "notes": "Keep my notes", "stage": "Screening"})
    assert b"Prepared Contact" in post(owner, link).data
    assert b"Existing Work" in owner.get("/").data
    assert b"Keep my notes" in owner.get("/export").data
    other = app.test_client()
    assert other.get(link).status_code == 404
    assert b"Prepared Contact" not in other.get("/").data
    assert owner.get("/").status_code == 200


def add(client, app, **fields):
    post(client, "/contacts", {"first_name": "Riley", "last_name": "Brooks", **fields})
    return records(app)[-1]


def test_log_conversation_prepends_dated_note_and_reschedules(client, app):
    today = date.today()
    contact = add(client, app, follow_up=(today - timedelta(days=2)).isoformat(), notes="Met at meetup.")
    response = post(client, f'/contacts/{contact["id"]}/log?view=followups',
                    {"note": "Call went well.", "next": "week", "stage": "Screening"},
                    follow_redirects=False)
    assert "view=followups" in response.headers["Location"]
    row = records(app)[0]
    assert row["notes"] == f"{today:%b} {today.day}, {today.year} — Call went well.\n\nMet at meetup."
    assert row["follow_up"] == (today + timedelta(days=7)).isoformat()
    assert row["stage"] == "Screening"
    page = client.get("/?view=followups").data
    assert b"Note saved. Next follow-up with Riley Brooks" in page
    assert b"Coming up this week" in page


@pytest.mark.parametrize("choice,expected", [("tomorrow", 1), ("none", None), ("keep", 0)])
def test_log_follow_up_choices(client, app, choice, expected):
    today = date.today()
    contact = add(client, app, follow_up=today.isoformat())
    post(client, f'/contacts/{contact["id"]}/log', {"note": "Quick check-in.", "next": choice})
    want = "" if expected is None else (today + timedelta(days=expected)).isoformat()
    assert records(app)[0]["follow_up"] == want


def test_log_requires_a_change_and_valid_date(client, app):
    contact = add(client, app, follow_up="2030-01-01")
    response = post(client, f'/contacts/{contact["id"]}/log', {"note": " ", "next": "keep"})
    assert b"Write a quick note or choose a next follow-up." in response.data
    response = post(client, f'/contacts/{contact["id"]}/log?view=followups', {"note": "Draft to keep", "next": "date",
                                                                              "next_date": "", "stage": "Offer"})
    assert response.status_code == 400
    assert b'role="alert">Pick a valid follow-up date.' in response.data
    assert b">Draft to keep</textarea>" in response.data
    assert b'value="date" data-date-choice checked' in response.data
    assert b"<option selected>Offer</option>" in response.data
    assert records(app)[0]["notes"] == ""
    post(client, f'/contacts/{contact["id"]}/log', {"next": "date", "next_date": "2031-02-03"})
    assert records(app)[0]["follow_up"] == "2031-02-03"
    assert records(app)[0]["notes"] == ""


def test_quick_snooze_and_done_from_follow_ups(client, app):
    today = date.today()
    contact = add(client, app, follow_up=today.isoformat())
    page = client.get("/?view=followups").data
    assert b"Log note" in page and b"Next week" in page
    response = post(client, f'/contacts/{contact["id"]}/follow-up?view=followups&q=Riley', {"next": "tomorrow"},
                    follow_redirects=False)
    assert "view=followups" in response.headers["Location"] and "q=Riley" in response.headers["Location"]
    assert records(app)[0]["follow_up"] == (today + timedelta(days=1)).isoformat()
    post(client, f'/contacts/{contact["id"]}/follow-up', {"next": "none"})
    assert records(app)[0]["follow_up"] == ""
    response = post(client, f'/contacts/{contact["id"]}/follow-up', {"next": "bogus"})
    assert b"Choose when to follow up next." in response.data


def test_follow_ups_use_browser_time_zone(client, app):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    kiritimati = datetime.now(ZoneInfo("Pacific/Kiritimati")).date()
    add(client, app, follow_up=kiritimati.isoformat())
    if kiritimati != date.today():
        assert b"Today and overdue" in client.get("/").data
        assert b"You\xe2\x80\x99re all caught up" in client.get("/?view=followups").data
    client.set_cookie("relay_tz", "Pacific/Kiritimati")
    page = client.get("/?view=followups").data
    assert b"Riley Brooks" in page and b"Coming up this week" not in page
    client.set_cookie("relay_tz", "Not/AZone")
    assert client.get("/?view=followups").status_code == 200


def test_follow_up_actions_keep_searches_that_match_defaults(client, app):
    contact = add(client, app, follow_up=date.today().isoformat(), notes="Met at all-hands.")
    page = client.get(f'/?view=followups&q=all&person={contact["id"]}').data.decode()
    assert f'/contacts/{contact["id"]}/log?view=followups&amp;q=all' in page
    assert f'/contacts/{contact["id"]}/follow-up?view=followups&amp;q=all' in page


def test_upcoming_follows_search_and_stage(client, app):
    soon = (date.today() + timedelta(days=2)).isoformat()
    add(client, app, first_name="Maya", stage="Interviewing", follow_up=soon)
    add(client, app, first_name="Jordan", stage="Screening", follow_up=soon)
    page = client.get("/?view=followups&q=maya&stage=Interviewing").data
    upcoming = page.split(b"Coming up this week", 1)[1]
    assert b"Maya" in upcoming and b"Jordan" not in upcoming


def test_successive_logs_keep_every_note(client, app):
    contact = add(client, app, notes="Met at meetup.")
    for note in ("First call", "Second call"):
        post(client, f'/contacts/{contact["id"]}/log', {"note": note, "next": "keep"})
    notes = records(app)[0]["notes"]
    assert notes.index("Second call") < notes.index("First call") < notes.index("Met at meetup.")


def test_upcoming_shows_total_beyond_list_limit(client, app):
    soon = (date.today() + timedelta(days=3)).isoformat()
    for n in range(52):
        add(client, app, first_name=f"Person{n}", follow_up=soon)
    page = client.get("/?view=followups").data
    assert b'Coming up this week <span class="count">52</span>' in page
    assert b"Showing the next 50 of 52." in page


def test_full_notes_still_allow_follow_up_changes(client, app):
    contact = add(client, app, follow_up="2030-01-01")
    with sqlite3.connect(app.config["DATABASE"]) as connection:
        connection.execute("UPDATE contacts SET notes=?", ("x" * 20000,))
    response = post(client, f'/contacts/{contact["id"]}/log', {"note": "", "next": "tomorrow", "stage": "Contacted"})
    assert response.status_code == 200
    assert records(app)[0]["follow_up"] == (date.today() + timedelta(days=1)).isoformat()
