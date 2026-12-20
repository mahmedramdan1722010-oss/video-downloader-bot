#!/usr/bin/env python3
"""Telegram video downloader bot: yt-dlp + ffmpeg, webhook mode."""
import json
import math
import os
import re
import shutil
import subprocess
import threading
import time
import traceback
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import requests
import yt_dlp

BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
SECRET = os.environ.get("WEBHOOK_SECRET", "").strip() or uuid.uuid4().hex
BASE_URL = (os.environ.get("WEBHOOK_URL") or os.environ.get("RENDER_EXTERNAL_URL") or "").rstrip("/")
PORT = int(os.environ.get("PORT", "10000"))
LIMIT = 45 * 1024 * 1024  # Telegram bot upload ceiling is 50 MB; keep a margin
WORK = "/tmp/vdl"
API = f"https://api.telegram.org/bot{BOT_TOKEN}"
START = time.time()

STATS = {"updates": 0, "probes": 0, "downloads": 0, "sent": 0, "errors": 0,
         "last_error": None, "last_update_at": None, "webhook": None}
RECENT = []


def note(chat, kind, detail, result=""):
    with LOCK:
        RECENT.append({"ts": time.strftime("%H:%M:%S", time.gmtime()), "chat": str(chat),
                       "kind": kind, "detail": (detail or "")[:120], "result": (result or "")[:160]})
        del RECENT[:-15]
JOBS = {}
LOCK = threading.Lock()
SEM = threading.Semaphore(2)

URL_RE = re.compile(r"https?://[^\s<>\"']+")

HELP_TEXT = (
    "ابعتلي لينك فيديو وأنا أنزّله لك.\n\n"
    "بشتغل مع: تيك توك · فيسبوك · يوتيوب · انستجرام · تويتر/X · تليجرام · سناب شات · وأكتر من ١٠٠٠ موقع تاني.\n\n"
    "طريقة الاستخدام:\n"
    "١. من التطبيق: Share ← Copy link\n"
    "٢. الصق اللينك هنا وابعته\n"
    "٣. اختار الجودة (٣٦٠ / ٧٢٠ / ١٠٨٠ / صوت فقط)\n\n"
    "حد تليجرام للبوتات ٥٠ ميجا، فلو الفيديو أكبر هنزّله بأقل جودة أو هقسّمه وأبعتلك الأجزاء."
)

SITE_NAMES = {
    "youtube": "يوتيوب", "youtu": "يوتيوب", "tiktok": "تيك توك", "facebook": "فيسبوك",
    "fb": "فيسبوك", "instagram": "انستجرام", "twitter": "تويتر/X", "x.com": "تويتر/X",
    "t.me": "تليجرام", "telegram": "تليجرام", "snapchat": "سناب شات", "snap": "سناب شات",
}


MENU_TEXT = ("اختار المنصة اللي عايز تنزّل منها 👇\n"
             "أو ابعت اللينك على طول وأنا أعرف المنصة لوحدي.")

# key, button label, arabic name, hosts, honest note when the server is refused
PLATFORMS = [
    ("tiktok", "🎵 تيك توك", "تيك توك", ("tiktok.com",), ""),
    ("facebook", "📘 فيسبوك", "فيسبوك", ("facebook.com", "fb.watch", "fb.com"), ""),
    ("instagram", "📸 انستجرام", "انستجرام", ("instagram.com", "instagr.am"), ""),
    ("youtube", "▶️ يوتيوب", "يوتيوب", ("youtube.com", "youtu.be"),
     "يوتيوب بيطلب تأكيد إننا مش روبوت من سيرفر الاستضافة (حجب IP)، فمش شغال دلوقتي. هجرب وأقولك لو نجح."),
    ("twitter", "🐦 تويتر/X", "تويتر/X", ("x.com", "twitter.com"), ""),
    ("telegram", "✈️ تليجرام", "تليجرام", ("t.me", "telegram.me"), ""),
    ("snapchat", "👻 سناب شات", "سناب شات", ("snapchat.com",),
     "سناب بيرفض الطلب من السيرفر (403)، وكمان بيدعم لينك Spotlight بس. مش شغال دلوقتي."),
    ("twitch", "🎮 تويتش", "تويتش", ("twitch.tv",), ""),
    ("rumble", "🎬 رامبل", "رامبل", ("rumble.com",), ""),
    ("other", "🌐 موقع تاني", "أي موقع", (), ""),
]
PLATFORM_BY_KEY = {p[0]: p for p in PLATFORMS}
PENDING = {}


STYLES = ["success", "danger", "primary"]


def menu_kb():
    rows, row, ri = [], [], 0
    for key, label, name, hosts, note in PLATFORMS:
        style = "danger" if note else ("success" if ri % 2 == 0 else "primary")
        row.append({"text": label, "callback_data": f"p|{key}", "style": style})
        if len(row) == 2:
            rows.append(row)
            row, ri = [], ri + 1
    if row:
        rows.append(row)
    rows.append([{"text": "ℹ️ مساعدة", "callback_data": "help", "style": "primary"}])
    return {"inline_keyboard": rows}


def back_kb():
    return {"inline_keyboard": [[{"text": "🔙 رجوع للقائمة", "callback_data": "menu", "style": "primary"}]]}


def platform_for(url):
    host = urlparse(url).netloc.lower().split(":")[0]
    for key, label, name, hosts, note in PLATFORMS:
        for h in hosts:
            if host == h or host.endswith("." + h):
                return key
    return None


def platform_name(key):
    return PLATFORM_BY_KEY.get(key, ("", "", "موقع تاني"))[2]


# ---------------------------------------------------------------- telegram api
def tg(method, files=None, timeout=120, **params):
    try:
        r = requests.post(f"{API}/{method}", data=params, files=files, timeout=timeout)
        data = r.json()
        if not data.get("ok"):
            STATS["last_error"] = f"{method}: {data.get('description')}"
            return None
        return data.get("result")
    except Exception as e:  # network hiccup, never crash the worker
        STATS["last_error"] = f"{method}: {e}"
        return None


def send(chat_id, text, kb=None):
    p = {"chat_id": chat_id, "text": text, "disable_web_page_preview": "true"}
    if kb:
        p["reply_markup"] = json.dumps(kb, ensure_ascii=False)
    res = tg("sendMessage", **p)
    return (res or {}).get("message_id")


def edit(chat_id, message_id, text):
    tg("editMessageText", chat_id=chat_id, message_id=message_id, text=text,
       disable_web_page_preview="true")


def answer_cb(cb_id, text=""):
    tg("answerCallbackQuery", callback_query_id=cb_id, text=text, timeout=10)


# ---------------------------------------------------------------- yt-dlp work
COMMON = {
    "quiet": True, "no_warnings": True, "noplaylist": True, "nocheckcertificate": True,
    "socket_timeout": 30, "retries": 3, "fragment_retries": 3, "cachedir": False,
    "restrictfilenames": True, "consoletitle": False, "no_color": True,
}


def variants(url):
    host = urlparse(url).netloc.lower()
    if "youtube.com" in host or "youtu.be" in host:
        return [
            {"extractor_args": {"youtube": {"player_client": ["tv", "web_safari", "mweb"]}}},
            {"extractor_args": {"youtube": {"player_client": ["android_vr"]}}},
            {},
        ]
    if "tiktok" in host:
        return [
            {"extractor_args": {"tiktok": {"api_hostname": ["api22-normal-c-useast2a.tiktokv.com"]}}},
            {},
        ]
    return [{}]


def clean_err(msg):
    msg = (msg or "").replace("ERROR: ", "").strip()
    msg = re.sub(r"\s+", " ", msg)
    return msg[:400]


SHORT_HOSTS = ("vt.tiktok.com", "vm.tiktok.com", "t.co", "fb.watch", "instagr.am", "tiktok.com/t/")


def expand_url(url):
    host = urlparse(url).netloc.lower()
    if not (host in SHORT_HOSTS or any(h in url for h in SHORT_HOSTS)):
        return url
    try:
        r = requests.get(url, allow_redirects=True, stream=True, timeout=20,
                         headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                                                "AppleWebKit/537.36 (KHTML, like Gecko) "
                                                "Chrome/131.0 Safari/537.36"})
        final = r.url or url
        r.close()
        return final
    except Exception:
        return url


def probe(url):
    last = None
    for extra in variants(url):
        opts = dict(COMMON)
        opts.update(extra)
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False)
            if info and info.get("entries"):
                info = info["entries"][0]
            if info and (info.get("formats") or info.get("url")):
                return info
            if info:
                raise RuntimeError("اللينك ده مفيهوش فيديو")
        except Exception as e:
            last = e
    raise last or RuntimeError("تعذر قراءة اللينك")


def approx_size(info):
    dur = info.get("duration") or 0
    out = {}
    for f in info.get("formats") or []:
        if not f:
            continue
        h = f.get("height")
        if not h:
            continue
        size = f.get("filesize") or f.get("filesize_approx")
        if not size and f.get("tbr") and dur:
            size = f["tbr"] * 1000 / 8 * dur
        if size and (h not in out or size < out[h]):
            out[h] = int(size)
    return out


def audio_size(info):
    dur = info.get("duration") or 0
    best = 0
    for f in info.get("formats") or []:
        if not f or f.get("vcodec") not in (None, "none"):
            continue
        size = f.get("filesize") or f.get("filesize_approx")
        if not size and f.get("abr") and dur:
            size = f["abr"] * 1000 / 8 * dur
        best = max(best, int(size or 0))
    return best or int(128000 / 8 * dur)


def fmt_bytes(n):
    if not n:
        return "?"
    if n < 1024 * 1024:
        return f"{n / 1024:.0f} كيلو"
    return f"{n / (1024 * 1024):.1f} ميجا"


def human_dur(sec):
    sec = int(sec or 0)
    if not sec:
        return ""
    m, s = divmod(sec, 60)
    h, m = divmod(m, 60)
    if h:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


def run_download(url, height, outdir, on_progress):
    """Download at (at most) `height`; returns (filepath, info)."""
    if height == "audio":
        fmt = "ba/b"
    elif height == "best":
        fmt = "bv*+ba/b"
    else:
        fmt = (f"bv*[height<={height}][ext=mp4]+ba[ext=m4a]/bv*[height<={height}]+ba/"
               f"b[height<={height}]/bv*+ba/b")
    last = None
    for extra in variants(url):
        opts = dict(COMMON)
        opts.update(extra)
        opts.update({
            "format": fmt,
            "outtmpl": os.path.join(outdir, "%(id).40s.%(ext)s"),
            "merge_output_format": "mp4",
            "progress_hooks": [on_progress],
        })
        if height == "audio":
            opts["postprocessors"] = [{"key": "FFmpegExtractAudio", "preferredcodec": "m4a"}]
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=True)
            if info.get("entries"):
                info = info["entries"][0]
            path = None
            for rd in info.get("requested_downloads") or []:
                path = rd.get("filepath") or rd.get("_filename")
                if path and os.path.exists(path):
                    break
            if not path or not os.path.exists(path):
                for f in sorted(os.listdir(outdir)):
                    if f.endswith((".mp4", ".mkv", ".webm", ".m4a", ".mp3")):
                        path = os.path.join(outdir, f)
            if path and os.path.exists(path):
                return path, info
            raise RuntimeError("الملف نزل بس مش لاقيه")
        except Exception as e:
            last = e
            for f in os.listdir(outdir):
                try:
                    os.remove(os.path.join(outdir, f))
                except OSError:
                    pass
    raise last or RuntimeError("التحميل فشل")


def duration_of(path):
    try:
        out = subprocess.run(["ffprobe", "-v", "quiet", "-print_format", "json",
                              "-show_format", path], capture_output=True, text=True, timeout=60)
        return float(json.loads(out.stdout)["format"]["duration"])
    except Exception:
        return 0.0


def transcode(path, dur, limit=LIMIT):
    audio_br = 96000
    total = int(limit * 8 * 0.90 / max(dur, 1))
    vbr = max(total - audio_br, 120000)
    out = os.path.splitext(path)[0] + ".fit.mp4"
    cmd = ["ffmpeg", "-y", "-i", path, "-c:v", "libx264", "-preset", "veryfast",
           "-b:v", str(vbr), "-maxrate", str(int(vbr * 1.2)), "-bufsize", str(int(vbr * 2)),
           "-c:a", "aac", "-b:a", str(audio_br), "-movflags", "+faststart", out]
    if vbr < 400000:
        cmd[cmd.index("-c:v"):cmd.index("-c:v")] = ["-vf", "scale=-2:480"]
    subprocess.run(cmd, capture_output=True, timeout=1800)
    return out if os.path.exists(out) else path


def transcode_audio(path, dur, limit=LIMIT):
    br = max(int(limit * 8 * 0.9 / max(dur, 1)), 32000)
    out = os.path.splitext(path)[0] + ".fit.m4a"
    subprocess.run(["ffmpeg", "-y", "-i", path, "-vn", "-c:a", "aac", "-b:a", str(br), out],
                   capture_output=True, timeout=900)
    return out if os.path.exists(out) else path


def split_file(path, dur):
    size = os.path.getsize(path)
    parts = max(2, math.ceil(size / (LIMIT * 0.8)))
    seg = max(1, math.ceil((dur or 60) / parts))
    base = os.path.join(os.path.dirname(path), "part_%03d" + os.path.splitext(path)[1])
    subprocess.run(["ffmpeg", "-y", "-i", path, "-c", "copy", "-f", "segment",
                    "-segment_time", str(seg), "-reset_timestamps", "1", base],
                   capture_output=True, timeout=1800)
    files = sorted(os.path.join(os.path.dirname(path), f)
                   for f in os.listdir(os.path.dirname(path)) if f.startswith("part_"))
    # a keyframe-aligned copy split can still overshoot: re-split any part Telegram would reject
    out = []
    for f in files:
        if os.path.getsize(f) <= 50 * 1024 * 1024:
            out.append(f)
            continue
        sub = os.path.splitext(f)[0] + "_s"
        fd = duration_of(f)
        n = max(2, math.ceil(os.path.getsize(f) / (LIMIT * 0.8)))
        subprocess.run(["ffmpeg", "-y", "-i", f, "-c", "copy", "-f", "segment",
                        "-segment_time", str(max(1, math.ceil(fd / n))),
                        "-reset_timestamps", "1", sub + "_%03d.mp4"],
                       capture_output=True, timeout=1800)
        for g in sorted(x for x in os.listdir(os.path.dirname(f)) if x.startswith(os.path.basename(sub))):
            gp = os.path.join(os.path.dirname(f), g)
            if os.path.getsize(gp) <= 50 * 1024 * 1024:
                out.append(gp)
    return out or files


def fit_files(path, dur, is_audio):
    size = os.path.getsize(path)
    if size <= LIMIT:
        return [path], ""
    note = f"الملف الأصلي {fmt_bytes(size)} — أكبر من حد تليجرام (٥٠ ميجا)، "
    if is_audio:
        out = transcode_audio(path, dur)
        if os.path.getsize(out) <= LIMIT:
            return [out], note + "ضغطته ليناسب الحجم."
        return [out], note + "ضغطته لأقل جودة ممكنة."
    total = int(LIMIT * 8 * 0.90 / max(dur, 1))
    if total >= 600000:
        out = transcode(path, dur)
        if os.path.getsize(out) <= LIMIT:
            return [out], note + "ضغطته ليناسب الحجم (الجودة أقل شوية)."
    parts = split_file(path, dur)
    return parts, note + f"قسّمته {len(parts)} أجزاء."


# ---------------------------------------------------------------- bot logic
def quality_menu(token, info):
    sizes = approx_size(info)
    heights = sorted({h for h in sizes if h and h <= 2160}, reverse=True)
    a = audio_size(info)
    rows = []
    if heights:
        pick = heights[:4]
        row = []
        for h in pick:
            label = f"{h}p · {fmt_bytes(sizes[h] + a)}" if sizes.get(h) else f"{h}p"
            row.append({"text": label, "callback_data": f"d|{token}|{h}", "style": "primary"})
            if len(row) == 2:
                rows.append(row)
                row = []
        if row:
            rows.append(row)
    else:
        rows.append([{"text": "⬇️ أفضل جودة متاحة", "callback_data": f"d|{token}|best",
                      "style": "primary"}])
    rows.append([{"text": f"🎧 صوت فقط{' · ' + fmt_bytes(a) if a else ''}",
                  "callback_data": f"d|{token}|audio", "style": "success"}])
    return {"inline_keyboard": rows}, heights


UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/131.0 Safari/537.36")


def tiktok_images(url):
    try:
        r = requests.get(url, headers={"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"},
                         timeout=30)
        m = re.search(r'id="__UNIVERSAL_DATA_FOR_REHYDRATION__"[^>]*>(.*?)</script>', r.text, re.S)
        if not m:
            return []
        data = json.loads(m.group(1))
        item = None
        for v in (data.get("__DEFAULT_SCOPE__") or {}).values():
            if isinstance(v, dict) and isinstance(v.get("itemInfo"), dict):
                item = v["itemInfo"].get("itemStruct")
                if item:
                    break
        if not item:
            return []
        out = []
        for img in ((item.get("imagePost") or {}).get("images") or []):
            di = img.get("imageURL") or img.get("displayImage") or {}
            lst = di.get("urlList") or []
            if lst:
                out.append(lst[0])
        return out
    except Exception:
        return []


def send_photos(chat_id, urls, caption):
    ok = 0
    for i in range(0, len(urls), 10):
        batch = urls[i:i + 10]
        files, media = {}, []
        for j, u in enumerate(batch):
            try:
                c = requests.get(u, headers={"User-Agent": UA}, timeout=90).content
            except Exception:
                continue
            if not c or len(c) > 9 * 1024 * 1024:
                continue
            name = f"p{j}.jpg"
            files[name] = c
            media.append({"type": "photo", "media": f"attach://{name}"})
        if not media:
            continue
        params = {"chat_id": chat_id, "media": json.dumps(media)}
        if i == 0:
            params["caption"] = caption[:1000]
        if tg("sendMediaGroup", files=files, timeout=300, **params):
            ok += len(media)
    return ok


def handle_link(chat_id, url):
    STATS["probes"] += 1
    note(chat_id, "link", url)
    expanded = expand_url(url)
    if expanded != url:
        note(chat_id, "expanded", expanded)
        url = expanded
    mid = send(chat_id, "بقرأ اللينك...")
    if re.search(r"tiktok\.com/@[^/]+/photo/", url):
        note(chat_id, "photo_post", url)
        mid = send(chat_id, "📷 بوست صور — بنزّل الصور...")
        imgs = tiktok_images(url)
        if imgs:
            n = send_photos(chat_id, imgs, "📷 " + str(len(imgs)) + " صورة")
            if mid:
                edit(chat_id, mid, ("✅ " + str(n) + " صورة") if n else "⚠️ تليجرام رفض الصور")
            STATS["sent"] += 1 if n else 0
        else:
            if mid:
                edit(chat_id, mid, "⚠️ ده بوست صور في تيك توك ومقدرتش أوصل للصور.\n"
                                   "جرّب تبعت لينك فيديو تيك توك نفسه.")
        return
    try:
        info = probe(url)
    except Exception as e:
        msg = explain_error(clean_err(str(e)))
        note(chat_id, "probe_fail", url, clean_err(str(e))[:120])
        if mid:
            edit(chat_id, mid, msg)
        else:
            send(chat_id, msg)
        STATS["errors"] += 1
        return
    token = uuid.uuid4().hex[:10]
    title = (info.get("title") or info.get("description") or "فيديو").strip()
    dur = info.get("duration") or 0
    with LOCK:
        JOBS[token] = {"url": url, "title": title, "duration": dur,
                       "chat_id": chat_id, "ts": time.time(), "extractor": info.get("extractor_key", "")}
        for k in [k for k, v in JOBS.items() if time.time() - v["ts"] > 3600]:
            JOBS.pop(k, None)
    kb, heights = quality_menu(token, info)
    cap = f"🎬 {title[:120]}\n"
    if dur:
        cap += f"⏱ {human_dur(dur)}\n"
    cap += "\nاختار الجودة:"
    if mid:
        tg("editMessageText", chat_id=chat_id, message_id=mid, text=cap,
           reply_markup=json.dumps(kb, ensure_ascii=False), disable_web_page_preview="true")
    else:
        send(chat_id, cap, kb)


def handle_choice(cb_id, chat_id, data):
    parts = data.split("|")
    if len(parts) != 3:
        answer_cb(cb_id, "حاجة غلط")
        return
    token, height = parts[1], parts[2]
    with LOCK:
        job = JOBS.get(token)
    if not job:
        answer_cb(cb_id, "الطلب ده انتهت صلاحيته، ابعت اللينك تاني")
        return
    answer_cb(cb_id, "بدأت")
    threading.Thread(target=run_job, args=(chat_id, job, height), daemon=True).start()


def run_job(chat_id, job, height):
    label = {"audio": "صوت فقط"}.get(height, f"{height}p")
    mid = send(chat_id, f"⏳ بنزّل ({label})...")
    outdir = os.path.join(WORK, uuid.uuid4().hex)
    os.makedirs(outdir, exist_ok=True)
    last_edit = [0.0]

    def on_progress(d):
        if d.get("status") != "downloading" or not mid:
            return
        now = time.time()
        if now - last_edit[0] < 8:
            return
        last_edit[0] = now
        pct = (d.get("_percent_str") or "").strip()
        spd = (d.get("_speed_str") or "").strip()
        eta = (d.get("_eta_str") or "").strip()
        txt = f"⏳ بنزّل ({label}) {pct}"
        if spd:
            txt += f" · {spd}"
        if eta and eta != "Unknown":
            txt += f" · باقي {eta}"
        edit(chat_id, mid, txt)

    if not SEM.acquire(timeout=1):
        edit(chat_id, mid, "⏳ في طابور، هستنى دوري...")
        SEM.acquire()
    try:
        path, info = run_download(job["url"], height, outdir, on_progress)
        STATS["downloads"] += 1
        dur = info.get("duration") or duration_of(path)
        is_audio = height == "audio"
        if mid:
            edit(chat_id, mid, "📤 بجهّز الملف للإرسال...")
        files, note = fit_files(path, dur, is_audio)
        ok = 0
        for i, f in enumerate(files):
            cap = job["title"][:200]
            if len(files) > 1:
                cap += f"\nجزء {i + 1} من {len(files)}"
            sent = send_file(chat_id, f, cap, is_audio, info, dur)
            if sent:
                ok += 1
                STATS["sent"] += 1
        if mid:
            if note:
                edit(chat_id, mid, ("✅ تم" if ok else "⚠️ حصلت مشكلة") + "\n" + note)
            else:
                tg("deleteMessage", chat_id=chat_id, message_id=mid)
        if not ok:
            send(chat_id, "⚠️ الملف اتحمّل بس تليجرام رفض يستقبله. جرّب جودة أقل.")
    except Exception as e:
        STATS["errors"] += 1
        msg = explain_error(clean_err(str(e)))
        if mid:
            edit(chat_id, mid, msg)
        else:
            send(chat_id, msg)
    finally:
        SEM.release()
        shutil.rmtree(outdir, ignore_errors=True)


def send_file(chat_id, path, caption, is_audio, info, dur):
    size = os.path.getsize(path)
    if size > 50 * 1024 * 1024:
        return False
    ext = os.path.splitext(path)[1].lower()
    name = re.sub(r"[^\w\.\-]+", "_", (info.get("title") or "video"))[:60] + ext
    with open(path, "rb") as fh:
        if is_audio:
            res = tg("sendAudio", files={"audio": (name, fh)},
                     chat_id=chat_id, caption=caption[:1000], duration=int(dur or 0), timeout=600)
        elif ext in (".mp4", ".mov", ".m4v"):
            params = {"chat_id": chat_id, "caption": caption[:1000], "supports_streaming": "true"}
            if dur:
                params["duration"] = int(dur)
            w, h = info.get("width"), info.get("height")
            if w and h:
                params["width"], params["height"] = int(w), int(h)
            res = tg("sendVideo", files={"video": (name, fh)}, timeout=900, **params)
            if not res:
                fh.seek(0)
                res = tg("sendDocument", files={"document": (name, fh)},
                         chat_id=chat_id, caption=caption[:1000], timeout=900)
        else:
            res = tg("sendDocument", files={"document": (name, fh)},
                     chat_id=chat_id, caption=caption[:1000], timeout=900)
    return bool(res)


def explain_error(msg):
    m = msg.lower()
    if "sign in to confirm" in m or "not a bot" in m:
        return ("⚠️ يوتيوب رفض الطلب من سيرفر الاستضافة وطلب تأكيد إننا مش روبوت.\n"
                "ده بيحصل مع السيرفرات (مش الموبايل). جرّب تاني بعد شوية، أو حمّل الفيديو ده من تطبيق يوتيوب.")
    if "unexpected response from webpage" in m or "403" in m and "tiktok" in m:
        return ("⚠️ تيك توك رفض الطلب من السيرفر (حجب IP).\n"
                "جرّب لينك تاني، أو استخدم لينك المشاركة من التطبيق (Share ← Copy link).")
    if "login" in m or "empty media response" in m or "private" in m or "cookies" in m:
        return ("⚠️ الموقع ده محتاج تسجيل دخول أو الفيديو مش عام.\n"
                "اتأكد إن اللينك متاح من غير تسجيل دخول وجرّب تاني.")
    if "unsupported url" in m or "no suitable" in m:
        return ("⚠️ yt-dlp مش عارف يقرا اللينك ده.\n"
                "لو اللينك من تطبيق (Share ← Copy link) جرّب تفتحه في المتصفح وتاخد اللينك الكامل من شريط العنوان.")
    if "unavailable" in m or "404" in m or "not found" in m:
        return "⚠️ الفيديو مش موجود أو اتحذف. اتأكد من اللينك."
    if "timed out" in m or "timeout" in m:
        return "⚠️ الاتصال بالسيرفر بطيء. جرّب تاني."
    if not msg:
        return "⚠️ اللينك ده مش مدعوم أو مفيهوش فيديو. جرّب لينك الفيديو نفسه."
    return "⚠️ مقدرتش أنزّل الفيديو.\nالسبب: " + msg[:300]


def handle_update(update):
    STATS["updates"] += 1
    STATS["last_update_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    try:
        if "callback_query" in update:
            cq = update["callback_query"]
            msg = cq.get("message") or {}
            chat = (msg.get("chat") or {}).get("id")
            data = cq.get("data") or ""
            if data.startswith("p|"):
                key = data.split("|", 1)[1]
                pl = PLATFORM_BY_KEY.get(key)
                answer_cb(cq.get("id"), "")
                if not pl:
                    return
                PENDING[chat] = (key, time.time())
                if pl[4]:
                    send(chat, "⚠️ " + pl[4] + "\n\nلو عايز تجرب ابعت اللينك برضه.", back_kb())
                elif key == "other":
                    send(chat, "ابعت لينك الفيديو من أي موقع، وأنا هحاول أنزّله.", back_kb())
                else:
                    send(chat, f"ابعت لينك {pl[2]} 🎬", back_kb())
                return
            if data == "menu":
                answer_cb(cq.get("id"), "")
                send(chat, MENU_TEXT, menu_kb())
                return
            if data == "help":
                answer_cb(cq.get("id"), "")
                send(chat, HELP_TEXT, back_kb())
                return
            handle_choice(cq.get("id"), chat, data)
            return
        msg = update.get("message") or update.get("edited_message") or {}
        chat_id = (msg.get("chat") or {}).get("id")
        text = msg.get("text") or msg.get("caption") or ""
        if not chat_id or not text:
            return
        note(chat_id, "text", text)
        if text.startswith("/start") or text.startswith("/help"):
            send(chat_id, MENU_TEXT, menu_kb())
            return
        if text.strip() in ("رجوع", "القائمة"):
            send(chat_id, MENU_TEXT, menu_kb())
            return
        if text.startswith("/health"):
            send(chat_id, json.dumps({k: v for k, v in STATS.items() if k != "webhook"}, ensure_ascii=False))
            return
        m = URL_RE.search(text)
        if not m:
            send(chat_id, "ابعتلي لينك فيديو 🎬\n" + MENU_TEXT, menu_kb())
            return
        url = m.group(0)
        pend = PENDING.get(chat_id)
        if pend and pend[0] != "other":
            actual = platform_for(url)
            if actual and actual != pend[0]:
                send(chat_id, f"اللينك ده من {platform_name(actual)} مش {platform_name(pend[0])} — هحاول أنزّله برضه.")
        handle_link(chat_id, url)
    except Exception:
        STATS["errors"] += 1
        STATS["last_error"] = traceback.format_exc()[-600:]


# ---------------------------------------------------------------- web server
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urlparse(self.path)
        if u.path == "/health" or u.path == "/":
            self._json({"ok": True, "recent": RECENT[-10:], "uptime": int(time.time() - START),
                        "ytdlp": yt_dlp.version.__version__, "stats": STATS,
                        "webhook_path": f"/tg/{SECRET[:6]}***", "limit_mb": LIMIT // (1024 * 1024)})
            return
        if u.path == f"/tg/{SECRET}/photo":
            q = parse_qs(u.query)
            url = (q.get("url") or [""])[0]
            imgs = tiktok_images(url)
            dbg = {}
            try:
                rr = requests.get(url, headers={"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"}, timeout=30)
                dbg["status"] = rr.status_code
                dbg["len"] = len(rr.text)
                mm = re.search(r'id="__UNIVERSAL_DATA_FOR_REHYDRATION__"[^>]*>(.*?)</script>', rr.text, re.S)
                dbg["has_blob"] = bool(mm)
                if mm:
                    dd = json.loads(mm.group(1))
                    dbg["scope_keys"] = list((dd.get("__DEFAULT_SCOPE__") or {}).keys())[:12]
                vid = re.search(r"/(?:photo|video)/(\d+)", url)
                if vid:
                    q = {"aweme_id": vid.group(1), "device_platform": "android", "os": "android",
                         "aid": "1233", "app_name": "musical_ly", "version_code": "350103",
                         "version_name": "35.1.3", "manifest_version_code": "2023501030",
                         "device_id": "7311111111111111111", "iid": "7311111111111111112",
                         "channel": "googleplay", "language": "en", "region": "US",
                         "os_version": "13", "device_type": "Pixel 7", "resolution": "1080*2400"}
                    rr2 = requests.get("https://api22-normal-c-useast2a.tiktokv.com/aweme/v1/feed/",
                                       params=q, timeout=30,
                                       headers={"User-Agent": "com.zhiliaoapp.musically/2023501030 (Linux; U; Android 13; en_US; Pixel 7) Cronet/58.0.2991.0"})
                    dbg["api_status"] = rr2.status_code
                    dbg["api_len"] = len(rr2.content)
                    try:
                        jj = rr2.json()
                        dbg["api_keys"] = list(jj.keys())[:8]
                        al = jj.get("aweme_list") or []
                        dbg["aweme_n"] = len(al)
                        if al:
                            dbg["has_image_post"] = bool(al[0].get("image_post_info"))
                    except Exception as ex2:
                        dbg["api_json_err"] = str(ex2)[:120]
            except Exception as ex:
                dbg["err"] = str(ex)[:200]
            self._json({"count": len(imgs), "first": imgs[:1], "debug": dbg})
            return
        if u.path == f"/tg/{SECRET}/menu":
            self._json({"text": MENU_TEXT, "reply_markup": menu_kb()})
            return
        if u.path == f"/tg/{SECRET}/extractors":
            out = subprocess.run(["yt-dlp", "--list-extractors"], capture_output=True, text=True)
            names = [l.strip() for l in out.stdout.splitlines() if l.strip()]
            self._json({"version": yt_dlp.version.__version__, "count": len(names), "extractors": names})
            return
        if u.path == f"/tg/{SECRET}/selftest":
            q = parse_qs(u.query)
            url = (q.get("url") or [""])[0]
            h = (q.get("h") or ["360"])[0]
            chat = (q.get("chat") or [""])[0]
            if not url:
                self._json({"error": "url required"}, 400)
                return
            t0 = time.time()
            try:
                info = probe(url)
                out = {"probe": "ok", "title": info.get("title"), "duration": info.get("duration"),
                       "heights": sorted({f.get("height") for f in (info.get("formats") or [])
                                          if f and f.get("height")}),
                       "extractor": info.get("extractor_key")}
                outdir = os.path.join(WORK, "st" + uuid.uuid4().hex)
                os.makedirs(outdir, exist_ok=True)
                try:
                    path, info2 = run_download(url, h, outdir, lambda d: None)
                    out["download"] = "ok"
                    out["size_mb"] = round(os.path.getsize(path) / (1024 * 1024), 2)
                    out["height_used"] = h
                    if chat:
                        ok = send_file(chat, path, "اختبار ✅ " + (info.get("title") or "")[:80],
                                       h == "audio", info2, info2.get("duration") or duration_of(path))
                        out["sent_to_telegram"] = bool(ok)
                except Exception as e:
                    out["download"] = "fail"
                    out["download_error"] = clean_err(str(e))
                finally:
                    shutil.rmtree(outdir, ignore_errors=True)
                try:
                    kb, _ = quality_menu("test", info)
                    out["menu"] = [b["text"] for row in kb["inline_keyboard"] for b in row]
                except Exception:
                    pass
                out["seconds"] = round(time.time() - t0, 1)
                self._json(out)
            except Exception as e:
                self._json({"probe": "fail", "error": clean_err(str(e)),
                            "seconds": round(time.time() - t0, 1)})
            return
        self._json({"error": "not found"}, 404)

    def do_POST(self):
        u = urlparse(self.path)
        if u.path != f"/tg/{SECRET}":
            self._json({"error": "not found"}, 404)
            return
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        self._json({"ok": True})
        try:
            update = json.loads(raw.decode("utf-8", "ignore"))
        except Exception:
            return
        threading.Thread(target=handle_update, args=(update,), daemon=True).start()


def set_webhook():
    if not BOT_TOKEN:
        print("[webhook] no BOT_TOKEN, skipping", flush=True)
        return
    if not BASE_URL:
        print("[webhook] no BASE_URL, skipping", flush=True)
        return
    url = f"{BASE_URL}/tg/{SECRET}"
    try:
        r = requests.get(f"{API}/setWebhook", params={
            "url": url, "drop_pending_updates": "true",
            "allowed_updates": json.dumps(["message", "edited_message", "callback_query"]),
            "max_connections": 20,
        }, timeout=60).json()
        print("[webhook] set:", url, r, flush=True)
    except Exception as e:
        print("[webhook] failed:", e, flush=True)


if __name__ == "__main__":
    os.makedirs(WORK, exist_ok=True)
    print(f"video bot on {PORT}, webhook path /tg/{SECRET}", flush=True)
    threading.Thread(target=set_webhook, daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
