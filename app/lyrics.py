#!/usr/bin/env python3
"""Lyrics maker: turns a normal song / music video into a karaoke video.

Many karaoke machines only play the video from a USB stick (no separate lyrics files), so the lyrics are burned in:
  1. Demucs (htdemucs) splits the song into the music and the singer.
  2. faster-whisper listens to the singer and writes down every word with its time.
  3. The words come from, best first: lyrics someone typed on the site, LRCLIB (free lyrics database, real songs),
     else what Whisper heard. They are lined up with Whisper's word times (difflib), gaps filled in. When LRCLIB's
     synced timing fits the recording, every LRCLIB line is placed at its own time.
  4. ffmpeg draws them karaoke style (two lines, each word fills in as it is sung) over the dimmed original video
     (or a plain background for audio-only files), with the music only (no singer).
Cached per song in <root>/.lyrics/<number>.json + <number>-music.flac, so fixing the words re-draws in about a minute.
CPU works (about 2 min per 4-min song on 6 cores); set DEVICE=cuda (or auto) with a GPU build to speed it up.
"""
import json, os, queue, re, shutil, subprocess, tempfile, threading, time, urllib.parse, urllib.request
from difflib import SequenceMatcher
import karaoke as K

LDIR = os.path.join(K.ROOT, ".lyrics")
FONTS = os.environ.get("FONTS_DIR", "/usr/share/fonts/truetype/dejavu")
Q = queue.Queue()
QUEUED = {}                  # n -> {"title", "stage"} (shown on the site)
NOT_KARAOKE = re.compile(r"karaoke|instrumental|backing track|sing ?along|minus one|no vocals?|karafun|sing king", re.I)
MAXLEN = 34                  # characters per lyric line on screen
UA = os.environ.get("LRCLIB_USER_AGENT", "karaoke-usb/1.0 (self-hosted)")   # LRCLIB asks clients to identify themselves
DEVICE = os.environ.get("DEVICE", "cpu").strip().lower()                    # cpu | cuda | auto
WHISPER_MODEL = os.environ.get("WHISPER_MODEL", "large-v3-turbo")
DEMUCS_MODEL = os.environ.get("DEMUCS_MODEL", "htdemucs")


def needs_lyrics(src_name):
    """A download that isn't already a karaoke/instrumental version gets the singer removed and lyrics added."""
    return not NOT_KARAOKE.search(src_name or "")


def cache(n):
    os.makedirs(LDIR, exist_ok=True)
    return os.path.join(LDIR, "%d.json" % n), os.path.join(LDIR, "%d-music.flac" % n)


def load_cache(n):
    try:
        return json.load(open(cache(n)[0]))
    except Exception:
        return {}


def save_cache(n, d):
    p = cache(n)[0]
    json.dump(d, open(p + ".tmp", "w"), indent=0)
    os.replace(p + ".tmp", p)


def queue_song(n, why="auto"):
    st = K.load()
    s = next((x for x in st["songs"].values() if x["n"] == n), None)
    if not s:
        raise KeyError("no such song")
    if n in QUEUED:
        return False
    QUEUED[n] = {"title": "%s - %s" % (s["artist"], s["title"]), "stage": "waiting"}
    Q.put((n, why))
    return True


# ---------- steps ----------
def device():
    """cpu, or cuda when asked for (auto = cuda if torch sees a GPU)."""
    if DEVICE == "cpu":
        return "cpu"
    try:
        import torch          # also loads the CUDA libraries faster-whisper needs
        if torch.cuda.is_available():
            return "cuda"
    except Exception:
        pass
    if DEVICE == "cuda":
        K.log("lyrics: DEVICE=cuda but no GPU is visible, using the CPU")
    return "cpu"



def run(cmd, timeout=3600):
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0:
        raise RuntimeError("%s failed: %s" % (cmd[0] if cmd[0] != "nice" else cmd[3], (r.stderr or "")[-400:]))
    return r


def separate(src, music_out, tmp):
    """-> path of the singer-only wav (music goes to music_out as flac)."""
    wav = os.path.join(tmp, "song.wav")
    run(["nice", "-n", "15", "ffmpeg", "-v", "error", "-nostdin", "-y", "-i", src, "-vn", "-ac", "2", "-ar", "44100", wav])
    run(["nice", "-n", "15", "python3", "-m", "demucs", "--two-stems=vocals", "-n", DEMUCS_MODEL, "-d", device(), "-j", "1", "-o", tmp, wav], timeout=4 * 3600)
    d = os.path.join(tmp, DEMUCS_MODEL, "song")
    run(["ffmpeg", "-v", "error", "-nostdin", "-y", "-i", os.path.join(d, "no_vocals.wav"), "-c:a", "flac", music_out])
    return os.path.join(d, "vocals.wav")


def transcribe(vocals):
    import numpy as np
    from faster_whisper import WhisperModel
    raw = subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-i", vocals, "-ac", "1", "-ar", "16000", "-f", "f32le", "-"],
                         capture_output=True, timeout=600).stdout
    audio = np.frombuffer(raw, np.float32)      # decoded by ffmpeg: faster-whisper 1.1.1's own decoder breaks with new PyAV
    dev = device()
    m = WhisperModel(WHISPER_MODEL, device=dev, compute_type="float16" if dev == "cuda" else "int8",
                     cpu_threads=int(os.environ.get("LYR_THREADS", "6")))
    segs, info = m.transcribe(audio, word_timestamps=True, vad_filter=True, condition_on_previous_text=False)
    out = []
    for s in segs:
        out.append([[round(w.start, 2), round(w.end, 2), w.word.strip()] for w in s.words if w.word.strip()])
    return {"segments": out, "lang": info.language}


def lrclib(title, artist, dur):
    """-> {"plain": [lines], "synced": [(t, line)]} or None"""
    if not artist or artist == "Unknown":
        return None
    try:
        q = urllib.parse.urlencode({"track_name": title, "artist_name": artist})
        res = json.loads(urllib.request.urlopen(urllib.request.Request("https://lrclib.net/api/search?" + q, headers={"User-Agent": UA}), timeout=20).read())
    except Exception as e:
        K.log("lrclib:", repr(e))
        return None
    best = None
    for r in res or []:
        if r.get("instrumental") or not r.get("plainLyrics"):
            continue
        dd = abs((r.get("duration") or 0) - dur)
        if dd <= 8 and (best is None or (bool(r.get("syncedLyrics")), -dd) > (bool(best.get("syncedLyrics")), -abs(best["duration"] - dur))):
            best = r
    if not best:
        return None
    synced = []
    for ln in (best.get("syncedLyrics") or "").splitlines():
        m = re.match(r"\[(\d+):(\d+(?:\.\d+)?)\](.*)", ln)
        if m:
            synced.append((int(m.group(1)) * 60 + float(m.group(2)), m.group(3).strip()))
    plain = [l.strip() for l in best["plainLyrics"].splitlines() if l.strip()]
    return {"plain": plain, "synced": synced, "id": best.get("id")}


def split_long(lines):
    out = []
    for l in lines:
        words = l.split()
        while len(" ".join(words)) > MAXLEN + 6 and len(words) > 1:
            total, cut, acc = len(" ".join(words)), 1, 0
            for i, w in enumerate(words):                 # cut nearest the middle
                acc += len(w) + 1
                if acc >= total / 2:
                    cut = max(1, i + 1)
                    break
            out.append(" ".join(words[:cut]))
            words = words[cut:]
        if words:
            out.append(" ".join(words))
    return out


def heard_lines(segments):
    """Whisper's words -> screen lines (break on pauses, punctuation, length)."""
    lines = []
    for seg in segments:
        cur = []
        for w in seg:
            text = " ".join(x[2] for x in cur)
            gap = w[0] - cur[-1][1] if cur else 0
            if cur and (gap >= 3 or (gap >= 0.6 and len(text) >= 14) or len(text) + 1 + len(w[2]) > MAXLEN
                        or (re.search(r"[.,!?;]$", cur[-1][2]) and len(text) >= 12)):
                lines.append(cur)
                cur = []
            cur.append(w)
        if cur:
            lines.append(cur)
    return [" ".join(re.sub(r"[.,;]$", "", x[2]) for x in l) for l in lines]


def norm(w):
    return re.sub(r"[^\w]", "", w.lower())


def align(lines, segments, synced=None):
    """Give every word of `lines` a (start, end) from Whisper's heard words. -> [[[s, e, word], ...], ...], matched share"""
    heard = [w for seg in segments for w in seg]
    src = [(li, tok) for li, l in enumerate(lines) for tok in l.split()]
    a, b = [norm(t) for _, t in src], [norm(w[2]) for w in heard]
    times = [None] * len(src)
    hit = [False] * len(src)
    for tag, i1, i2, j1, j2 in SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if tag == "equal":
            for k in range(i2 - i1):
                times[i1 + k] = (heard[j1 + k][0], heard[j1 + k][1])
                hit[i1 + k] = True
        elif tag == "replace":
            s, e, n = heard[j1][0], heard[j2 - 1][1], i2 - i1
            for k in range(n):
                times[i1 + k] = (s + (e - s) * k / n, s + (e - s) * (k + 1) / n)
    share = sum(hit) / max(1, len(src))
    align.line_hits = [0.0] * len(lines)
    for (li, _), h in zip(src, hit):
        align.line_hits[li] += h / max(1, len(lines[li].split()))
    # lines Whisper mostly missed: use LRCLIB's line times when we have them
    if synced:
        stimes = {}
        si = 0
        for li, l in enumerate(lines):
            while si < len(synced) and norm(synced[si][1].replace(" ", "")) != norm(l.replace(" ", "")):
                si += 1
            if si < len(synced):
                nxt = synced[si + 1][0] if si + 1 < len(synced) else synced[si][0] + 5
                stimes[li] = (synced[si][0], min(nxt - 0.2, synced[si][0] + 0.45 * len(l.split()) + 0.6))
                si += 1
        for li, (ls, le) in stimes.items():
            idx = [k for k, (x, _) in enumerate(src) if x == li]
            if idx and sum(hit[k] for k in idx) < len(idx) / 2:
                n = len(idx)
                for j, k in enumerate(idx):
                    times[k] = (ls + (le - ls) * j / n, ls + (le - ls) * (j + 1) / n)
    # fill the rest in between known neighbours
    i = 0
    while i < len(src):
        if times[i] is not None:
            i += 1
            continue
        j = i
        while j < len(src) and times[j] is None:
            j += 1
        n = j - i
        prev = times[i - 1][1] if i > 0 else None
        nxt = times[j][0] if j < len(src) else None
        if prev is None and nxt is None:
            prev, nxt = 5.0, 5.0 + 0.4 * n
        elif prev is None:
            prev = max(0, nxt - 0.4 * n)
        elif nxt is None:
            nxt = prev + 0.4 * n
        for k in range(n):
            times[i + k] = (prev + (nxt - prev) * k / n, prev + (nxt - prev) * (k + 1) / n)
        i = j
    out = [[] for _ in lines]
    last = 0
    for (li, tok), (s, e) in zip(src, times):
        s = max(s, last)
        e = max(e, s + 0.05)
        last = s
        out[li].append([round(s, 2), round(e, 2), tok])
    return [l for l in out if l], share


def best_window(lines, run):
    """Best-matching consecutive lines of the site's lyrics for one stretch of heard words -> (share, timed)."""
    n, words, best = len(run), [len(l.split()) for l in lines], (0.0, None)
    saved = list(getattr(align, "line_hits", []))
    for i in range(len(lines)):
        tot = 0
        for j in range(i, len(lines)):
            tot += words[j]
            if tot < 0.6 * n:
                continue
            if tot > 1.4 * n:
                break
            t, sh = align(lines[i:j + 1], [run])
            if sh > best[0]:
                best = (sh, t)
    align.line_hits = saved
    return best


def _sane(timed):
    """Repeated choruses can fool the matcher into stretching one line over a whole section: drop those."""
    return [l for l in timed if l and l[-1][1] - l[0][0] <= max(6.0, 0.9 * len(l) + 2.5)]


def _free_runs(segments, timed):
    spans = [(l[0][0] - 0.4, l[-1][1] + 0.4) for l in timed]
    free = [w for seg in segments for w in seg if not any(a <= w[0] <= b for a, b in spans)]
    runs, cur = [], []
    for w in free:
        if cur and w[0] - cur[-1][1] > 2.5:
            runs.append(cur)
            cur = []
        cur.append(w)
    if cur:
        runs.append(cur)
    return [r for r in runs if len(r) >= 4]


def _heard_fixed(lines, run):
    """What was heard in this stretch, with the site's spelling for any line that's close enough."""
    texts = []
    for h in heard_lines([run]):
        best = max(lines, key=lambda l: SequenceMatcher(None, norm(l.replace(" ", "")), norm(h.replace(" ", ""))).ratio())
        ok = SequenceMatcher(None, norm(best.replace(" ", "")), norm(h.replace(" ", ""))).ratio() >= 0.6
        texts.append(re.sub(r"^\([^)]*\)\s*", "", best) if ok else h)
    return align(texts, [run])[0]


def align_mixed(lines, segments):
    """The lyrics site often has a different cut (album vs music video: extra chorus repeats, a
    missing bridge). Keep only the lines this recording really has, then fill every stretch of heard singing that is
    still uncovered: first with the best-fitting run of the site's lines, else with what was heard (site spelling)."""
    hits = list(align.line_hits)
    keep = [l for l, h in zip(lines, hits) if h >= 0.34]
    if len(keep) < 4:
        return None
    out = _sane(align(keep, segments)[0])
    for rnd in range(4):
        runs = _free_runs(segments, out)
        if not runs:
            break
        for r in runs:
            sh, win = best_window(lines, r) if rnd < 3 else (0, None)
            win = _sane(win or [])
            if sh >= 0.4 and win:
                out += win
            else:
                out += _heard_fixed(lines, r)
    out = sorted(out, key=lambda l: l[0][0])
    for i in range(1, len(out)):                    # no line may start before the previous one ends
        if out[i][0][0] < out[i - 1][-1][1]:
            cut = out[i][0][0]
            out[i - 1] = [[s, min(e, cut), w] for s, e, w in out[i - 1] if s < cut] or out[i - 1]
    return out



def synced_offset(synced, segments):
    """Does LRCLIB's line timing fit THIS recording? -> seconds to add to it, or None.
    Lines with 2+ words whose words were heard near their time vote; most votes must agree within 1.5 s."""
    heard = [w for seg in segments for w in seg]
    rows = [(t, [norm(x) for x in txt.split() if norm(x)]) for t, txt in synced]
    rows = [(t, toks) for t, toks in rows if len(toks) >= 2]
    if len(rows) < 4:
        return None

    def votes(center, span):
        offs = []
        for t, toks in rows:
            win = [w for w in heard if t + center - span <= w[0] <= t + center + span + 0.5 * len(toks)]
            blocks = [bl for bl in SequenceMatcher(None, toks, [norm(w[2]) for w in win], autojunk=False).get_matching_blocks() if bl.size]
            if sum(bl.size for bl in blocks) >= max(2, 0.5 * len(toks)):
                offs.append(win[blocks[0].b][0] - 0.35 * blocks[0].a - t)
        return sorted(offs)

    offs = votes(0, 15)
    if len(offs) < max(4, 0.3 * len(rows)):
        return None
    med = offs[len(offs) // 2]
    offs = votes(med, 3)
    if len(offs) < max(4, 0.3 * len(rows)):
        return None
    med = offs[len(offs) // 2]
    if sum(abs(o - med) <= 1.5 for o in offs) < 0.7 * len(offs) or abs(med) > 12:
        return None
    return med


def align_synced(synced, segments, off=0.0):
    """Every LRCLIB line at its own (shifted) time; words inside a line take Whisper's times where they were heard."""
    heard = [w for seg in segments for w in seg]
    rows = [(t + off, txt.strip()) for t, txt in synced]
    out = []
    for i, (t, txt) in enumerate(rows):
        if not txt:
            continue
        nxt = rows[i + 1][0] if i + 1 < len(rows) else t + 6
        toks = txt.split()
        end = max(t + 0.4, min(nxt - 0.15, t + max(1.5, 0.55 * len(toks) + 1.5)))
        win = [w for w in heard if t - 0.6 <= w[0] < nxt - 0.1]
        times = [None] * len(toks)
        for bl in SequenceMatcher(None, [norm(x) for x in toks], [norm(w[2]) for w in win], autojunk=False).get_matching_blocks():
            for k in range(bl.size):
                times[bl.a + k] = (win[bl.b + k][0], min(win[bl.b + k][1], nxt - 0.1))
        lo = min([t] + [x[0] for x in times if x])
        hi = max([end] + [x[1] for x in times if x])
        k = 0
        while k < len(toks):
            if times[k]:
                k += 1
                continue
            j = k
            while j < len(toks) and not times[j]:
                j += 1
            a = times[k - 1][1] if k else lo
            b = times[j][0] if j < len(toks) else hi
            if b - a < 0.05 * (j - k):
                b = a + 0.25 * (j - k)
            for m in range(k, j):
                times[m] = (a + (b - a) * (m - k) / (j - k), a + (b - a) * (m - k + 1) / (j - k))
            k = j
        words, last = [], 0
        for (s0, e0), w in zip(times, toks):
            s0 = max(s0, last)
            words.append([round(s0, 2), round(max(e0, s0 + 0.05), 2), w])
            last = s0
        parts = split_long([txt])                    # long lines: cut like the plain lyrics
        for pt in parts:
            n = len(pt.split())
            out.append(words[:n])
            words = words[n:]
    return [l for l in out if l]


def close_gaps(timed, gap=3.0):
    """Whisper sometimes hears a line's first word before an instrumental break, so that word
    stayed lit through the whole break. A word more than `gap` s before the next word of its line moves up to it."""
    out = []
    for l in timed:
        l = [list(w) for w in l]
        for j in range(len(l) - 2, -1, -1):
            if l[j + 1][0] - l[j][1] > gap:
                d = min(l[j][1] - l[j][0], 0.6)
                l[j][1] = round(l[j + 1][0] - 0.05, 2)
                l[j][0] = round(l[j][1] - d, 2)
        out.append(l)
    return out


# ---------- drawing ----------
def ts(t):
    t = max(0, t)
    cs = int(round(t * 100))
    return "%d:%02d:%02d.%02d" % (cs // 360000, cs // 6000 % 60, cs // 100 % 60, cs % 100)


def esc(s):
    return s.replace("\\", "/").replace("{", "(").replace("}", ")")


def make_ass(timed, title, artist, path):
    head = """[Script Info]
ScriptType: v4.00+
PlayResX: 1280
PlayResY: 720
WrapStyle: 0
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Kar,DejaVu Sans,54,&H00A34FFF,&H00FFFFFF,&H00000000,&H99000000,-1,0,0,0,100,100,0,0,1,4,2,2,40,40,0,1
Style: Title,DejaVu Sans,66,&H00FFFFFF,&H00FFFFFF,&H00000000,&H99000000,-1,0,0,0,100,100,0,0,1,4,2,5,40,40,0,1
Style: Artist,DejaVu Sans,42,&H00A34FFF,&H00A34FFF,&H00000000,&H99000000,0,0,0,0,100,100,0,0,1,3,2,5,40,40,0,1
Style: Wait,DejaVu Sans,46,&H00A34FFF,&H00FFFFFF,&H00000000,&H99000000,-1,0,0,0,100,100,0,0,1,3,2,2,40,40,0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    ev = []
    first = timed[0][0][0] if timed else 5
    if first >= 5.5:
        end = min(first - 3.4, 8)
        ev.append("Dialogue: 0,%s,%s,Title,,0,0,0,,{\\fad(300,300)\\pos(640,320)}%s" % (ts(0.3), ts(end), esc(title)))
        ev.append("Dialogue: 0,%s,%s,Artist,,0,0,0,,{\\fad(300,300)\\pos(640,400)}%s" % (ts(0.3), ts(end), esc(artist if artist != "Unknown" else "")))
    slot_end = [0.0, 0.0]          # two lines on screen: upper (even) and lower (odd), like a real karaoke box
    for i, words in enumerate(timed):
        slot = i % 2
        s0 = words[0][0]
        prev_end = timed[i - 1][-1][1] if i else 0
        if s0 - prev_end >= 6:     # long music break: a countdown bar before the singing starts again
            ev.append("Dialogue: 0,%s,%s,Wait,,0,0,330,,{\\kf%d}● ● ● ● ●" % (ts(s0 - 3.2), ts(s0 - 0.1), 300))
        start = max(s0 - (3 if s0 - prev_end >= 3 else 1.6), slot_end[slot], 0)
        end = words[-1][1] + 0.5
        if i + 1 < len(timed):
            end = min(end + 1.0, max(timed[i + 1][-1][1], end))   # stay a little while the next line is sung
        if i + 2 < len(timed):
            end = min(end, max(timed[i + 2][0][0] - 1.6, words[-1][1] + 0.3))
        slot_end[slot] = end
        k = ["{\\k%d}" % int(round((s0 - start) * 100))]
        for j, (s, e, w) in enumerate(words):
            nxt = words[j + 1][0] if j + 1 < len(words) else e
            k.append("{\\kf%d}%s " % (max(1, int(round((nxt - s) * 100))), esc(w)))
        ev.append("Dialogue: 0,%s,%s,Kar,,0,0,%d,,%s" % (ts(start), ts(end), 215 if slot == 0 else 115, "".join(k).rstrip()))
    open(path, "w", encoding="utf-8").write(head + "\n".join(ev) + "\n")


def render(src, music, ass, dst, has_video, dur, h=720):
    tmp = dst + ".part.mp4"
    w, band = h * 16 // 9, h * 425 // 720          # the ASS is laid out at 1280x720; libass scales it to the frame
    if has_video:
        vin = ["-i", src]
        vf = "[0:v]scale=%d:%d:force_original_aspect_ratio=decrease,pad=%d:%d:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=30,eq=brightness=-0.06:saturation=0.92,drawbox=x=0:y=%d:w=iw:h=ih-%d:color=black@0.35:t=fill," % (w, h, w, h, band, band)
    else:
        vin = ["-f", "lavfi", "-i", "color=c=0x15121f:s=%dx%d:r=30" % (w, h)]
        vf = "[0:v]"
    vf += "ass=%s:fontsdir=%s,format=yuv420p[v];[1:a]loudnorm=I=-14:TP=-1.5:LRA=11,aresample=48000[a]" % (ass, FONTS)
    cmd = ["nice", "-n", "15", "ffmpeg", "-hide_banner", "-nostdin", "-y", *vin, "-i", music, "-filter_complex", vf,
           "-map", "[v]", "-map", "[a]", "-map_metadata", "-1", "-t", "%.2f" % dur,
           "-c:v", "libx264", "-preset", "medium", "-crf", "21", "-profile:v", "high", "-level", "4.1", "-maxrate", "10M" if h > 720 else "6M", "-bufsize", "20M" if h > 720 else "12M", "-g", "60",
           "-c:a", "aac", "-b:a", "192k", "-ac", "2", "-movflags", "+faststart", "-threads", "4", tmp]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=4 * 3600)
    if r.returncode != 0 or not os.path.exists(tmp) or os.path.getsize(tmp) < 100_000:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise RuntimeError("drawing the lyrics failed: " + (r.stderr or "")[-400:])
    os.replace(tmp, dst)


# ---------- one song ----------
def make(n):
    st = K.load()
    key, s = next(((k, x) for k, x in st["songs"].items() if x["n"] == n), (None, None))
    if not s:
        raise KeyError("song %d is gone" % n)
    src = os.path.join(K.DONE, s.get("from") or "")
    if not s.get("from") or not os.path.isfile(src):
        raise RuntimeError("the original download isn't in Drop/.done any more")
    jp, music = cache(n)
    c = load_cache(n)
    if c.get("from") != s["from"]:
        c = {"from": s["from"], "user_text": c.get("user_text") if c.get("from") is None else None}
    info = K.probe(src)
    dur = float((info.get("format") or {}).get("duration") or 0)
    has_video = any(x.get("codec_type") == "video" and not (x.get("disposition") or {}).get("attached_pic") for x in info.get("streams", []))
    with tempfile.TemporaryDirectory(dir=LDIR) as tmp:
        if not os.path.exists(music) or "segments" not in c:
            QUEUED[n]["stage"] = "removing the singer"
            vocals = separate(src, music + ".part.flac", tmp)
            os.replace(music + ".part.flac", music)
            QUEUED[n]["stage"] = "listening for the words"
            c.update(transcribe(vocals))
            save_cache(n, c)
        QUEUED[n]["stage"] = "finding the lyrics"
        lines, source, synced = None, "heard", None
        if c.get("user_text"):
            lines, source = split_long(c["user_text"]), "edited"
        else:
            lr = lrclib(s["title"], s["artist"], dur)
            if lr:
                lines, source, synced = split_long(lr["plain"]), "lrclib", lr["synced"]
        if not lines:
            lines = heard_lines(c["segments"])
        if not lines:
            raise RuntimeError("couldn't hear any words in this song; type them in with ✏️")
        timed, share = align(lines, c["segments"], synced)
        off = synced_offset(synced, c["segments"]) if source == "lrclib" and synced and share < 0.8 else None
        if off is not None:                       # the lyrics site's timing fits this recording: every line, in place
            timed, source = align_synced(synced, c["segments"], off), "lrclib-synced"
        elif source == "lrclib" and 0.25 <= share < 0.8:
            mixed = align_mixed(lines, c["segments"])
            if mixed:
                timed, source = mixed, "lrclib+heard"
        if source == "lrclib" and share < 0.25 and not synced:
            timed, source = align(heard_lines(c["segments"]), c["segments"])[0], "heard"    # wrong lyrics, most likely
        timed = close_gaps(timed)
        c.update({"source": source, "text": [" ".join(w[2] for w in l) for l in timed], "share": round(share, 2), "at": time.strftime("%Y-%m-%d %H:%M")})
        save_cache(n, c)
        QUEUED[n]["stage"] = "drawing the lyrics"
        ass = os.path.join(tmp, "lyrics.ass")
        make_ass(timed, s["title"], s["artist"], ass)
        vh = max([int(x.get("height") or 0) for x in info.get("streams", []) if x.get("codec_type") == "video"] or [0])
        render(src if has_video else None, music, ass, os.path.join(K.OUT, s["file"]), has_video, dur, 1080 if (vh >= 900 or not has_video) else 720)
        QUEUED[n]["stage"] = "making the USB copy"
        K.make_usb(os.path.join(K.OUT, s["file"]))
    with K.STATE_LOCK:
        st = K.load()
        for x in st["songs"].values():
            if x["n"] == n:
                x["lyrics"] = source
        K.save(st)
    K.log("lyrics: %d %s done (%s, %d%% of words heard)" % (n, s["file"], source, share * 100))
    return source


def loop():
    while True:
        n, why = Q.get()
        t0 = time.time()
        try:
            make(n)
            K.log("lyrics: %d took %ds" % (n, time.time() - t0))
        except Exception as e:
            K.log("lyrics: %d FAILED: %s" % (n, e))
            c = load_cache(n)
            c["error"] = str(e)[:300]
            try:
                save_cache(n, c)
            except Exception:
                pass
        finally:
            QUEUED.pop(n, None)


def start():
    os.makedirs(LDIR, exist_ok=True)
    threading.Thread(target=loop, daemon=True).start()
