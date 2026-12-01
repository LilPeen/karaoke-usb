#!/usr/bin/env python3
"""Karaoke USB maker: the web app.

Search YouTube (yt-dlp) or paste a link -> the download lands in <root>/Drop (yt-dlp directly, or through a MeTube
instance if you already run one) -> karaoke.py converts it -> listed here with an HD player, a per-song USB download
and a whole-USB zip. Songs without a karaoke version get the singer removed and lyrics burned in (lyrics.py).

No login by default: it is meant for a LAN. If you expose it, put it behind your own reverse proxy + login.
Set ADMIN_PASSWORD to enable /admin/ (HTTP basic auth), where songs can also be removed.
"""
import asyncio, base64, hmac, json, os, re, shutil, subprocess, threading, time, urllib.parse, urllib.request, zipfile
from aiohttp import web
import karaoke as K
import lyrics as L

DOWNLOADER = os.environ.get("DOWNLOADER", "ytdlp").strip().lower()        # ytdlp | metube
METUBE = os.environ.get("METUBE_URL", "").rstrip("/")
FOLDER = os.environ.get("METUBE_FOLDER", "karaoke")
MAX_HEIGHT = int(os.environ.get("MAX_HEIGHT", "1080"))
SITE_TITLE = os.environ.get("SITE_TITLE", "Karaoke")
ADMIN_USER = os.environ.get("ADMIN_USER", "admin")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")
USER_HEADER = os.environ.get("USER_HEADER", "")          # e.g. Remote-User, if a trusted proxy in front sets it
TRUST_PROXY = os.environ.get("TRUST_PROXY", "0") == "1"   # trust X-Forwarded-For / X-Real-IP for the rate limit
PORT = int(os.environ.get("PORT", "8080"))
ADD_CAP_DAY = int(os.environ.get("ADD_LIMIT_DAY", "40"))
ADD_CAP_HOUR_IP = int(os.environ.get("ADD_LIMIT_HOUR_PER_IP", "15"))
URL_OK = re.compile(os.environ.get("ALLOWED_URL_REGEX", r"^https?://(www\.|m\.|music\.)?(youtube\.com|youtu\.be)/"), re.I)
JOBS = os.path.join(K.ROOT, ".jobs.json")
REMOVED = os.path.join(K.ROOT, ".removed")
DL_TMP = os.path.join(K.DROP, ".downloading")
LOCK = threading.Lock()
DLQ = []                     # yt-dlp mode: video ids waiting to download
DL_EVENT = threading.Event()
ADDS = []                    # (time, ip) for the add limits


def jload():
    try:
        return json.load(open(JOBS))
    except Exception:
        return {"jobs": {}, "pulled": {}}


def jsave(d):
    tmp = JOBS + ".tmp"
    json.dump(d, open(tmp, "w"), indent=1)
    os.replace(tmp, JOBS)


def who(req):
    return (req.headers.get(USER_HEADER) if USER_HEADER else None) or ("admin" if is_admin(req) else "guest")


def ip(req):
    if TRUST_PROXY:
        fwd = req.headers.get("X-Forwarded-For", "").split(",")[0].strip()
        return fwd or req.headers.get("X-Real-IP") or req.remote or "?"
    return req.remote or "?"


def is_admin(req):
    """Only on /admin/..., and only with ADMIN_PASSWORD set (the middleware has already checked it)."""
    return bool(ADMIN_PASSWORD) and req.path.startswith("/admin/")


def too_many(req):
    now = time.time()
    ADDS[:] = [a for a in ADDS if now - a[0] < 86400]
    if ADD_CAP_DAY and len(ADDS) >= ADD_CAP_DAY:
        return "That's the limit for today (%d songs), try again tomorrow" % ADD_CAP_DAY
    if ADD_CAP_HOUR_IP and sum(1 for t, i in ADDS if i == ip(req) and now - t < 3600) >= ADD_CAP_HOUR_IP:
        return "Slow down a bit, try again in an hour"
    return None


def vid(url):
    m = re.search(r"(?:v=|youtu\.be/|/shorts/|/live/)([A-Za-z0-9_-]{11})", url or "")
    return m.group(1) if m else (url or "")


# ---------- search / add ----------
async def search(req):
    q = (req.query.get("q") or "").strip()[:120]
    if not q:
        return web.json_response({"results": []})
    if req.query.get("mode") == "official":        # real music videos: lyrics.py takes the singer out and draws the lyrics
        if not re.search(r"official|video|audio", q, re.I):
            q += " official video"
    elif "karaoke" not in q.lower():
        q += " karaoke"
    proc = await asyncio.create_subprocess_exec("yt-dlp", "--flat-playlist", "-J", "--no-warnings", "ytsearch12:" + q,
                                                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), 40)
    except asyncio.TimeoutError:
        proc.kill()
        return web.json_response({"error": "YouTube search took too long, try again"}, status=504)
    try:
        ents = json.loads(out or b"{}").get("entries") or []
    except ValueError:
        ents = []
    have = {s.get("from_id") for s in K.load()["songs"].values()}
    res = []
    for e in ents:
        i = e.get("id")
        if not i or e.get("ie_key") not in (None, "Youtube"):
            continue
        d = int(e.get("duration") or 0)
        res.append({"id": i, "url": "https://www.youtube.com/watch?v=" + i, "title": e.get("title") or "",
                    "channel": e.get("channel") or e.get("uploader") or "", "dur": "%d:%02d" % (d // 60, d % 60) if d else "",
                    "thumb": "https://i.ytimg.com/vi/%s/mqdefault.jpg" % i, "have": i in have})
    return web.json_response({"results": res})


def metube_add(url):
    body = json.dumps({"url": url, "download_type": "video", "quality": str(MAX_HEIGHT), "format": "mp4", "codec": "auto",
                       "folder": FOLDER, "auto_start": True, "playlist_item_limit": 1}).encode()
    r = urllib.request.urlopen(urllib.request.Request(METUBE + "/add", data=body, headers={"Content-Type": "application/json"}),
                               timeout=30).read()
    st = json.loads(r or b"{}")
    if st.get("status") == "error":
        raise RuntimeError(st.get("msg") or "MeTube said no")


async def add(req):
    d = await req.json()
    url = str(d.get("url") or "").strip()
    if not URL_OK.match(url):
        return web.json_response({"error": "That link isn't allowed here"}, status=400)
    url = url.split("&list=")[0]
    i = vid(url)
    lim = too_many(req)
    if lim:
        return web.json_response({"error": lim}, status=429)
    with LOCK:
        j = jload()
        if i in j["jobs"] and j["jobs"][i]["status"] not in ("failed",):
            return web.json_response({"ok": True, "already": True})
    if DOWNLOADER == "metube":
        try:
            await asyncio.to_thread(metube_add, url)
        except Exception as e:
            return web.json_response({"error": "MeTube couldn't take it: %s" % e}, status=502)
    with LOCK:
        j = jload()
        j["jobs"][i] = {"url": url, "title": str(d.get("title") or url)[:150], "by": who(req), "at": time.time(), "status": "downloading"}
        jsave(j)
        if DOWNLOADER != "metube":
            DLQ.append(i)
            DL_EVENT.set()
    ADDS.append((time.time(), ip(req)))
    K.log("add", i, "by", who(req), ip(req))
    return web.json_response({"ok": True})


# ---------- downloads: yt-dlp directly ----------
def ytdlp_loop():
    with LOCK:                                      # resume downloads that were cut off by a restart
        for i, job in jload()["jobs"].items():
            if job.get("status") == "downloading" and i not in DLQ:
                DLQ.append(i)
    while True:
        if not DLQ:
            DL_EVENT.wait(30)
            DL_EVENT.clear()
            continue
        with LOCK:
            i = DLQ.pop(0)
            job = jload()["jobs"].get(i)
        if not job:
            continue
        try:
            name = ytdlp_one(job["url"], i)
            status = {"status": "converting", "file": name}
            K.log("downloaded:", name)
        except Exception as e:
            status = {"status": "failed", "error": str(e)[-200:]}
            K.log("download failed:", i, e)
        with LOCK:
            j = jload()
            if i in j["jobs"]:
                j["jobs"][i].update(status)
                jsave(j)


def ytdlp_one(url, i):
    tmp = os.path.join(DL_TMP, i)
    shutil.rmtree(tmp, ignore_errors=True)
    os.makedirs(tmp, exist_ok=True)
    h = MAX_HEIGHT
    cmd = ["yt-dlp", "--no-playlist", "--no-warnings", "--windows-filenames", "--no-mtime",
           "-f", "bv*[height<=%d][ext=mp4]+ba[ext=m4a]/bv*[height<=%d]+ba/b[height<=%d]/b" % (h, h, h),
           "--merge-output-format", "mp4", "-o", os.path.join(tmp, "%(title).150B [%(id)s].%(ext)s"), url]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=3600)
    files = [f for f in os.listdir(tmp) if not f.endswith((".part", ".ytdl")) and os.path.splitext(f)[1].lower() in K.VIDEO]
    if r.returncode != 0 or not files:
        shutil.rmtree(tmp, ignore_errors=True)
        err = (r.stderr or "").strip().splitlines()
        raise RuntimeError(err[-1] if err else "yt-dlp failed")
    fn = files[0]
    os.replace(os.path.join(tmp, files[0]), os.path.join(K.DROP, fn))
    shutil.rmtree(tmp, ignore_errors=True)
    return fn


# ---------- downloads: MeTube -> Drop ----------
def pull_loop():
    while True:
        try:
            pull_once()
        except Exception as e:
            K.log("pull error:", repr(e))
        time.sleep(15)


def pull_once():
    h = json.loads(urllib.request.urlopen(METUBE + "/history", timeout=20).read())
    with LOCK:
        j = jload()
    for it in h.get("done") or []:
        if (it.get("folder") or "").strip("/") != FOLDER:
            continue
        i = vid(it.get("url")) or it.get("id")
        key = "%s|%s" % (i, it.get("filename"))
        if key in j["pulled"]:
            continue
        job = j["jobs"].setdefault(i, {"url": it.get("url"), "title": it.get("title") or "", "by": "MeTube", "at": time.time()})
        if it.get("status") != "finished" or not it.get("filename"):
            job["status"], job["error"] = "failed", (it.get("msg") or it.get("error") or "download failed")[:200]
            j["pulled"][key] = time.time()
            continue
        fn = os.path.basename(it["filename"])
        rel = it["filename"] if "/" in it["filename"] else FOLDER + "/" + fn
        src = METUBE + "/download/" + urllib.parse.quote(rel)
        part = os.path.join(K.DROP, ".pull-" + fn)
        job["status"] = "copying"
        with LOCK:
            jsave(j)
        with urllib.request.urlopen(src, timeout=60) as r, open(part, "wb") as f:
            while True:
                b = r.read(1 << 20)
                if not b:
                    break
                f.write(b)
        name = "%s [%s]%s" % (os.path.splitext(fn)[0], i, os.path.splitext(fn)[1]) if len(i) == 11 and i not in fn else fn
        os.replace(part, os.path.join(K.DROP, name))
        job["status"], job["file"] = "converting", name
        j["pulled"][key] = time.time()
        with LOCK:
            jsave(j)
        K.log("pulled from MeTube:", fn)


def on_converted(src_name, song):
    """karaoke.py hook: mark the job ready (or failed)."""
    m = re.search(r"\[([A-Za-z0-9_-]{11})\]", src_name)
    with LOCK:
        j = jload()
        for i, job in j["jobs"].items():
            if job.get("file") == src_name or (m and i == m.group(1)):
                if song:
                    job["status"], job["song"] = "ready", song["file"]
                else:
                    job["status"], job["error"] = "failed", "couldn't convert this video"
        jsave(j)
    if song and L.needs_lyrics(src_name) and os.environ.get("AUTO_LYRICS", "1") == "1":
        try:                                       # not a karaoke version: take the singer out and draw the lyrics
            L.queue_song(song["n"])
            K.log("lyrics queued:", song["n"], song["file"])
        except Exception as e:
            K.log("lyrics queue:", repr(e))


# ---------- lyrics ----------
def find(st, n):
    return next(((k, x) for k, x in st["songs"].items() if x["n"] == n), (None, None))


async def lyrics_get(req):
    n = int(req.query.get("n") or 0)
    _, s = find(K.load(), n)
    if not s:
        return web.json_response({"error": "no such song"}, status=404)
    c = L.load_cache(n)
    return web.json_response({"n": n, "title": s["title"], "artist": s["artist"], "lyrics": "\n".join(c.get("text") or []),
                              "source": s.get("lyrics"), "error": c.get("error"), "busy": n in L.QUEUED})


async def lyrics_make(req):
    n = int((await req.json()).get("n") or 0)
    try:
        L.queue_song(n, who(req))
    except KeyError:
        return web.json_response({"error": "no such song"}, status=404)
    K.log("lyrics requested:", n, "by", who(req))
    return web.json_response({"ok": True})


async def lyrics_save(req):
    """Fix title / artist / words, then re-draw. A new title or artist also retries the lyrics database."""
    d = await req.json()
    n = int(d.get("n") or 0)
    if len(L.QUEUED) >= 15:
        return web.json_response({"error": "lots of songs are being worked on, try again in a few minutes"}, status=429)
    if n in L.QUEUED:
        return web.json_response({"error": "it's being worked on right now, try again when it's done"}, status=409)
    title, artist = K.clean(str(d.get("title") or "")), K.clean(str(d.get("artist") or "")) or "Unknown"
    text = [l.strip() for l in str(d.get("lyrics") or "").replace("\r", "").split("\n") if l.strip()][:400]
    if not title:
        return web.json_response({"error": "the song needs a title"}, status=400)
    with K.STATE_LOCK:
        st = K.load()
        key, s = find(st, n)
        if not s:
            return web.json_response({"error": "no such song"}, status=404)
        nkey = (artist + "|" + title).lower()
        if nkey != key and nkey in st["songs"]:
            return web.json_response({"error": "there's already a song called that (number %d)" % st["songs"][nkey]["n"]}, status=409)
        fname = "%d-%s-%s.mp4" % (n, title, artist)
        if fname != s["file"]:
            if os.path.exists(os.path.join(K.OUT, s["file"])):
                os.replace(os.path.join(K.OUT, s["file"]), os.path.join(K.OUT, fname))
            old_usb, new_usb = K.usb_name(s["file"]), K.usb_name(fname)
            if old_usb and os.path.exists(os.path.join(K.USB, old_usb)):
                os.replace(os.path.join(K.USB, old_usb), os.path.join(K.USB, new_usb))
            s["file"] = fname
        renamed = (title, artist) != (s["title"], s["artist"])
        s["title"], s["artist"] = title, artist
        del st["songs"][key]
        st["songs"][nkey] = s
        K.save(st)
        K.write_lists(st)
    c = L.load_cache(n)
    if text and text != (c.get("text") or []):
        c["user_text"] = text
    elif not text:
        c["user_text"] = None
    c.pop("error", None)
    L.save_cache(n, c)
    if (s.get("lyrics") and (c.get("user_text") or renamed)) or d.get("make"):     # karaoke versions: a rename is just a rename
        L.queue_song(n, who(req))
    K.log("lyrics edited:", n, fname, "by", who(req))
    return web.json_response({"ok": True})


# ---------- status / files ----------
async def status(req):
    st = K.load()
    songs = sorted(st["songs"].values(), key=lambda x: x["n"])
    with LOCK:
        j = jload()
    now = time.time()
    jobs = [dict(v, id=k) for k, v in j["jobs"].items() if v.get("status") != "ready" and now - v.get("at", 0) < 3 * 86400]
    jobs.sort(key=lambda x: -x.get("at", 0))
    jobs = [{"id": "L%d" % n, "title": q["title"], "status": "lyrics", "by": q["stage"]} for n, q in list(L.QUEUED.items())] + jobs
    return web.json_response({"songs": [{"n": s["n"], "title": s["title"], "artist": s["artist"], "file": K.usb_name(s["file"]), "hd": s["file"],
                                         "v": ver(s["file"]), "lyrics": s.get("lyrics"), "busy": s["n"] in L.QUEUED} for s in songs],
                              "jobs": jobs[:40], "now": K.CURRENT.get("name"), "admin": is_admin(req), "me": who(req),
                              "title": SITE_TITLE, "usb": bool(K.USB_EXT), "usb_dir": K.USB_DIR, "admin_on": bool(ADMIN_PASSWORD)})


def ver(fname):
    """Changes whenever the song is redrawn, so links never get an old copy from a cache."""
    try:
        return int(os.path.getmtime(os.path.join(K.OUT, fname)))
    except OSError:
        return 0


def safe_file(folder, name, exts):
    name = os.path.basename(name)
    p = os.path.join(folder, name)
    if not name.endswith(exts) or not os.path.isfile(p):
        raise web.HTTPNotFound()
    return p


async def song(req):        # HD master, streamed by the site's player (or downloaded)
    p = safe_file(K.OUT, req.match_info["name"], (".mp4",))
    if req.query.get("play"):
        return web.FileResponse(p, headers={"Content-Type": "video/mp4", "Cache-Control": "no-store"})
    return web.FileResponse(p, headers={"Cache-Control": "no-store", "Content-Disposition": "attachment; filename*=UTF-8''" + urllib.parse.quote(os.path.basename(p))})


async def usb_file(req):    # the USB copy of one song
    if not K.USB_EXT:
        raise web.HTTPNotFound()
    p = safe_file(K.USB, req.match_info["name"], (K.USB_EXT,))
    return web.FileResponse(p, headers={"Cache-Control": "no-store", "Content-Disposition": "attachment; filename*=UTF-8''" + urllib.parse.quote(os.path.basename(p))})


async def usbzip(req):
    if not K.USB_EXT:
        raise web.HTTPNotFound()
    files = sorted(f for f in os.listdir(K.USB) if f.endswith((K.USB_EXT, ".txt", ".csv")) and ".part" not in f)
    resp = web.StreamResponse(headers={"Content-Type": "application/zip", "Cache-Control": "no-store",
                                       "Content-Disposition": 'attachment; filename="karaoke-usb-%s.zip"' % time.strftime("%Y%m%d")})
    await resp.prepare(req)
    r, w = os.pipe()

    def writer():
        with os.fdopen(w, "wb") as f, zipfile.ZipFile(f, "w", zipfile.ZIP_STORED, allowZip64=True) as z:
            for fn in files:
                z.write(os.path.join(K.USB, fn), K.USB_DIR + "/" + fn)
    t = threading.Thread(target=writer, daemon=True)
    t.start()
    loop = asyncio.get_running_loop()
    try:
        while True:
            b = await loop.run_in_executor(None, os.read, r, 1 << 20)
            if not b:
                break
            await resp.write(b)
    finally:
        os.close(r)
    await resp.write_eof()
    return resp


async def remove(req):             # /admin/ only
    if not is_admin(req):
        return web.json_response({"error": "admins only"}, status=403)
    n = int((await req.json()).get("n") or 0)
    with K.STATE_LOCK:
        st = K.load()
        for key, s in list(st["songs"].items()):
            if s["n"] == n:
                os.makedirs(REMOVED, exist_ok=True)
                p = os.path.join(K.OUT, s["file"])
                if os.path.exists(p):
                    os.replace(p, os.path.join(REMOVED, s["file"]))       # kept, not deleted
                K.drop_usb(s["file"], to=REMOVED)
                del st["songs"][key]
                K.save(st)
                K.write_lists(st)
                K.log("removed", s["file"], "by", who(req))
                return web.json_response({"ok": True})
    return web.json_response({"error": "no such song"}, status=404)


async def index(req):
    return web.FileResponse(os.path.join(os.path.dirname(__file__), "index.html"), headers={"Cache-Control": "no-cache"})


async def to_admin(req):
    raise web.HTTPFound("/admin/")


async def healthz(req):
    return web.Response(text="ok")


@web.middleware
async def guard(req, handler):
    if req.path == "/admin" or req.path.startswith("/admin/"):
        if not ADMIN_PASSWORD:
            raise web.HTTPNotFound()
        ok = False
        auth = req.headers.get("Authorization", "")
        if auth.startswith("Basic "):
            try:
                u, _, pw = base64.b64decode(auth[6:]).decode().partition(":")
                ok = hmac.compare_digest(u, ADMIN_USER) & hmac.compare_digest(pw, ADMIN_PASSWORD)
            except Exception:
                ok = False
        if not ok:
            return web.Response(status=401, text="login needed", headers={"WWW-Authenticate": 'Basic realm="karaoke admin"'})
    resp = await handler(req)
    resp.headers["X-Robots-Tag"] = "noindex, nofollow"
    return resp


def main():
    for d in (K.DROP, K.OUT, K.USB, K.DONE, K.FAILED, DL_TMP):
        os.makedirs(d, exist_ok=True)
    K.backfill()
    K.ON_DONE = on_converted
    L.start()
    threading.Thread(target=K.main, daemon=True).start()
    if DOWNLOADER == "metube":
        if not METUBE:
            raise SystemExit("DOWNLOADER=metube needs METUBE_URL")
        threading.Thread(target=pull_loop, daemon=True).start()
    else:
        threading.Thread(target=ytdlp_loop, daemon=True).start()
    app = web.Application(middlewares=[guard], client_max_size=1 << 16)
    # the same site twice: / (open) and /admin/ (basic auth; admins also get remove)
    for p in ("", "/admin"):
        app.add_routes([web.get(p + "/", index), web.get(p + "/api/search", search),
                        web.post(p + "/api/add", add), web.get(p + "/api/status", status),
                        web.get(p + "/api/lyrics", lyrics_get), web.post(p + "/api/lyrics/make", lyrics_make), web.post(p + "/api/lyrics/save", lyrics_save),
                        web.get(p + "/song/{name}", song), web.get(p + "/usb/{name}", usb_file), web.get(p + "/usb.zip", usbzip)])
    app.add_routes([web.get("/healthz", healthz), web.post("/admin/api/remove", remove),
                    web.get("/admin", to_admin)])
    K.log("web app on :%d, downloader: %s" % (PORT, DOWNLOADER))
    web.run_app(app, port=PORT, access_log=None, print=None)


if __name__ == "__main__":
    main()
