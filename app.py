"""Web app: search across videos, and browse a video's Roman Urdu transcript.

Read-only against the store (roman.db). If the store doesn't exist yet, every
page explains how to build it rather than erroring.
"""
import datetime
import hmac
import json
import os
import time
import sys
import uuid
from urllib.parse import urlencode

import sqlite3
import re as _re
_re_mwk = _re.compile(r"\s*(by\s+)?Maulana\s+Wahiduddin\s+Khan\s*", _re.I)

import captions
import config
import corrections
import crawled
import db
import export
import jobs
import library
import llms
import search
import seo
import source
import transcribe
import transliterate
from flask import (Flask, abort, jsonify, redirect, render_template, request,
                   send_file, send_from_directory, session, url_for)
from markupsafe import Markup
from werkzeug.utils import secure_filename

# The header, footer and phone tab bar are shared with the clips app so every
# page of the site wears the same shell (shukr-app/shell.py).
sys.path.insert(0, os.environ.get("VIDEO_TOOL_SHELL_DIR", "/root/shukr-app"))
try:
    import situations as _situations
except Exception:  # noqa: BLE001 -- ships with the clips app; the page works without it
    _situations = None
import start_here
try:
    import shell as _shell
except Exception:  # noqa: BLE001 - a missing shell must not take the site down
    _shell = None

app = Flask(__name__)
app.secret_key = config.SECRET_KEY
app.register_blueprint(captions.bp)
app.config["MAX_CONTENT_LENGTH"] = config.MAX_UPLOAD_MB * 1024 * 1024
# Static files (CSS/JS/icons) were sent with Cache-Control: no-cache -- Flask and
# Werkzeug's own default when SEND_FILE_MAX_AGE_DEFAULT is unset -- so the browser
# re-validated every one of them on every single page load. An hour lets a repeat
# visit skip that round trip entirely; any deploy still reaches returning visitors
# within the hour, and ETags still catch changes sooner if a visitor reloads.
app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 3600
# The templates carry their stylesheets inline, re-sent on every navigation. This
# keeps them inline the first time a visitor is sent them, warms the browser cache
# afterwards, and links to the cached file on every page after that -- sharing one
# directory with the clips app so a bundle is fetched once for the whole site.
try:
    import assetcache as _assetcache
    _assetcache.install(app)
except Exception:  # noqa: BLE001 - caching must never take the site down
    pass
# 2026-09-02 audit: cookie hardening. Secure flag is switched on by the env file
# (VIDEO_TOOL_COOKIE_SECURE=1) so the plain-http test client keeps working.
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("VIDEO_TOOL_COOKIE_SECURE", "0") == "1",
    PERMANENT_SESSION_LIFETIME=datetime.timedelta(days=30),
)

# Login throttle: 5 wrong passwords from one address => 10-minute lockout.
# nginx proxies from 127.0.0.1, so the real address is the first X-Forwarded-For hop.
_LOGIN_FAILS = {}
_LOGIN_MAX, _LOGIN_WINDOW = 5, 600


def _client_ip():
    # X-Real-IP is set by nginx and cannot be spoofed; X-Forwarded-For can be.
    return request.headers.get("X-Real-IP") or request.remote_addr or "?"

# Migrate the store in place on startup so newly-added columns (uploaded_at,
# audio_path, word_tokens) exist before any query touches them. Idempotent.
if db.exists():
    db.init_db()

# Auth is on only when a credential is configured (auth.json / env), so local
# dev and tests aren't gated.
AUTH_ENABLED = bool(config.AUTH_USER and config.AUTH_PASSWORD)
# Owner decision 2026-09-05: the site is public. Seekers search, read and play
# without an account; only the operator's pages and the APIs that queue work
# or write to the library need the login.
_OPERATOR_ENDPOINTS = {
    "upload_page", "uploads_page", "dashboard", "usage_page", "library_page",
    "api_transcribe", "api_upload_audio", "api_upload_cookies", "api_sync_channel",
    "api_romanize_video", "api_romanize_all", "api_job", "api_jobs",
    "api_romanize",  # owner 2026-09-05: the LLM filler is not for visitors
    "api_save_video", "api_save_segment", "api_bookmark_delete", "api_bookmark_tag",
    "crawled_page",  # the crawl log is the owner's working list, not a public page
    "fix_words_page",  # a word-wide fix touches every lecture at once, owner only
}


def _eq(a, b):
    """Constant-time string compare that tolerates non-ASCII (compares bytes)."""
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


@app.before_request
def _require_login():
    if not AUTH_ENABLED or session.get("user"):
        return None
    if request.endpoint not in _OPERATOR_ENDPOINTS:
        return None
    if request.path.startswith("/api/"):
        return jsonify({"error": "authentication required"}), 401
    return redirect(url_for("login", next=request.path))


@app.context_processor
def _who():
    """`operator` is true for the signed-in owner (or always when no credential
    is configured, e.g. tests); templates hide upload/save/dashboard controls
    from everyone else. Also hands base.html the shared shell pieces."""
    signed = bool(session.get("user"))
    operator = (not AUTH_ENABLED) or signed
    ctx = {"operator": operator, "auth_on": AUTH_ENABLED,
           "shell_css": "", "shell_header": "", "shell_footer": "", "shell_tabbar": ""}
    if _shell is not None:
        q = (request.args.get("q") or "").strip()
        if search.youtube_id(q):
            q = ""
        ep = request.endpoint or ""
        active = {"index": "home", "videos": "videos"}.get(ep, "")
        ctx.update(
            shell_css=Markup(_shell.CSS),
            shell_header=Markup(_shell.header(
                q=q, active=active, operator=operator, signed_in=signed, auth_on=AUTH_ENABLED,
                search_open=bool(q), hide_search=(ep == "index" and not q))),
            shell_footer=Markup(_shell.footer()),
            shell_tabbar=Markup(_shell.tabbar(active)),
        )
    return ctx


@app.route("/login", methods=["GET", "POST"])
def login():
    if not AUTH_ENABLED:
        return redirect(url_for("index"))
    error = None
    if request.method == "POST":
        ip, now = _client_ip(), datetime.datetime.now().timestamp()
        fails, since = _LOGIN_FAILS.get(ip, (0, now))
        if now - since > _LOGIN_WINDOW:
            fails, since = 0, now
        if fails >= _LOGIN_MAX:
            return render_template("login.html",
                                   error="Too many attempts. Try again in 10 minutes."), 429
        u = request.form.get("username", "")
        p = request.form.get("password", "")
        # Compare as bytes: hmac.compare_digest rejects non-ASCII str (the
        # password may contain characters like ¥ ×).
        if any(_eq(u, _cu) and _eq(p, _cp) for _cu, _cp in config.AUTH_USERS):
            session["user"] = u
            session.permanent = True
            _LOGIN_FAILS.pop(ip, None)
            # Owner decision 2026-09-02: every login lands on the main page,
            # never back on whatever page happened to trigger the login.
            return redirect(url_for("index"))
        if captions.check_login(u, p):
            session.clear()
            session["cc_user"] = u  # not "user": that key means owner, here and in the clips app
            session.permanent = True
            _LOGIN_FAILS.pop(ip, None)
            return redirect(url_for("captions.index"))
        _LOGIN_FAILS[ip] = (fails + 1, since)
        error = "Wrong username or password."
    return render_template("login.html", error=error)


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login") if AUTH_ENABLED else url_for("index"))


def _hhmmss(seconds):
    seconds = int(seconds or 0)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


app.jinja_env.filters["hhmmss"] = _hhmmss


def _highlight_variants(text, variants):
    """Escape `text` and wrap any of `variants` (whole word, case-insensitive)
    in <mark> -- for /fix/words, so the owner sees exactly what will change."""
    text = Markup.escape(text or "")
    if not variants:
        return text
    pattern = _re.compile(
        "|".join(r"(?<!\w)" + _re.escape(str(Markup.escape(v))) + r"(?!\w)" for v in variants),
        _re.I)
    return Markup(pattern.sub(lambda m: f"<mark>{m.group(0)}</mark>", str(text)))


# A few common topics to seed exploration on the empty landing page.
_SUGGESTED_TOPICS = [
    "namaz", "roza", "sabr", "dua", "quran", "akhirat",
    "tawakkul", "dawah", "science", "darwin",
]


_LANDING_CACHE = {"at": 0.0, "ctx": None}
_LANDING_TTL = 600  # seconds. The counts below scan 640k rows; doing it per visit cost ~0.5 s.


def _landing_context():
    """Data for the welcome/landing page so it feels alive instead of empty:
    library size, the creator's playlists, and recently romanized videos.
    Cached for 10 minutes: the numbers change a few times a day, not per visit."""
    now = datetime.datetime.now().timestamp()
    if _LANDING_CACHE["ctx"] is not None and now - _LANDING_CACHE["at"] < _LANDING_TTL:
        return _LANDING_CACHE["ctx"]
    ctx = _landing_context_uncached()
    _LANDING_CACHE.update(at=now, ctx=ctx)
    return ctx


def _landing_context_uncached():
    conn = db.connect_ro()
    try:
        videos = conn.execute("SELECT COUNT(*) FROM videos").fetchone()[0]
        segments = conn.execute("SELECT COUNT(*) FROM segments").fetchone()[0]
        romanized = conn.execute(
            "SELECT COUNT(*) FROM segments WHERE roman_text IS NOT NULL"
        ).fetchone()[0]
        pct = round(100.0 * romanized / segments) if segments else 0
        tags = library.all_tags(conn)[:12]
        recent = library.list_romanized(conn, limit=6)
        saved = conn.execute("SELECT COUNT(*) FROM bookmarks").fetchone()[0]
        try:
            start = [dict(u) for u in start_here.pick()]
            for u in start:  # the year he answered, shown on the landing rows when known
                r = conn.execute("SELECT year FROM videos WHERE youtube_url LIKE ? LIMIT 1", ("%" + u["yid"] + "%",)).fetchone()
                u["year"] = r[0] if r and r[0] else ""
        except Exception:  # noqa: BLE001 -- the hero must never depend on the cards
            start = []
    finally:
        conn.close()
    return {
        "videos": videos, "romanized_pct": pct, "saved": saved,
        "playlists": tags, "recent": recent, "topics": _SUGGESTED_TOPICS,
        "situations": _situations.featured() if _situations else [],
        "start": start, "counts": _section_counts(),
    }


_COUNTS_CACHE = {"at": 0.0, "val": None}


def _section_counts():
    """Numbers on the landing page's section tiles, refreshed once a day."""
    now = datetime.datetime.now().timestamp()
    if _COUNTS_CACHE["val"] is None or now - _COUNTS_CACHE["at"] > 86400:
        c = start_here.counts()
        c["situations"] = len(_situations.SITUATIONS) if _situations else 0
        _COUNTS_CACHE.update(at=now, val=c)
    return _COUNTS_CACHE["val"]


@app.route("/privacy")
def privacy():
    return render_template("privacy.html")


@app.route("/sw.js")
def _sw():
    # Served from root so the worker's scope covers the whole site.
    return send_from_directory(app.static_folder, "sw.js", mimetype="application/javascript")


def _indexnow_key():
    """Our IndexNow key, stored in static/ as indexnow-<key>.txt."""
    try:
        for name in sorted(os.listdir(app.static_folder)):
            if name.startswith("indexnow-") and name.endswith(".txt"):
                with open(os.path.join(app.static_folder, name), encoding="utf-8") as f:
                    return f.read().strip()
    except OSError:
        pass
    return ""


INDEXNOW_KEY = _indexnow_key()
if INDEXNOW_KEY:
    # Bing, Yandex and the rest fetch this to check that a submission from
    # scripts/indexnow.py really came from this site. They require it at the
    # root, and they only accept URLs from the directory it sits in -- so the
    # root is also the only place from which we can submit the whole site.
    @app.route(f"/{INDEXNOW_KEY}.txt")
    def _indexnow():
        return INDEXNOW_KEY, 200, {"Content-Type": "text/plain; charset=utf-8"}


@app.route("/crawled")
def crawled_page():
    """Which transcripts the crawlers have read -- the correction queue."""
    data = crawled.rows(config.DB_PATH, llms.QA_DB)
    return render_template("crawled.html", data=data, no_store=True)


@app.route("/llms.txt")
def _llms():
    """How to use this site, for an assistant that cannot type into a search box."""
    return llms.text(request.host), 200, {"Content-Type": "text/plain; charset=utf-8"}


@app.route("/")
def index():
    q = (request.args.get("q") or "").strip()
    if not db.exists():
        return render_template("index.html", q=q, hits=None, no_store=True)
    hits = []
    youtube_not_found = False
    active_job = None
    roman_terms, urdu_terms = [], []
    year_counts, undated_count, year_sel, sort = [], 0, "", ""
    total_found = 0
    year_counts_d = {}
    saved_segments = set()
    landing = None
    if q:
        # One box, one engine: a question or a word goes to the meaning search
        # (/clips/search), which answers with his own Q&A first. A pasted
        # YouTube link still opens that lecture's transcript here, and
        # mode=words keeps the exact-word transcript search reachable.
        if not search.youtube_id(q) and (request.args.get("mode") or "") != "words":
            return redirect("/clips/search?" + urlencode({"q": q}))
        # Writable: search caches the query's Urdu transliteration on first use.
        conn = db.connect()
        try:
            # A pasted YouTube link jumps straight to that video's transcript.
            if search.youtube_id(q):
                vid = search.find_video_by_youtube(conn, q)
                if vid:
                    return redirect(url_for("video", video_id=vid))
                youtube_not_found = True
                if AUTH_ENABLED and not session.get("user"):
                    # visitors: the clips app explains, notes the request and pings the owner
                    return redirect("/search?" + urlencode({"q": q}))
                active = jobs.active_for_url(conn, q)
                active_job = active[0] if active else None
            else:
                all_hits = search.search(conn, q, limit=300)  # ponytail: fetch wide for accurate year facets; bump if a query exceeds 300 matches
                for h in all_hits:
                    y = h.get("year")
                    if y:
                        year_counts_d[y] = year_counts_d.get(y, 0) + 1
                    else:
                        undated_count += 1
                year_sel = (request.args.get("year") or "").strip()
                sort = (request.args.get("sort") or "").strip()
                hits = all_hits
                if year_sel == "undated":
                    hits = [h for h in hits if not h.get("year")]
                elif year_sel.isdigit():
                    hits = [h for h in hits if h.get("year") == int(year_sel)]
                if sort == "new":
                    hits = sorted(hits, key=lambda h: (h.get("year") or 0), reverse=True)
                elif sort == "old":
                    hits = sorted(hits, key=lambda h: (h.get("year") or 9999))
                year_counts = sorted(year_counts_d.items(), key=lambda kv: kv[0], reverse=True)
                n_all = len(all_hits)
                total_found = len(hits)  # after the year filter: the number the page claims
                hits = hits[:60]
                roman_terms, urdu_terms = search.query_highlight_terms(conn, q)
                saved_segments = library.saved_segment_set(
                    conn, [h["segment_id"] for h in hits])
                try:  # best-effort search logging (never break search)
                    conn.execute("INSERT INTO search_log (q, results, at) VALUES (?, ?, ?)",
                                 (q, n_all, datetime.datetime.utcnow().isoformat()))
                    conn.commit()
                except Exception:
                    pass
        finally:
            conn.close()
    else:
        landing = _landing_context()
    return render_template(
        "index.html", q=q, hits=hits, no_store=False,
        youtube_not_found=youtube_not_found, active_job=active_job,
        roman_terms=roman_terms, urdu_terms=urdu_terms,
        saved_segments=saved_segments, landing=landing,
        year_counts=year_counts, undated_count=undated_count, year_sel=year_sel, sort=sort,
        total_found=total_found,
    )


# The lecture list is counted across every one of the ~650,000 transcript
# segments: close to half a second of database work, repeated on every visit,
# for numbers that only change when a transcript finishes. Keep the last answer
# and reuse it until one of the databases is actually written to. While a
# transcription run is writing constantly, refresh at most every _LIB_MIN_AGE
# seconds, so a busy worker cannot drag the page back down to half a second.
_LIB_CACHE = {"key": None, "at": 0.0, "val": None}
_LIB_MIN_AGE = 30.0


def _db_key(*paths):
    """A fingerprint that changes exactly when one of these files is written."""
    out = []
    for path in paths:
        try:
            st = os.stat(path)
            out.append((st.st_mtime_ns, st.st_size))
        except OSError:
            out.append(None)
    return tuple(out)


def _library_counts():
    """Per-lecture segment, clip and reference counts. Cached; see _LIB_CACHE."""
    key = _db_key(config.DB_PATH, CLIP_STUDY_CLIPS, CLIP_STUDY_REFS)
    now = time.time()
    cache = _LIB_CACHE
    if cache["val"] is not None and (cache["key"] == key or now - cache["at"] < _LIB_MIN_AGE):
        return cache["val"]
    conn = db.connect_ro()
    try:
        rows = conn.execute(
            """
            SELECT v.id, v.title, v.youtube_url, v.year, v.source_video_id,
                   COUNT(s.id), COUNT(s.roman_text), MAX(s.start_time)
            FROM videos v LEFT JOIN segments s ON s.video_id = v.id
            WHERE COALESCE(v.content_type, '') != 'omit'
            GROUP BY v.id
            """).fetchall()
    finally:
        conn.close()
    clips_by_ann, refs_by_yid = {}, {}
    try:
        d = sqlite3.connect(f"file:{CLIP_STUDY_CLIPS}?mode=ro", uri=True)
        clips_by_ann = dict(d.execute("SELECT video_id, COUNT(*) FROM clips GROUP BY video_id").fetchall())
        d.close()
    except Exception:  # noqa: BLE001 -- clip counts are a nicety
        pass
    try:
        d = sqlite3.connect(f"file:{CLIP_STUDY_REFS}?mode=ro", uri=True)
        refs_by_yid = dict(d.execute("SELECT yid, COUNT(*) FROM refs WHERE ok=1 GROUP BY yid").fetchall())
        d.close()
    except Exception:  # noqa: BLE001
        pass
    val = (rows, clips_by_ann, refs_by_yid)
    cache.update(key=key, at=now, val=val)
    return val


@app.route("/videos")
def videos():
    """Watch & Read: the page opens on a lecture ready to play -- today's pick
    from the lectures most clips were cut from, or ?v=<id> -- with the verses
    and hadith he cites in it as chapters under the player and an 'Up next'
    rail; then filter chips (?era, ?sort=clips, ?dur=short, ?q) and a grid of
    thumbnail cards paged 48 at a time (?offset). Counts are live from roman.db,
    clips.db and refs.db."""
    if not db.exists():
        return render_template("videos.html", videos=None, no_store=True)
    a = request.args
    q = (a.get("q") or "").strip()
    era = (a.get("era") or "").strip()
    sort = (a.get("sort") or "").strip()
    dur = (a.get("dur") or "").strip()
    v_sel = a.get("v", type=int)
    offset = max(0, a.get("offset", type=int) or 0)
    rows, clips_by_ann, refs_by_yid = _library_counts()

    def _dur(secs):
        secs = int(secs or 0)
        if not secs:
            return ""
        return f"{secs // 3600}:{(secs % 3600) // 60:02d}" if secs >= 3600 else f"{secs // 60}:{secs % 60:02d}"

    vids = []
    for r in rows:
        yr = int(r[3]) if r[3] is not None and str(r[3]).isdigit() else None
        yt = search.youtube_id(r[2]) or ""
        vids.append({
            "id": r[0], "title": seo.clean_title(r[1]), "yt": yt, "year": yr,
            "segments": r[5], "done": r[6], "secs": int(r[7] or 0),
            "pct": int(round(100 * (r[6] or 0) / r[5])) if r[5] else 0,
            "dur": _dur(r[7]), "clips": clips_by_ann.get(r[4], 0), "refs": refs_by_yid.get(yt, 0),
            "url": request.url_root.rstrip("/") + f"/videos?v={r[0]}",
        })
    total = len(vids)
    by_id = {v["id"]: v for v in vids}

    # the stage: today's lecture (rotating through the 30 most-clipped) or ?v=
    ranked = sorted((v for v in vids if v["yt"] and v["clips"]), key=lambda v: (-v["clips"], -v["refs"]))
    day = int(datetime.date.today().strftime("%j"))
    hero, hero_label = None, ""
    if v_sel and v_sel in by_id:
        hero, hero_label = by_id[v_sel], (str(by_id[v_sel]["year"]) if by_id[v_sel]["year"] else "Lecture")
    elif ranked:
        pool = ranked[:30]
        hero, hero_label = pool[day % len(pool)], "Today's lecture"
    chapters, upnext = [], []
    if hero:
        try:
            d = sqlite3.connect(f"file:{CLIP_STUDY_REFS}?mode=ro", uri=True)
            seen = set()
            for t, kind, cite, surah, ayah, hno, grp in d.execute(
                    "SELECT t, kind, citation, surah, ayah, hadith_no, grp FROM refs "
                    "WHERE ok=1 AND yid=? AND t IS NOT NULL ORDER BY t", (hero["yt"],)):
                if kind == "quran" and surah:
                    label = f"Quran {surah}:{ayah}"
                else:
                    label = (cite or "").strip()
                if not label or label in seen:
                    continue
                seen.add(label)
                chapters.append({"t": int(t), "hhmm": _hhmmss(int(t)), "label": label})
                if len(chapters) >= 12:
                    break
            d.close()
        except Exception:  # noqa: BLE001
            chapters = []
        if v_sel and hero["year"]:
            cand = [v for v in vids if v["year"] == hero["year"] and v["id"] != hero["id"] and v["yt"]]
            cand.sort(key=lambda v: (-v["clips"], -v["refs"]))
        else:
            cand = [v for v in ranked if v["id"] != hero["id"]]
        upnext = cand[:5]

    # the list
    ERAS = [("2020s", "2020s", 2020, 2029), ("2010s", "2010s", 2010, 2019), ("2000s", "2000s", 2000, 2009)]
    def era_of(yr):
        for k, _l, lo, hi in ERAS:
            if yr is not None and lo <= yr <= hi:
                return k
        return "undated"
    items = vids
    if q:
        ql = q.lower()
        items = [v for v in items if ql in v["title"].lower()]
    if era:
        items = [v for v in items if era_of(v["year"]) == era]
    if dur == "short":
        items = [v for v in items if 0 < v["secs"] < 3600]
    if sort == "clips":
        items.sort(key=lambda v: (-v["clips"], -v["refs"], v["title"].lower()))
    elif sort == "refs":
        items.sort(key=lambda v: (-v["refs"], -v["clips"], v["title"].lower()))
    else:
        items.sort(key=lambda v: (-(v["year"] or 0), -v["clips"], v["title"].lower()))
    n_found = len(items)
    PAGE = 48
    page_items = items[offset:offset + PAGE]

    def href(**kw):
        params = {"q": q, "era": era, "sort": sort, "dur": dur}
        params.update(kw)
        params = {k: val for k, val in params.items() if val}
        return "/videos" + ("?" + urlencode(params) if params else "")
    filters = [{"label": "All", "count": f"{total:,}", "on": not era and not sort and not dur, "href": "/videos" + (f"?q={q}" if q else "")}]
    for k, l, lo, hi in ERAS:
        n = sum(1 for v in vids if era_of(v["year"]) == k)
        if n:
            filters.append({"label": l, "count": n, "on": era == k, "href": href(era="" if era == k else k, offset="")})
    filters.append({"label": "Most clipped", "count": None, "on": sort == "clips", "href": href(sort="" if sort == "clips" else "clips", offset="")})
    filters.append({"label": "Most referenced", "count": None, "on": sort == "refs", "href": href(sort="" if sort == "refs" else "refs", offset="")})
    filters.append({"label": "Under an hour", "count": None, "on": dur == "short", "href": href(dur="" if dur == "short" else "short", offset="")})
    more_href = href(offset=offset + PAGE) if n_found > offset + PAGE else ""
    order = {"clips": "most clipped first", "refs": "most referenced first"}.get(sort, "newest first")
    list_note = (f"{n_found:,} lecture{'' if n_found == 1 else 's'}" + (f" matching “{q}”" if q else "")
                 + f", {order}")
    # ?v=<id> only swaps the lecture in the player -- the page itself is the same
    # list, so every one of those variants points a crawler at the one address.
    keep = [(k, val) for k, val in request.args.items(multi=True) if k != "v"]
    canonical = f"https://{request.host}/videos" + (f"?{urlencode(keep)}" if keep else "")
    return render_template("videos.html", videos=vids, no_store=False, hero=hero, hero_label=hero_label,
                           chapters=chapters, upnext=upnext, filters=filters, items=page_items,
                           more_href=more_href, more_n=min(PAGE, n_found - offset - PAGE), q=q, era=era,
                           list_note=list_note, canonical=canonical, seo_description=(
                               f"{total} lectures by Maulana Wahiduddin Khan, each with its full "
                               "transcript, timestamps, and the Quran and hadith it cites."))




# Clips and Q&A are cut from these lectures by the separate clips app; read them
# read-only so a lecture page can show what came out of it. NOTE the id bridge:
# this app's video ids are roman.db ids, while clips/qa key on the annotation.db
# id held in videos.source_video_id -- they differ for 2,138 of 2,178 videos, so
# never assume they are the same number.
CLIP_STUDY_CLIPS = "/root/clip_study/clips.db"
CLIP_STUDY_REFS = "/root/clip_study/refs.db"
CLIP_STUDY_QA = "/root/clip_study/qa.db"


def _lecture_extras(conn, video_id):
    """(clips, qa) cut from this lecture. Best effort -- never break the page."""
    row = conn.execute(
        "SELECT source_video_id FROM videos WHERE id = ?", (video_id,)).fetchone()
    ann = row[0] if row and row[0] else None
    clips, qa = [], []
    if not ann:
        return clips, qa
    try:
        d = sqlite3.connect(f"file:{CLIP_STUDY_CLIPS}?mode=ro", uri=True)
        clips = [{"start": int(r[0] or 0), "hhmm": _hhmmss(r[0] or 0),
                  "seconds": int(r[1] or 0), "scale": (r[2] or "").title(),
                  "topic": r[3] or ""}
                 for r in d.execute(
                     "SELECT start_time, seconds, scale, topic FROM clips "
                     "WHERE video_id = ? ORDER BY start_time", (ann,))]
        d.close()
    except Exception:
        clips = []
    try:
        d = sqlite3.connect(f"file:{CLIP_STUDY_QA}?mode=ro", uri=True)
        qa = [{"start": int(r[0] or 0), "hhmm": _hhmmss(r[0] or 0), "q": r[1] or ""}
              for r in d.execute(
                  "SELECT q_start, question_title FROM qa_units WHERE source_video_id = ? "
                  "AND has_answer = 1 AND refined = 1 AND question_title != '' "
                  "ORDER BY q_start", (ann,))]
        d.close()
    except Exception:
        qa = []
    return clips, qa

@app.route("/video/<int:video_id>")
def video(video_id):
    if not db.exists():
        abort(404)
    # When arriving from a search ("Expand"), q highlights the term and jumps to
    # the match — so a writable connection (query transliteration gets cached).
    q = (request.args.get("q") or "").strip()
    conn = db.connect()  # writable: caches query transliteration + reads saved-state
    matched_ids, roman_terms, urdu_terms = [], [], []
    lecture_clips, lecture_qa = [], []
    saved = {"video": False, "segments": []}
    try:
        data = search.get_video(conn, video_id)
        if data is not None:
            saved = library.saved_state(conn, video_id)
            if q:
                matched_ids = search.video_matches(conn, video_id, q)
                roman_terms, urdu_terms = search.query_highlight_terms(conn, q)
            lecture_clips, lecture_qa = _lecture_extras(conn, video_id)
            # year + source id are what the crawler markup needs (a publish date
            # and, through the source DB, YouTube's own date when it has one).
            row = conn.execute(
                "SELECT year, source_video_id FROM videos WHERE id = ?", (video_id,)).fetchone()
            if row:
                data["year"], data["source_video_id"] = row[0], row[1]
    finally:
        conn.close()
    if data is None:
        abort(404)
    yid = search.youtube_id(data["youtube_url"])
    seo_meta = seo.video_meta(
        data, yid, lecture_clips, lecture_qa, f"https://{request.host}",
        published_at=source.published_at(data.get("source_video_id")))
    return render_template(
        "video.html", video=data, youtube_id=yid, seo=seo_meta,
        lecture_clips=lecture_clips, lecture_qa=lecture_qa,
        q=q, matched_ids=matched_ids, roman_terms=roman_terms, urdu_terms=urdu_terms,
        saved_video=saved["video"], saved_segments=set(saved["segments"]),
    )


_FIX_WORDS_LIMIT = 300  # ponytail: hard cap, no "showing N of M" -- upgrade: paginate if this bites


def _fix_words_word(raw):
    """A single word off the query/post, or "" if it doesn't look like one."""
    w = (raw or "").strip()
    return w if _re.fullmatch(r"[A-Za-z']{1,40}", w or "") else ""


@app.route("/fix/words", methods=["GET", "POST"])
def fix_words_page():
    """One word, tap a line to hear it, tap the sentence to fix it everywhere.

    GET: word_matches_fixable() finds every line across the library carrying
    any variant spelling of the typed word (the same fold search.py matches
    queries on) -- lines already fixed by hand are never offered here.
    POST: corrections.apply_word() rewrites the page, the search text and the
    index together, for one line (scope=one) or every matching line
    (scope=all); the batch it returns lets the toast's Undo button revert the
    whole action in one call.
    """
    if not db.exists():
        abort(404)
    conn = db.connect()
    try:
        w = _fix_words_word(request.values.get("w"))
        # Other spellings the owner has ticked. The typed word is always the one
        # every match is rewritten TO; these are the ones to also look for.
        also = [x for x in (_fix_words_word(t) for t in
                            _re.split(r"[\s,]+", request.values.get("also") or "")) if x][:8]
        words = ([w] + [x for x in also if x != w]) if w else []
        result = None
        batch = request.values.get("batch") or None
        if request.method == "POST" and w:
            if request.form.get("undo") == "1":
                if batch:
                    corrections.undo_batch(conn, batch)
                    conn.commit()
                batch = None
            else:
                correct = _fix_words_word(request.form.get("correct"))
                scope = request.form.get("scope")
                seg_id = request.form.get("seg", type=int)
                if correct:
                    ids = [seg_id] if scope == "one" and seg_id is not None else None
                    # `w` is the spelling the owner searched for (often the wrong one) --
                    # apply_word needs it alongside the correct spelling so it still finds
                    # the very lines this page is showing, not just already-correct ones.
                    result = corrections.apply_word(
                        conn, [correct] + [x for x in words if x != correct],
                        ids=ids, who=session.get("user") or "owner")
                    if "error" not in result:
                        conn.commit()
                        batch = result.get("batch")
                        w = correct  # re-render under the spelling the owner just chose
        rows, variants, total = (
            corrections.word_matches_fixable(conn, words, limit=_FIX_WORDS_LIMIT) if w else ([], set(), 0))
        # Offered, not applied: the machine cannot tell namaz from namazi, or dua
        # from due, so it only lists them and the owner taps the real ones.
        offered = [(t, n) for t, n in corrections.spellings_like(conn, w)
                   if t not in also] if w else []
        # With nothing typed, the page opens on what the crawlers have been
        # reading -- that is where a wrong word is being quoted today, and it
        # saves the owner having to think of a word before they can start.
        crawl = None if w else crawled.rows(config.DB_PATH, llms.QA_DB)
        read_by_bots = [] if w else crawl["rows"][:40]
        # total from word_matches_fixable counts human-corrected lines too (it comes
        # from the underlying word_matches before that filter); the count line means
        # "lines you can act on", so use what's actually shown.
        # ponytail: undercounts a fixable line beyond the 300-cap that got pushed out
        # only because rows ahead of it were human-corrected; upgrade: a dedicated
        # COUNT query if this page ever needs an exact number past the cap.
        total = len(rows)
        for r in rows:
            r["youtube_id"] = search.youtube_id(r["youtube_url"])
            r["title"] = seo.clean_title(r["title"])
    finally:
        conn.close()
    return render_template(
        "fix_words.html", w=w, rows=rows, variants=sorted(variants), total=total,
        read_by_bots=read_by_bots, crawl=crawl, offered=offered, also=also,
        result=result, batch=batch, highlight=_highlight_variants, hhmmss=_hhmmss, no_store=True)


@app.route("/video/<int:video_id>/export.docx")
def video_export(video_id):
    """Download a video's transcript as .docx. Query params:
    script=roman|urdu|both (default both), timestamps=1|0 (default 1)."""
    if not db.exists():
        abort(404)
    script = request.args.get("script", "both")
    timestamps = request.args.get("timestamps", "1") != "0"
    conn = db.connect_ro()
    try:
        data = search.get_video(conn, video_id)
    finally:
        conn.close()
    if data is None:
        abort(404)
    blob = export.transcript_docx(data, script=script, timestamps=timestamps)
    safe = "".join(c for c in (data["title"] or "transcript") if c.isalnum() or c in " -_")[:60].strip()
    return app.response_class(
        blob,
        mimetype="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        headers={"Content-Disposition": f'attachment; filename="{safe or "transcript"}.docx"'},
    )


@app.route("/api/search")
def api_search():
    q = (request.args.get("q") or "").strip()
    if not db.exists():
        return jsonify({"error": "store not built yet", "results": []}), 503
    conn = db.connect()
    try:
        hits = search.search(conn, q, limit=int(request.args.get("limit", 60)))
    finally:
        conn.close()
    return jsonify({"query": q, "count": len(hits), "results": hits})


@app.route("/api/video/<int:video_id>")
def api_video(video_id):
    """A video's transcript + which lines match a query, for inline expand on the
    search page (no navigation)."""
    if not db.exists():
        return jsonify({"error": "store not built yet"}), 503
    q = (request.args.get("q") or "").strip()
    conn = db.connect() if q else db.connect_ro()
    matched, roman_terms, urdu_terms = [], [], []
    try:
        data = search.get_video(conn, video_id)
        if data is None:
            return jsonify({"error": "no such video"}), 404
        if q:
            matched = set(search.video_matches(conn, video_id, q))
            roman_terms, urdu_terms = search.query_highlight_terms(conn, q)
    finally:
        conn.close()
    return jsonify({
        "id": data["id"],
        "title": data["title"],
        "youtube_id": search.youtube_id(data["youtube_url"]),
        "youtube_url": data["youtube_url"],
        "roman_terms": roman_terms,
        "urdu_terms": urdu_terms,
        "segments": [
            {
                "seg_id": s["segment_id"],
                "t": int(s["start_time"]),
                "ts": _hhmmss(s["start_time"]),
                "roman": s["roman_text"],
                "urdu": s["urdu_text"],
                "match": s["segment_id"] in matched,
            }
            for s in data["segments"]
        ],
    })


@app.route("/api/romanize", methods=["POST"])
def api_romanize():
    """On-demand transliteration for the segments a page is showing. The frontend
    posts the segment ids that lack Roman; we transliterate the missing ones
    (cached, so at most once) and return {id: roman}."""
    if not db.exists():
        return jsonify({"error": "store not built yet", "roman": {}}), 503
    ids = (request.get_json(silent=True) or {}).get("ids") or []
    ids = [int(i) for i in ids][:50]  # bound the work per request
    conn = db.connect()
    try:
        out = transliterate.ensure(conn, ids)
    finally:
        conn.close()
    return jsonify({"roman": {str(k): v for k, v in out.items()}})


@app.route("/api/transcribe", methods=["POST"])
def api_transcribe():
    """Enqueue a Soniox transcription for a pasted YouTube link that isn't in the
    library yet. A worker picks it up; progress shows on the dashboard."""
    if not db.exists():
        return jsonify({"ok": False, "error": "store not built yet"}), 503
    url = ((request.get_json(silent=True) or {}).get("url") or "").strip()
    yt = search.youtube_id(url)
    if not yt:
        return jsonify({"ok": False, "error": "not a YouTube link"}), 400
    conn = db.connect()
    try:
        if search.find_video_by_youtube(conn, url):
            return jsonify({"ok": False, "error": "already in the library"}), 409
        active = jobs.active_for_url(conn, url)
        if active:
            return jsonify({"ok": True, "job_id": active[0], "status": active[1]})
        job_id = jobs.enqueue_transcribe(conn, url)
    finally:
        conn.close()
    return jsonify({"ok": True, "job_id": job_id, "status": "queued"})


@app.route("/upload")
def upload_page():
    """Dedicated page: upload audio → Soniox transcript → romanize → karaoke."""
    return render_template("upload.html", max_mb=config.MAX_UPLOAD_MB, max_files=config.MAX_BATCH_FILES)


@app.route("/uploads")
def uploads_page():
    """Dedicated list of user-uploaded audio: every upload newest-first, plus
    any upload job still in flight — the one place to find them all."""
    if not db.exists():
        return render_template("uploads.html", uploads=[], active_jobs=[])
    conn = db.connect_ro()
    try:
        rows = conn.execute(
            """
            SELECT v.id, v.title, v.uploaded_at,
                   COUNT(s.id) AS segments,
                   COUNT(COALESCE(NULLIF(TRIM(s.roman_clean),''), s.roman_text)) AS roman_done
            FROM videos v LEFT JOIN segments s ON s.video_id = v.id
            WHERE v.source = 'user_upload'
            GROUP BY v.id
            ORDER BY v.uploaded_at DESC
            """
        ).fetchall()
        active = conn.execute(
            "SELECT id, title, status, detail, progress FROM jobs "
            "WHERE kind='upload' AND status IN ('queued','running') ORDER BY id DESC"
        ).fetchall()
    finally:
        conn.close()
    uploads = [
        {"id": r[0], "title": r[1], "uploaded_at": r[2], "segments": r[3], "roman_done": r[4]}
        for r in rows
    ]
    active_jobs = [
        {"id": r[0], "title": r[1], "status": r[2], "detail": r[3], "progress": r[4]}
        for r in active
    ]
    return render_template("uploads.html", uploads=uploads, active_jobs=active_jobs)


@app.route("/video/<int:video_id>/export.csv")
def video_export_csv(video_id):
    """Download a video's transcript as CSV: timestamp, urdu, roman."""
    if not db.exists():
        abort(404)
    conn = db.connect_ro()
    try:
        data = search.get_video(conn, video_id)
    finally:
        conn.close()
    if data is None:
        abort(404)
    blob = export.transcript_csv(data)
    safe = "".join(c for c in (data["title"] or "transcript") if c.isalnum() or c in " -_")[:60].strip()
    return app.response_class(
        blob, mimetype="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{safe or "transcript"}.csv"'},
    )


@app.route("/api/upload_audio", methods=["POST"])
def api_upload_audio():
    """Accept a user audio file, save it, and enqueue a Soniox transcription job.
    A worker transcribes + romanizes it (source='user_upload'), after which it is
    searchable and readable like any other video, with a karaoke player. Progress
    polls via /api/job/<id>, same as a YouTube transcribe."""
    if not db.exists():
        return jsonify({"ok": False, "error": "store not built yet"}), 503
    f = request.files.get("audio")
    if not f or not f.filename:
        return jsonify({"ok": False, "error": "no audio file"}), 400
    # Any format is accepted: the worker converts everything to mp3 with ffmpeg
    # and rejects files that aren't decodable audio. Keep only a sane extension.
    ext = f.filename.rsplit(".", 1)[-1].lower() if "." in f.filename else "bin"
    ext = "".join(c for c in ext if c.isalnum())[:8] or "bin"

    os.makedirs(config.UPLOAD_DIR, exist_ok=True)
    dest = os.path.join(config.UPLOAD_DIR, f"{uuid.uuid4().hex}.{ext}")
    f.save(dest)
    if os.path.getsize(dest) == 0:
        os.remove(dest)
        return jsonify({"ok": False, "error": "empty file"}), 400

    title = (request.form.get("title") or "").strip()
    if not title:
        # Nicely-titled fallback from the filename: "meri_recording-2.m4a" -> "Meri Recording 2"
        stem = os.path.splitext(secure_filename(f.filename))[0]
        title = " ".join(w.capitalize() for w in stem.replace("_", " ").replace("-", " ").split()) or "Untitled Upload"
    conn = db.connect()
    try:
        job_id = jobs.enqueue_upload(conn, dest, title)
    finally:
        conn.close()
    return jsonify({"ok": True, "job_id": job_id, "status": "queued"})


@app.route("/media/<int:video_id>")
def media(video_id):
    """Serve a user-uploaded video's audio file for the karaoke player."""
    conn = db.connect_ro()
    try:
        row = conn.execute(
            "SELECT audio_path FROM videos WHERE id=? AND source='user_upload'", (video_id,)
        ).fetchone()
    finally:
        conn.close()
    if not row or not row[0] or not os.path.exists(row[0]):
        abort(404)
    return send_file(row[0], conditional=True)  # conditional → range requests, so <audio> can seek


@app.route("/api/upload_cookies", methods=["POST"])
def api_upload_cookies():
    """Save an uploaded YouTube cookies.txt to the configured path, so new-video
    downloads can authenticate — and it can be refreshed the same way when the
    cookies expire, without server access."""
    if not config.YT_COOKIES:
        return jsonify({"ok": False, "error": "Cookie path isn't configured on the server."}), 400
    f = request.files.get("cookies")
    raw = f.read() if f else (request.get_data() or b"")
    try:
        text = raw.decode("utf-8", "replace")
    except Exception:
        text = ""
    # sanity-check it looks like a Netscape cookie file with YouTube cookies
    if "youtube.com" not in text or "\t" not in text:
        return jsonify({"ok": False,
                        "error": "That doesn't look like a YouTube cookies.txt (Netscape format)."}), 400
    header = "" if text.lstrip().startswith("# Netscape") else "# Netscape HTTP Cookie File\n"
    try:
        with open(config.YT_COOKIES, "w", encoding="utf-8") as out:
            out.write(header + text)
        os.chmod(config.YT_COOKIES, 0o600)
    except OSError as e:
        return jsonify({"ok": False, "error": f"Could not save: {e}"}), 500
    n_yt = sum(1 for ln in text.splitlines() if "youtube.com" in ln and not ln.startswith("#"))
    return jsonify({"ok": True, "youtube_cookies": n_yt})


@app.route("/api/sync_channel", methods=["POST"])
def api_sync_channel():
    """Scan a YouTube channel (or playlist) and queue transcription for every
    upload that isn't in the library yet — so a whole backlog of new videos can
    be caught up in one paste, instead of one link at a time."""
    if not db.exists():
        return jsonify({"ok": False, "error": "store not built yet"}), 503
    url = ((request.get_json(silent=True) or {}).get("url") or "").strip()
    if not url:
        return jsonify({"ok": False, "error": "Paste a channel or playlist link."}), 400
    conn = db.connect()
    try:
        try:
            videos = transcribe.list_channel_videos(url)
        except transcribe.TranscribeError as e:
            return jsonify({"ok": False, "error": str(e)}), 200
        if not videos:
            return jsonify({"ok": False,
                            "error": "No videos found at that link — check it's a channel or playlist URL."}), 200
        already = queued = 0
        queued_titles = []
        for v in videos:
            canonical = f"https://www.youtube.com/watch?v={v['id']}"
            if transcribe.existing_video(conn, v["id"]):
                already += 1
                continue
            if jobs.active_for_url(conn, canonical):
                continue  # already queued/running from an earlier sync
            jobs.enqueue_transcribe(conn, canonical, title=v["title"])
            queued += 1
            if len(queued_titles) < 50:
                queued_titles.append(v["title"])
        return jsonify({
            "ok": True, "found": len(videos), "already": already, "queued": queued,
            "titles": queued_titles,
            "cookies_ready": bool(config.YT_COOKIES and os.path.exists(config.YT_COOKIES)),
        })
    finally:
        conn.close()


@app.route("/api/romanize_video", methods=["POST"])
def api_romanize_video():
    """Enqueue background romanization of a whole video, so the user can keep
    browsing while it runs. Returns the job to poll for progress."""
    if not db.exists():
        return jsonify({"ok": False, "error": "store not built yet"}), 503
    video_id = (request.get_json(silent=True) or {}).get("video_id")
    if not video_id:
        return jsonify({"ok": False, "error": "video_id required"}), 400
    conn = db.connect()
    try:
        data = search.get_video(conn, int(video_id))
        if data is None:
            return jsonify({"ok": False, "error": "no such video"}), 404
        pending = sum(1 for s in data["segments"] if s["roman_text"] is None)
        if pending == 0:
            return jsonify({"ok": True, "job_id": None, "status": "done", "progress": 100})
        # tentative wall-clock: ~25-line batches at roughly 12s per LLM call
        eta_minutes = max(1, ((pending + 24) // 25 * 12 + 59) // 60)
        active = jobs.active_romanize(conn, int(video_id))
        if active:
            return jsonify({"ok": True, "job_id": active[0], "status": active[1],
                            "pending": pending, "eta_minutes": eta_minutes})
        job_id = jobs.enqueue_romanize(conn, int(video_id), title=data["title"])
    finally:
        conn.close()
    return jsonify({"ok": True, "job_id": job_id, "status": "queued", "progress": 0,
                    "pending": pending, "eta_minutes": eta_minutes})


@app.route("/api/romanize_all", methods=["POST"])
def api_romanize_all():
    """Enqueue a background pass that romanizes every pending line in the library."""
    if not db.exists():
        return jsonify({"ok": False, "error": "store not built yet"}), 503
    conn = db.connect()
    try:
        pending = conn.execute(
            "SELECT COUNT(*) FROM segments WHERE roman_text IS NULL"
        ).fetchone()[0]
        if pending == 0:
            return jsonify({"ok": True, "job_id": None, "status": "done", "progress": 100})
        active = jobs.active_romanize_all(conn)
        if active:
            return jsonify({"ok": True, "job_id": active[0], "status": active[1]})
        job_id = jobs.enqueue_romanize_all(conn)
    finally:
        conn.close()
    return jsonify({"ok": True, "job_id": job_id, "status": "queued", "progress": 0})


@app.route("/api/job/<int:job_id>")
def api_job(job_id):
    if not db.exists():
        return jsonify({"error": "store not built yet"}), 503
    conn = db.connect_ro()
    try:
        job = jobs.get(conn, job_id)
    finally:
        conn.close()
    if job is None:
        return jsonify({"error": "no such job"}), 404
    return jsonify(job)


@app.route("/api/jobs")
def api_jobs():
    if not db.exists():
        return jsonify({"jobs": []})
    conn = db.connect_ro()
    try:
        rows = jobs.recent(conn, limit=int(request.args.get("limit", 25)))
    finally:
        conn.close()
    return jsonify({"jobs": rows})


@app.route("/dashboard")
def dashboard():
    if not db.exists():
        return render_template("dashboard.html", no_store=True)
    conn = db.connect_ro()
    try:
        stats = {
            "videos": conn.execute("SELECT COUNT(*) FROM videos").fetchone()[0],
            "videos_soniox": conn.execute(
                "SELECT COUNT(*) FROM videos WHERE source = 'soniox'"
            ).fetchone()[0],
            "segments": conn.execute("SELECT COUNT(*) FROM segments").fetchone()[0],
            "romanized": conn.execute(
                "SELECT COUNT(*) FROM segments WHERE roman_text IS NOT NULL"
            ).fetchone()[0],
        }
        stats["pct"] = (100.0 * stats["romanized"] / stats["segments"]) if stats["segments"] else 0.0
        stats["pending"] = stats["segments"] - stats["romanized"]
        # DeepSeek ≈ $0.00006 per segment.
        stats["est"] = round(stats["pending"] * 0.00006, 2)
        active_all = jobs.active_romanize_all(conn)
        active_all_job = active_all[0] if active_all else None
        job_list = jobs.recent(conn, limit=15)
        romanized_rows = conn.execute(
            """
            SELECT v.id, v.title, COUNT(s.roman_text), COUNT(*), MAX(s.roman_at)
            FROM videos v JOIN segments s ON s.video_id = v.id
            WHERE s.roman_at IS NOT NULL
            GROUP BY v.id ORDER BY MAX(s.roman_at) DESC LIMIT 15
            """
        ).fetchall()
    finally:
        conn.close()
    yt_ready = bool(config.YT_COOKIES and os.path.exists(config.YT_COOKIES))
    return render_template(
        "dashboard.html", no_store=False, stats=stats, job_list=job_list,
        active_all_job=active_all_job, yt_ready=yt_ready,
        romanized=[
            {"id": r[0], "title": r[1], "done": r[2], "total": r[3], "last": r[4]}
            for r in romanized_rows
        ],
    )


@app.route("/feedback")
def feedback_page():
    return render_template("feedback.html", sent=False)


@app.route("/api/feedback", methods=["POST"])
def api_feedback():
    """Record a feature request or bug report as one JSON line on disk."""
    data = request.get_json(silent=True) or request.form
    message = (data.get("message") or "").strip()
    if not message:
        return jsonify({"ok": False, "error": "message is required"}), 400
    record = {
        "ts": datetime.datetime.utcnow().isoformat() + "Z",
        "kind": (data.get("kind") or "feedback")[:20],
        "message": message[:5000],
        "email": (data.get("email") or "").strip()[:200],
        "page": (data.get("page") or "")[:300],
        "ip": request.headers.get("X-Real-IP") or request.remote_addr,
    }
    with open(config.FEEDBACK_PATH, "a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")
    return jsonify({"ok": True})


@app.route("/library")
def library_page():
    """Retired: the creator library (Saved/Romanized/History/Searches) was a
    grab-bag that duplicated /videos and /dashboard; its one useful part (search
    usage) now lives on /usage. Kept as a redirect so old links don't break;
    saving (★) still works, it just has no dedicated list page."""
    return redirect(url_for("usage_page"))


@app.route("/usage")
def usage_page():
    """Owner usage dashboard: is the platform being used? Search + upload
    activity from data already logged (no per-visitor tracking exists)."""
    if not db.exists():
        return render_template("usage.html", no_store=True, stats=None)
    conn = db.connect_ro()
    try:
        stats = library.usage_stats(conn)
    finally:
        conn.close()
    return render_template("usage.html", no_store=False, stats=stats)


@app.route("/api/save/video", methods=["POST"])
def api_save_video():
    if not db.exists():
        return jsonify({"ok": False, "error": "store not built yet"}), 503
    d = request.get_json(silent=True) or {}
    video_id = d.get("video_id")
    if not video_id:
        return jsonify({"ok": False, "error": "video_id required"}), 400
    conn = db.connect()
    try:
        res = library.toggle_video(conn, int(video_id), tags=d.get("tags"))
    finally:
        conn.close()
    return jsonify({"ok": True, **res})


@app.route("/api/save/segment", methods=["POST"])
def api_save_segment():
    if not db.exists():
        return jsonify({"ok": False, "error": "store not built yet"}), 503
    d = request.get_json(silent=True) or {}
    video_id, segment_id = d.get("video_id"), d.get("segment_id")
    if not video_id or not segment_id:
        return jsonify({"ok": False, "error": "video_id and segment_id required"}), 400
    conn = db.connect()
    try:
        res = library.toggle_segment(conn, int(video_id), int(segment_id),
                                     start_time=d.get("start_time"), tags=d.get("tags"))
    finally:
        conn.close()
    return jsonify({"ok": True, **res})


@app.route("/api/bookmark/<int:bookmark_id>", methods=["DELETE"])
def api_bookmark_delete(bookmark_id):
    if not db.exists():
        return jsonify({"ok": False, "error": "store not built yet"}), 503
    conn = db.connect()
    try:
        library.delete(conn, bookmark_id)
    finally:
        conn.close()
    return jsonify({"ok": True})


@app.route("/api/bookmark/<int:bookmark_id>/tag", methods=["POST", "DELETE"])
def api_bookmark_tag(bookmark_id):
    if not db.exists():
        return jsonify({"ok": False, "error": "store not built yet"}), 503
    d = request.get_json(silent=True) or {}
    tag = (d.get("tag") or "").strip()
    if not tag:
        return jsonify({"ok": False, "error": "tag required"}), 400
    conn = db.connect()
    try:
        if request.method == "DELETE":
            library.remove_tag(conn, bookmark_id, tag)
        else:
            library.add_tag(conn, bookmark_id, tag)
    finally:
        conn.close()
    return jsonify({"ok": True})


@app.route("/health")
def health():
    return jsonify({"status": "ok", "store": db.exists()})


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5060, debug=True)
