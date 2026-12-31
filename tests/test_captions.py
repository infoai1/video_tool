"""Caption review: who gets in, what they can touch, and the file that comes out."""
import json

import pytest

import app as webapp
import captions
import config
import db

SRT = "1\n00:00:01,000 --> 00:00:03,000\nFirst line\n\n2\n00:00:03,000 --> 00:00:06,000\nSecond line\n"


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "t.db"))
    db.init_db()
    conn = db.connect()
    conn.execute("INSERT INTO videos(id,youtube_url,title) VALUES(1,'https://youtu.be/abcdefghijk','A talk')")
    conn.execute("INSERT INTO segments(video_id,start_time,urdu_text) VALUES(1,1.0,'پہلی')")
    conn.commit()
    captions.import_srt(conn, "abcdefghijk", "en", SRT)
    conn.close()
    auth = tmp_path / "auth.json"
    auth.write_text(json.dumps({"user": "owner", "password": "pw"}))
    password = captions.add_user("video_cc", str(auth))
    assert password not in auth.read_text()
    monkeypatch.setattr(config, "AUTH_USER", "owner")
    monkeypatch.setattr(config, "AUTH_PASSWORD", "pw")
    monkeypatch.setattr(config, "CAPTION_USERS", json.loads(auth.read_text())["caption_users"])
    monkeypatch.setattr(webapp, "AUTH_ENABLED", True)
    webapp._LOGIN_FAILS.clear()
    c = webapp.app.test_client()
    c.password = password
    return c


def login(c):
    return c.post("/login", data={"username": "video_cc", "password": c.password})


def test_strangers_are_kept_out(client):
    assert client.get("/captions").location.endswith("/login")
    assert client.get("/captions/1/download.srt").status_code == 302
    assert client.post("/captions/1/line/1", json={"checked": True}).status_code == 401
    assert b"Wrong" in client.post("/login", data={"username": "video_cc", "password": "x"}).data


def test_reviewer_reaches_captions_and_nothing_of_the_owners(client):
    assert login(client).location.endswith("/captions")
    assert "A talk" in client.get("/captions").text
    assert "پہلی" in client.get("/captions/1").text
    with client.session_transaction() as s:
        assert "user" not in s
    for rule in webapp.app.url_map.iter_rules():
        if rule.endpoint in webapp._OPERATOR_ENDPOINTS and not rule.arguments:
            method = "GET" if "GET" in rule.methods else "POST"
            assert client.open(rule.rule, method=method).status_code in (302, 401), rule.rule


def test_removed_reviewer_is_out(client, monkeypatch):
    login(client)
    monkeypatch.setattr(config, "CAPTION_USERS", [])
    assert client.get("/captions").status_code == 302


def test_correct_tick_approve_download(client):
    login(client)
    assert client.post("/captions/1/status", json={"status": "approved"}).status_code == 409
    client.post("/captions/1/line/1", json={"checked": True})
    r = client.post("/captions/1/line/1", json={"text": " Better  words "}).get_json()
    assert r["checked"] == 0 and r["lines"][0]["text"] == "Better words"   # an edit needs a new tick
    assert client.post("/captions/1/line/1", json={"text": " "}).status_code == 400
    assert client.post("/captions/1/line/1", data="checked=1").status_code == 400
    assert "NOT-APPROVED" in client.get("/captions/1/download.srt").headers["Content-Disposition"]
    for n in (1, 2):
        client.post(f"/captions/1/line/{n}", json={"checked": True})
    assert client.post("/captions/1/status", json={"status": "approved"}).status_code == 200
    assert client.post("/captions/1/line/1", json={"text": "late"}).status_code == 409
    r = client.get("/captions/1/download.srt")
    assert "NOT-APPROVED" not in r.headers["Content-Disposition"]
    assert captions.parse_srt(r.text) == [(1000, 3000, "Better words"), (3000, 6000, "Second line")]


def test_moving_a_start_never_overlaps(client):
    login(client)
    r = client.post("/captions/1/line/2", json={"shift": -500}).get_json()
    assert [(x["n"], x["start_ms"], x["end_ms"]) for x in r["lines"]] == [(1, 1000, 2500), (2, 2500, 6000)]
    for _ in range(9):
        last = client.post("/captions/1/line/2", json={"shift": -500})
    assert last.status_code == 400
    a, b = captions.parse_srt(client.get("/captions/1/download.srt").text)
    assert a[1] <= b[0] and a[1] - a[0] >= 500


def test_import_never_replaces_work(client):
    with pytest.raises(ValueError):
        captions.import_srt(db.connect(), "abcdefghijk", "en", SRT)
