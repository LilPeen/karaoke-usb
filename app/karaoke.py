#!/usr/bin/env python3
"""Karaoke USB maker: the converter.

Drop video (or audio) files in <root>/Drop. Every 20 s each finished file is converted to
  1. an HD master  <root>/MP4/80001-Title-Artist.mp4  (H.264 High 4.1, max 1080p30, AAC 48 kHz stereo, loudness evened
     out so songs play at the same volume, faststart) -- this is what the web player streams, and
  2. a USB copy    <root>/USB/KARAOKE/80001-Title-Artist.mpg  in the format your machine plays (USB_FORMAT, default
     MPEG-1 VCD: many karaoke machines only play MPEG-1 .mpg from their USB input), plus songlist.csv / songlist.txt.
Copy the KARAOKE folder to the root of a FAT32 stick (the web app can download it as a zip).
The original goes to Drop/.done (never deleted); failures go to Drop/.failed with a .log next to them.

Naming: "Artist - Title (Karaoke Version)" and "Title - Artist | Karaoke Version | KaraFun" are understood; junk like
[HD], (Lyrics), Instrumental is dropped. To force it, name the file "Artist - Title".
Song numbers are stable: the same artist + title keeps its number.
"""
import csv, json, os, re, shutil, subprocess, sys, threading, time

ROOT = os.environ.get("KARAOKE_ROOT", "/karaoke")
DROP = os.path.join(ROOT, "Drop")
OUT = os.path.join(ROOT, "MP4")                                           # HD masters (web player)
USB_DIR = os.environ.get("USB_DIR_NAME", "KARAOKE")
USB = os.path.join(ROOT, "USB", USB_DIR)                                  # what goes on the stick
USB_FORMAT = os.environ.get("USB_FORMAT", "vcd").strip().lower()
DONE, FAILED = os.path.join(DROP, ".done"), os.path.join(DROP, ".failed")
STATE = os.path.join(ROOT, ".state.json")
FIRST = int(os.environ.get("FIRST_NUMBER", "80001"))
THREADS = os.environ.get("FFMPEG_THREADS", "4")
VIDEO = {".mp4", ".mkv", ".webm", ".mov", ".avi", ".m4v", ".flv", ".wmv", ".mpg", ".mpeg", ".ts", ".3gp",
         ".mp3", ".m4a", ".flac", ".wav", ".ogg", ".opus", ".aac"}       # audio-only: plain background + lyrics (lyrics.py)
JUNK = re.compile(r"\s*[\(\[\{][^\)\]\}]*\b(karaoke|instrumental|lyrics?|hd|hq|4k|1080p|720p|official|video|audio|"
                  r"backing track|sing ?along|no vocals?|with vocals?|minus one|version|radio( edit)?|explicit|clean|\w+\.(?:com|net|org|tv))\b[^\)\]\}]*[\)\]\}]", re.I)
JUNK_TAIL = re.compile(r"\s*\b(karaoke( version)?|instrumental( version)?|with lyrics|lyrics|sing king|karafun|"
                       r"backing track|no vocals?)\s*$", re.I)
CURRENT = {}                 # what is converting now (shown on the site)
ON_DONE = None               # web.py hook(src_name, song_or_None)
STATE_LOCK = threading.RLock()
BAD = re.compile(r'[<>:"/\\|?*\x00-\x1f]')

# USB copy formats: (extension, ffmpeg output args). "vcd" is the safe default for machines that only play MPEG-1.
USB_FORMATS = {
    "vcd":      (".mpg", ["-target", "ntsc-vcd"]),                        # MPEG-1 352x240, plays almost everywhere
    "vcd-pal":  (".mpg", ["-target", "pal-vcd"]),                         # MPEG-1 352x288
    "dvd":      (".mpg", ["-target", "ntsc-dvd", "-aspect", "16:9"]),     # MPEG-2 720x480 (sharper, needs MPEG-2 support)
    "dvd-pal":  (".mpg", ["-target", "pal-dvd", "-aspect", "16:9"]),      # MPEG-2 720x576
    "mpeg1hq":  (".mpg", ["-c:v", "mpeg1video", "-s", "720x480", "-r", "30000/1001", "-b:v", "4000k", "-maxrate", "5000k",
                          "-bufsize", "1835k", "-aspect", "16:9", "-c:a", "mp2", "-b:a", "224k", "-ar", "44100", "-ac", "2", "-f", "mpeg"]),
    "mp4":      (".mp4", None),                                           # machine plays H.264 MP4: copy the HD master
    "none":     (None, None),                                             # web player only, no USB folder
}
if USB_FORMAT not in USB_FORMATS:
    raise SystemExit("USB_FORMAT must be one of: " + ", ".join(USB_FORMATS))
USB_EXT = USB_FORMATS[USB_FORMAT][0]


def log(*a):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), *a, flush=True)


def load():
    try:
        return json.load(open(STATE))
    except Exception:
        return {"next": FIRST, "songs": {}}          # songs: "artist|title" (lower) -> {"n", "title", "artist", "file"}


def save(st):
    tmp = STATE + ".tmp"
    json.dump(st, open(tmp, "w"), indent=1)
    os.replace(tmp, STATE)


def clean(s):
    s = BAD.sub(" ", s).replace("_", " ")
    s = re.sub(r"\s*[-–—]\s*", " ", s)               # the dash is the separator in the file name
    s = re.sub(r"\s+", " ", s).strip(" .")
    return s[:60]


def parse(stem):
    """-> (title, artist)"""
    s = stem
    s = re.sub(r"\s*\[[A-Za-z0-9_-]{11}\]\s*$", "", s)      # yt-dlp's [videoid]
    s = s.replace("＂", '"').replace("｜", "|").replace("：", ":")
    karafun = bool(re.search(r"karafun", s, re.I))
    parts = [p.strip() for p in s.split("|")]
    s = parts[0]
    for _ in range(3):
        s = JUNK.sub("", s)
        s = JUNK_TAIL.sub("", s).strip(" -–—|")
    m = re.split(r"\s+[-–—]\s+|\s*[-–—]{1,2}\s*(?=[A-Z])", s, maxsplit=1)
    if len(m) == 2 and m[0].strip() and m[1].strip():
        a, b = m[0].strip(), m[1].strip()
        title, artist = (a, b) if karafun else (b, a)    # KaraFun: "Title - Artist"; most others: "Artist - Title"
    elif len(parts) > 1 and parts[1] and not re.search(r"karaoke|karafun|lyrics?|official|instrumental", parts[1], re.I):
        title, artist = s.strip(), JUNK.sub("", parts[1]).strip()       # "Title | Artist"
    else:
        title, artist = s.strip(), "Unknown"
    if re.match(r'^["“].*["”]$', title):
        title = title[1:-1]
    return clean(title) or "Untitled", clean(artist) or "Unknown"


def probe(path):
    r = subprocess.run(["ffprobe", "-v", "error", "-print_format", "json", "-show_streams", "-show_format", path],
                       capture_output=True, text=True, timeout=120)
    return json.loads(r.stdout or "{}")


def convert(src, dst, logf):
    info = probe(src)
    vs = [s for s in info.get("streams", []) if s.get("codec_type") == "video" and not (s.get("disposition") or {}).get("attached_pic")]
    if not [s for s in info.get("streams", []) if s.get("codec_type") == "audio"]:
        raise RuntimeError("no sound in this file")
    tmp = dst + ".part.mp4"
    if vs:
        inp = ["-i", src, "-map", "0:v:0", "-map", "0:a:0"]
    else:      # audio only: a plain background for now; lyrics.py then draws the lyrics on it
        inp = ["-f", "lavfi", "-i", "color=c=0x15121f:s=1280x720:r=30", "-i", src, "-map", "0:v", "-map", "1:a:0", "-shortest"]
    cmd = ["nice", "-n", "15", "ffmpeg", "-hide_banner", "-nostdin", "-y", *inp, "-sn", "-dn", "-map_metadata", "-1",
           "-vf", "scale='min(1920,iw)':'min(1080,ih)':force_original_aspect_ratio=decrease:force_divisible_by=2,fps='min(30,source_fps)',format=yuv420p",
           "-c:v", "libx264", "-preset", "medium", "-crf", "20", "-profile:v", "high", "-level", "4.1",
           "-maxrate", "8M", "-bufsize", "16M", "-g", "60",
           "-af", "loudnorm=I=-14:TP=-1.5:LRA=11,aresample=48000", "-c:a", "aac", "-b:a", "192k", "-ac", "2",
           "-movflags", "+faststart", "-threads", THREADS, tmp]
    with open(logf, "w") as lf:
        r = subprocess.run(cmd, stdout=lf, stderr=subprocess.STDOUT, timeout=4 * 3600)
    if r.returncode != 0 or not os.path.exists(tmp) or os.path.getsize(tmp) < 100_000:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise RuntimeError("ffmpeg failed (exit %s), see the .log" % r.returncode)
    if os.path.getsize(tmp) >= 4 * 1024 ** 3 - 1:
        os.remove(tmp)
        raise RuntimeError("result is over 4 GB, too big for a FAT32 stick")
    os.replace(tmp, dst)
    os.remove(logf)


def usb_name(fname):
    """HD master file name -> the USB copy's file name (None when USB_FORMAT=none)."""
    return os.path.splitext(fname)[0] + USB_EXT if USB_EXT else None


def make_usb(mp4, fmt=None, dst=None):
    """HD master -> the copy the karaoke machine plays from USB."""
    fmt = fmt or USB_FORMAT
    ext, args = USB_FORMATS[fmt]
    if not ext:
        return None
    dst = dst or os.path.join(USB, os.path.splitext(os.path.basename(mp4))[0] + ext)
    tmp = dst + ".part" + ext
    if args is None:                                     # mp4: the master itself is fine
        shutil.copyfile(mp4, tmp)
        os.replace(tmp, dst)
        return dst
    cmd = ["nice", "-n", "15", "ffmpeg", "-hide_banner", "-nostdin", "-y", "-v", "error", "-i", mp4, "-map_metadata", "-1", *args, tmp]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=3600)
    if r.returncode != 0 or not os.path.exists(tmp) or os.path.getsize(tmp) < 50_000:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise RuntimeError("making the USB copy failed: " + (r.stderr or "")[-300:])
    os.replace(tmp, dst)
    return dst


def drop_usb(fname, to=None):
    n = usb_name(fname)
    p = os.path.join(USB, n) if n else None
    if p and os.path.exists(p):
        if to:
            os.replace(p, os.path.join(to, os.path.basename(p)))
        else:
            os.remove(p)


def backfill():
    """Give every song a USB copy (after first start, or after changing USB_FORMAT: delete the old files first)."""
    for d in (OUT, USB):
        os.makedirs(d, exist_ok=True)
    st = load()
    if USB_EXT:
        for s in st["songs"].values():
            mp4 = os.path.join(OUT, s["file"])
            if os.path.exists(mp4) and not os.path.exists(os.path.join(USB, usb_name(s["file"]))):
                try:
                    make_usb(mp4)
                    log("made USB copy:", usb_name(s["file"]))
                except Exception as e:
                    log("USB copy FAILED:", s["file"], e)
    write_lists(st)


def write_lists(st):
    if not USB_EXT:
        return
    rows = sorted(st["songs"].values(), key=lambda x: x["n"])
    with open(os.path.join(USB, "songlist.csv"), "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["Number", "Title", "Artist", "File"])
        for x in rows:
            w.writerow([x["n"], x["title"], x["artist"], usb_name(x["file"])])
    by_artist = sorted(rows, key=lambda x: (x["artist"].lower(), x["title"].lower()))
    with open(os.path.join(USB, "songlist.txt"), "w", encoding="utf-8") as f:
        f.write("Karaoke USB: %d songs\n\n" % len(rows))
        for x in by_artist:
            f.write("%d  %s - %s\n" % (x["n"], x["artist"], x["title"]))


def ready(path, seen):
    """Finished uploading: size unchanged since the last pass, and quiet for 30 s."""
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return False
    key = (st.st_size, int(st.st_mtime))
    stable = seen.get(path) == key and time.time() - st.st_mtime > 30
    seen[path] = key
    return stable


def one_pass(seen):
    for name in sorted(os.listdir(DROP)):
        src = os.path.join(DROP, name)
        stem, ext = os.path.splitext(name)
        if name.startswith(".") or not os.path.isfile(src) or ext.lower() not in VIDEO or ".PARTIAL" in name.upper():
            continue
        if not ready(src, seen):
            continue
        title, artist = parse(stem)
        key = (artist + "|" + title).lower()
        with STATE_LOCK:
            st = load()
            old = st["songs"].get(key)
            n = old["n"] if old else st["next"]
            if not old:
                st["next"] = n + 1          # reserve it
                save(st)
        fname = "%d-%s-%s.mp4" % (n, title, artist)
        dst = os.path.join(OUT, fname)
        logf = os.path.join(FAILED, name + ".log")
        log("converting", repr(name), "->", fname)
        CURRENT["name"] = "%s - %s" % (artist, title)
        t0 = time.time()
        try:
            convert(src, dst, logf)
        except Exception as e:
            log("  FAILED:", e)
            with open(logf, "a") as lf:
                lf.write("\n%s\n" % e)
            shutil.move(src, os.path.join(FAILED, name))
            CURRENT.pop("name", None)
            if ON_DONE:
                ON_DONE(name, None)
            continue
        try:
            make_usb(dst)
        except Exception as e:
            log("  USB copy failed:", e)
        CURRENT.pop("name", None)
        if old and old["file"] != fname and os.path.exists(os.path.join(OUT, old["file"])):
            os.remove(os.path.join(OUT, old["file"]))       # same song again: the new copy replaces our own old output
            drop_usb(old["file"])
        m = re.search(r"\[([A-Za-z0-9_-]{11})\]", name)
        with STATE_LOCK:
            st = load()
            old = st["songs"].get(key)
            song = {"n": n, "title": title, "artist": artist, "file": fname, "from": name, "from_id": m.group(1) if m else None,
                    "at": time.strftime("%Y-%m-%d %H:%M")}
            st["songs"][key] = song
            if not old:
                st["next"] = max(st["next"], n + 1)
            save(st)
            write_lists(st)
        shutil.move(src, os.path.join(DONE, name))       # before the hook: lyrics.py reads the original from .done
        if ON_DONE:
            ON_DONE(name, song)
        seen.pop(src, None)
        log("  done in %ds" % (time.time() - t0))


def main():
    for d in (DROP, OUT, USB, DONE, FAILED):
        os.makedirs(d, exist_ok=True)
    readme = os.path.join(ROOT, "README.txt")
    if not os.path.exists(readme):
        open(readme, "w").write(__doc__.strip() + "\n")
    seen = {}
    log("karaoke watcher up:", ROOT, "USB format:", USB_FORMAT)
    while True:
        try:
            one_pass(seen)
        except Exception as e:
            log("pass error:", repr(e))
        if "--once" in sys.argv:
            break
        time.sleep(20)


if __name__ == "__main__":
    main()
