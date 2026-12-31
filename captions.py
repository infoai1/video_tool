"""Caption review: a person watches a video, corrects its translated captions
line by line, ticks each one, then approves the set for uploading to YouTube.

Reviewers sign in with their own login ("caption_users" in auth.json, hashed
passwords). It lives under session["cc_user"], never session["user"]: the clips
app shares this site's cookie secret and treats any "user" as the operator, so a
reviewer must look like an ordinary visitor everywhere except /captions.

    python captions.py add-user NAME        # prints a new password once
    python captions.py import YOUTUBE_ID en file.srt
"""
import datetime
import json
import os
import re
import secrets
import sys

import config
import db
import search
import seo
from flask import (Blueprint, Response, abort, jsonify, redirect, render_template,
                   request, session, url_for)
from werkzeug.security import check_password_hash, generate_password_hash

bp = Blueprint("captions", __name__, url_prefix="/captions")

SCHEMA = """
CREATE TABLE IF NOT EXISTS caption_tracks (
    id          INTEGER PRIMARY KEY,
    video_id    INTEGER NOT NULL REFERENCES videos(id),
    lang        TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'review',   -- review | approved
    created_at  TEXT, approved_by TEXT, approved_at TEXT,
    UNIQUE (video_id, lang)
);
CREATE TABLE IF NOT EXISTS caption_lines (
    id       INTEGER PRIMARY KEY,
    track_id INTEGER NOT NULL REFERENCES caption_tracks(id),
    n        INTEGER NOT NULL,
    start_ms INTEGER NOT NULL,
    end_ms   INTEGER NOT NULL,
    text     TEXT NOT NULL,
    checked_by TEXT, checked_at TEXT,
    UNIQUE (track_id, n)
);
-- every change to a line, so nothing a reviewer does is lost
CREATE TABLE IF NOT EXISTS caption_edits (
    id INTEGER PRIMARY KEY, line_id INTEGER NOT NULL, was TEXT, now TEXT, who TEXT, at TEXT
);
"""
LANGS = {"en": "English", "hi": "Hindi", "ur": "Urdu", "ar": "Arabic", "bn": "Bengali",
         "ta": "Tamil", "te": "Telugu", "mr": "Marathi", "fr": "French", "es": "Spanish"}
MAX_TEXT = 200
MIN_MS = 500


def _now():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def init(conn):
    conn.executescript(SCHEMA)


# --- who may use it -------------------------------------------------------

def check_login(username, password):
    for u in config.CAPTION_USERS:
        if u.get("user") == username and u.get("password_hash"):
            return check_password_hash(u["password_hash"], password)
    return False


def _who():
    """The signed-in name, or None. A reviewer whose login was removed is out at once."""
    if session.get("user"):
        return session["user"]
    cc = session.get("cc_user")
    return cc if cc and any(u.get("user") == cc for u in config.CAPTION_USERS) else None


@bp.before_request
def _gate():
    if _who() or not (config.AUTH_USER and config.AUTH_PASSWORD):
        return None
    if request.method != "GET":
        return jsonify({"error": "Please sign in again."}), 401
    return redirect(url_for("login"))


# --- srt ------------------------------------------------------------------

def _stamp(ms):
    return f"{ms // 3600000:02}:{ms // 60000 % 60:02}:{ms // 1000 % 60:02},{ms % 1000:03}"


def _ms(stamp):
    h, m, s, ms = re.fullmatch(r"(\d+):(\d\d):(\d\d)[,.](\d{3})", stamp.strip()).groups()
    return ((int(h) * 60 + int(m)) * 60 + int(s)) * 1000 + int(ms)


def parse_srt(text):
    out = []
    for block in re.split(r"\n\s*\n", text.lstrip("\ufeff").replace("\r\n", "\n").strip()):
        rows = block.split("\n")
        if "-->" not in rows[0]:
            rows = rows[1:]
        a, b = rows[0].split("-->")
        out.append((_ms(a), _ms(b), " ".join(r.strip() for r in rows[1:]).strip()))
    return out


def two_lines(text, width=42):
    """Break a long caption into two rows of similar length."""
    words = text.split()
    if len(text) <= width or len(words) < 2:
        return text
    return "\n".join(min(((" ".join(words[:i]), " ".join(words[i:])) for i in range(1, len(words))),
                         key=lambda p: max(map(len, p))))


def to_srt(lines):
    return "\n".join(f"{i}\n{_stamp(a)} --> {_stamp(b)}\n{two_lines(t)}\n"
                     for i, (a, b, t) in enumerate(lines, 1))


def import_srt(conn, youtube, lang, text):
    """Load captions for review. Refuses to replace a set that already exists,
    because a person may have worked on it."""
    init(conn)
    row = next((r for r in conn.execute("SELECT id, youtube_url FROM videos WHERE youtube_url LIKE ?",
                                        (f"%{youtube}%",)) if search.youtube_id(r[1]) == youtube), None)
    if row is None:
        raise ValueError(f"no video {youtube} in the library")
    if conn.execute("SELECT 1 FROM caption_tracks WHERE video_id=? AND lang=?", (row[0], lang)).fetchone():
        raise ValueError("captions for this video and language are already there")
    lines = parse_srt(text)
    with conn:
        tid = conn.execute("INSERT INTO caption_tracks(video_id,lang,created_at) VALUES(?,?,?)",
                           (row[0], lang, _now())).lastrowid
        conn.executemany("INSERT INTO caption_lines(track_id,n,start_ms,end_ms,text) VALUES(?,?,?,?,?)",
                         [(tid, i, a, b, t) for i, (a, b, t) in enumerate(lines, 1)])
    return tid, len(lines)


# --- pages ----------------------------------------------------------------

def _track(conn, tid):
    r = conn.execute("SELECT t.id,t.video_id,t.lang,t.status,t.approved_by,t.approved_at,v.title,v.youtube_url "
                     "FROM caption_tracks t JOIN videos v ON v.id=t.video_id WHERE t.id=?", (tid,)).fetchone()
    if r is None:
        abort(404)
    d = dict(zip(("id", "video_id", "lang", "status", "approved_by", "approved_at", "title", "url"), r))
    d["title"] = seo.clean_title(d["title"])
    d["language"] = LANGS.get(d["lang"], d["lang"])
    d["youtube_id"] = search.youtube_id(d["url"])
    return d


def _lines(conn, tid):
    return [dict(zip(("id", "n", "start_ms", "end_ms", "text", "checked_by"), r)) for r in conn.execute(
        "SELECT id,n,start_ms,end_ms,text,checked_by FROM caption_lines WHERE track_id=? ORDER BY n", (tid,))]


@bp.route("")
def index():
    conn = db.connect()
    try:
        init(conn)
        rows = [{**_track(conn, r[0]), "total": r[1], "checked": r[2]} for r in conn.execute(
            "SELECT t.id,COUNT(l.id),COUNT(l.checked_by) FROM caption_tracks t LEFT JOIN caption_lines l "
            "ON l.track_id=t.id GROUP BY t.id ORDER BY t.status='approved', t.id DESC")]
    finally:
        conn.close()
    return render_template("captions.html", rows=rows, who=_who())


@bp.route("/<int:tid>")
def review(tid):
    conn = db.connect()
    try:
        init(conn)
        t = _track(conn, tid)
        lines = _lines(conn, tid)
        # The original transcript beside the translation, each passage shown once,
        # above the first caption that falls inside it.
        segs = conn.execute("SELECT start_time*1000,urdu_text FROM segments WHERE video_id=? ORDER BY start_time",
                            (t["video_id"],)).fetchall()
    finally:
        conn.close()
    i = 0
    for ln in lines:
        src = []
        while i < len(segs) and segs[i][0] < ln["end_ms"] - 1:
            src.append(segs[i][1])
            i += 1
        ln["source"] = " ".join(src)
    return render_template("caption_review.html", t=t, lines=lines, who=_who())


@bp.route("/<int:tid>/line/<int:n>", methods=["POST"])
def save_line(tid, n):
    """{text?, checked?, shift?: -500|500}. A corrected line must be ticked again."""
    body = request.get_json(silent=True)      # JSON only: a foreign form cannot post here
    if not isinstance(body, dict):
        abort(400)
    who = _who() or "local"
    conn = db.connect()
    try:
        t = _track(conn, tid)
        if t["status"] == "approved":
            return jsonify({"error": "Already approved. Press Reopen to change it."}), 409
        lines = {x["n"]: x for x in _lines(conn, tid)}
        ln = lines.get(n) or abort(404)
        changed = []
        with conn:
            if "text" in body:
                text = " ".join(str(body["text"]).split())
                if not text or len(text) > MAX_TEXT:
                    return jsonify({"error": f"A caption needs 1 to {MAX_TEXT} characters."}), 400
                if text != ln["text"]:
                    conn.execute("UPDATE caption_lines SET text=?,checked_by=NULL,checked_at=NULL WHERE id=?",
                                 (text, ln["id"]))
                    conn.execute("INSERT INTO caption_edits(line_id,was,now,who,at) VALUES(?,?,?,?,?)",
                                 (ln["id"], ln["text"], text, who, _now()))
            if body.get("shift") in (-500, 500):
                prev = lines.get(n - 1)
                new = ln["start_ms"] + body["shift"]
                if new < (prev["start_ms"] + MIN_MS if prev else 0) or new > ln["end_ms"] - MIN_MS:
                    return jsonify({"error": "The start cannot move further that way."}), 400
                if prev and (prev["end_ms"] > new or ln["start_ms"] - prev["end_ms"] < 50):
                    conn.execute("UPDATE caption_lines SET end_ms=? WHERE id=?", (new, prev["id"]))
                    changed.append(prev["n"])
                conn.execute("UPDATE caption_lines SET start_ms=? WHERE id=?", (new, ln["id"]))
                conn.execute("INSERT INTO caption_edits(line_id,was,now,who,at) VALUES(?,?,?,?,?)",
                             (ln["id"], _stamp(ln["start_ms"]), _stamp(new), who, _now()))
            if isinstance(body.get("checked"), bool):
                on = body["checked"]
                conn.execute("UPDATE caption_lines SET checked_by=?,checked_at=? WHERE id=?",
                             (who if on else None, _now() if on else None, ln["id"]))
        after = {x["n"]: x for x in _lines(conn, tid)}
    finally:
        conn.close()
    return jsonify({"lines": [after[k] for k in changed + [n]],
                    "checked": sum(1 for x in after.values() if x["checked_by"]), "total": len(after)})


@bp.route("/<int:tid>/status", methods=["POST"])
def set_status(tid):
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or body.get("status") not in ("approved", "review"):
        abort(400)
    conn = db.connect()
    try:
        _track(conn, tid)
        with conn:
            if body["status"] == "approved":
                left = conn.execute("SELECT COUNT(*) FROM caption_lines WHERE track_id=? AND checked_by IS NULL",
                                    (tid,)).fetchone()[0]
                if left:
                    return jsonify({"error": f"{left} captions are not ticked yet."}), 409
                conn.execute("UPDATE caption_tracks SET status='approved',approved_by=?,approved_at=? WHERE id=?",
                             (_who() or "local", _now(), tid))
            else:
                conn.execute("UPDATE caption_tracks SET status='review',approved_by=NULL,approved_at=NULL WHERE id=?",
                             (tid,))
    finally:
        conn.close()
    return jsonify({"status": body["status"]})


@bp.route("/<int:tid>/download.srt")
def download(tid):
    conn = db.connect()
    try:
        t = _track(conn, tid)
        lines = _lines(conn, tid)
    finally:
        conn.close()
    name = re.sub(r"[^A-Za-z0-9]+", "-", t["title"]).strip("-")[:60] or "captions"
    state = "" if t["status"] == "approved" else "_NOT-APPROVED"
    return Response(to_srt([(x["start_ms"], x["end_ms"], x["text"]) for x in lines]),
                    mimetype="application/x-subrip",
                    headers={"Content-Disposition": f'attachment; filename="{name}_{t["lang"]}{state}.srt"',
                             "Cache-Control": "no-store"})


# --- command line ---------------------------------------------------------

def add_user(name, path=None):
    """Add a reviewer (or give one a new password). The password is shown once
    and only its hash is stored."""
    path = path or os.environ.get("VIDEO_TOOL_AUTH_FILE", "auth.json")
    with open(path, encoding="utf-8") as f:
        auth = json.load(f)
    if name in [auth.get("user")] + [u.get("user") for u in auth.get("users", [])]:
        raise ValueError("that name is already an owner login")
    password = "-".join(secrets.token_hex(2) for _ in range(4))
    auth["caption_users"] = [u for u in auth.get("caption_users", []) if u.get("user") != name] + [
        {"user": name, "password_hash": generate_password_hash(password)}]
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(auth, f, ensure_ascii=False)
    os.replace(tmp, path)
    return password


if __name__ == "__main__":
    if sys.argv[1:2] == ["add-user"] and len(sys.argv) == 3:
        print(add_user(sys.argv[2]))
    elif sys.argv[1:2] == ["import"] and len(sys.argv) == 5:
        with open(sys.argv[4], encoding="utf-8") as fh:
            print(import_srt(db.connect(), sys.argv[2], sys.argv[3], fh.read()))
    else:
        sys.exit(__doc__)
