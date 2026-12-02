import csv
import io
import sqlite3
from datetime import date, timedelta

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
    contacts, skipped = read_connections(raw.encode())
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


@pytest.mark.parametrize("raw", [b"not,a,connections,file", b"\xff\xfe", b'First Name,Last Name\n"unterminated,field', b"First Name,Last Name\n,\n"])
def test_bad_imports_are_friendly_and_atomic(client, app, raw):
    response = post(client, "/import", {"file": (io.BytesIO(raw), "bad.csv")})
    assert response.status_code == 200
    assert b'notice error' in response.data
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


def test_validation_xss_and_large_file(client, app):
    assert b"valid follow-up" in post(client, "/contacts", {"first_name": "Date", "follow_up": "not-a-date"}).data
    assert b"valid recruiting stage" in post(client, "/contacts", {"first_name": "Stage", "stage": "Invalid"}).data
    assert records(app) == []
    response = post(client, "/contacts", {"first_name": '<script>alert("x")</script>'})
    assert b'<script>alert("x")</script>' not in response.data
    assert b'&lt;script&gt;' in response.data
    app.config["MAX_CONTENT_LENGTH"] = 1024
    assert post(client, "/import", {"file": (io.BytesIO(b"x" * 2000), "large.csv")}).status_code == 413
