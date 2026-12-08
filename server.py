"""VidGrab: tiny local video downloader for YouTube, Instagram, Facebook (yt-dlp backed)."""
import json
import os
import shutil
import tempfile
import threading
import uuid
import webbrowser
from contextlib import contextmanager
from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler
from pathlib import Path
from urllib.parse import urlparse, parse_qs, quote

import yt_dlp

ROOT = Path(__file__).parent
ALLOWED = ("youtube.com", "youtu.be", "instagram.com", "facebook.com", "fb.watch")
AUDIO_FORMATS = {"mp3", "m4a", "opus", "wav", "flac", "best"}  # best = keep original codec
LOSSY = {"mp3", "m4a", "opus"}
BITRATES = {"320", "256", "192", "128", "96", "64"}
VCODECS = {"auto", "h264", "vp9", "av01"}
CONTAINERS = {"mp4", "mkv", "webm"}
CODEC_NAMES = {"avc1": "h264", "vp9": "vp9", "vp09": "vp9", "av01": "av01"}
BROWSERS = {"chrome", "firefox", "safari", "edge", "brave", "chromium", "opera", "vivaldi"}
# Reading browser cookies only makes sense when the server runs on the user's own machine
LOCAL = os.environ.get("HOST", "127.0.0.1") in ("127.0.0.1", "localhost", "::1")
COOKIE_DOMAINS = ALLOWED + ("google.com",)  # YouTube sign-in lives on google.com
MAX_BODY = 1_000_000
# ponytail: in-memory jobs, lost on restart; temp dirs of never-collected jobs leak until reboot
JOBS = {}


def allowed(url):
    host = (urlparse(url).hostname or "").lower()
    return urlparse(url).scheme in ("http", "https") and any(
        host == d or host.endswith("." + d) for d in ALLOWED
    )


def pick(q, key, allowed, default):
    return q.get(key) if q.get(key) in allowed else default


def clean_cookies(text):
    """Keep only Netscape cookies.txt lines for supported sites, so stray cookies never touch yt-dlp."""
    keep = []
    for line in text.splitlines():
        f = line.split("\t")
        dom = f[0].removeprefix("#HttpOnly_").lstrip(".").lower()
        if len(f) == 7 and any(dom == d or dom.endswith("." + d) for d in COOKIE_DOMAINS):
            keep.append(line)
    if not keep:
        raise ValueError("No YouTube/Instagram/Facebook cookies found — export a Netscape-format cookies.txt.")
    return "# Netscape HTTP Cookie File\n" + "\n".join(keep) + "\n"


@contextmanager
def ydl(opts, q):
    """YoutubeDL with the request's cookies; the cookie file lives in a private dir deleted on exit."""
    d = tempfile.mkdtemp(prefix="vidgrab-ck-")  # mode 0700
    try:
        browser = q.get("browser")
        if browser:
            if not LOCAL:
                raise ValueError("Reading browser cookies only works when VidGrab runs on your own computer.")
            if browser not in BROWSERS:
                raise ValueError("Unsupported browser.")
            opts["cookiesfrombrowser"] = (browser,)
        elif q.get("cookies"):
            f = Path(d, "cookies.txt")
            f.write_text(clean_cookies(q["cookies"]))
            opts["cookiefile"] = str(f)  # yt-dlp writes refreshed cookies back here; deleted below
        with yt_dlp.YoutubeDL(opts) as y:
            yield y
    finally:
        shutil.rmtree(d, ignore_errors=True)


def ydl_opts(q, outdir):
    opts = {"quiet": True, "noplaylist": True, "outtmpl": f"{outdir}/%(title).80s.%(ext)s",
            "concurrent_fragment_downloads": 8}  # big speedup on fragmented (DASH/livestream) formats
    if q.get("kind") == "audio":
        afmt = pick(q, "afmt", AUDIO_FORMATS, "mp3")
        pp = {"key": "FFmpegExtractAudio", "preferredcodec": afmt}
        if afmt in LOSSY:
            pp["preferredquality"] = pick(q, "abr", BITRATES, "192")
        opts["format"] = "bestaudio/best"
        opts["postprocessors"] = [pp]
        return opts
    quality = q.get("quality", "")
    codec = pick(q, "vcodec", VCODECS, "auto")
    container = pick(q, "container", CONTAINERS, "mp4")
    if container == "webm" and codec in ("auto", "h264"):
        codec = "vp9"  # webm can't hold h264
    # format_sort prefers, never fails: falls back when a codec/res isn't offered
    sort = [f"res:{quality}"] if quality.isdigit() else []
    if codec != "auto":
        sort.append(f"vcodec:{codec}")
    if container == "mp4":
        sort.append("acodec:aac")
    # ponytail: mute picks a video-only stream; sites with only muxed streams keep their audio
    opts["format"] = "bv/bv*" if q.get("mute") == "1" else "bv*+ba/b"
    opts["format_sort"] = sort
    if container == "webm":
        opts["merge_output_format"] = "webm/mkv"  # mkv if the streams don't fit webm
    else:
        opts["merge_output_format"] = container
        opts["postprocessors"] = [{"key": "FFmpegVideoRemuxer", "preferedformat": container}]
    return opts


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=str(ROOT / "public"), **kw)

    def json(self, code, data):
        body = json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def host_ok(self):
        """Blocks DNS-rebinding when local: only localhost names may reach the API."""
        if not LOCAL:
            return True
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]").lower()
        return host in ("localhost", "127.0.0.1", "::1")

    def do_GET(self):
        u = urlparse(self.path)
        if not u.path.startswith("/api/"):
            return super().do_GET()
        if not self.host_ok():
            return self.json(403, {"error": "forbidden"})
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        if u.path == "/api/config":
            return self.json(200, {"browser_cookies": LOCAL})
        if u.path == "/api/progress":
            job = JOBS.get(q.get("id"))
            return self.json(200, {k: v for k, v in job.items() if k != "file"}) if job else self.json(404, {"error": "unknown job"})
        if u.path == "/api/file":
            return self.send_file(q.get("id"))
        self.json(404, {"error": "not found"})

    def do_POST(self):
        """info/download take a JSON body so cookies never land in URLs, logs or history.
        Requiring application/json forces a CORS preflight, which this server never answers: no cross-site calls."""
        u = urlparse(self.path)
        origin = self.headers.get("Origin")
        if (not self.host_ok() or self.headers.get("Content-Type", "").split(";")[0] != "application/json"
                or (origin and urlparse(origin).netloc != self.headers.get("Host"))):
            return self.json(403, {"error": "forbidden"})
        try:
            n = int(self.headers.get("Content-Length", ""))
        except ValueError:
            return self.json(411, {"error": "length required"})
        if n > MAX_BODY:
            return self.json(413, {"error": "Request too large (cookies.txt over 1 MB?)."})
        try:
            q = json.loads(self.rfile.read(n))
            assert isinstance(q, dict) and all(isinstance(v, str) for v in q.values())
        except (ValueError, AssertionError):
            return self.json(400, {"error": "bad request"})
        url = q.get("url", "")
        if not allowed(url):
            return self.json(400, {"error": "Only YouTube, Instagram and Facebook links are supported."})
        try:
            if u.path == "/api/info":
                return self.info(url, q)
            if u.path == "/api/download":
                return self.download(url, q)
            self.json(404, {"error": "not found"})
        except yt_dlp.utils.DownloadError as e:
            self.json(422, {"error": str(e).replace("ERROR: ", "")})
        except ValueError as e:
            self.json(400, {"error": str(e)})

    def info(self, url, q):
        with ydl({"quiet": True, "noplaylist": True}, q) as y:
            i = y.extract_info(url, download=False)
        fmts = i.get("formats") or []
        size = lambda f: f and (f.get("filesize") or f.get("filesize_approx"))
        best, sizes = {}, {}  # height -> best video format (highest fps, then bitrate) / largest known size
        codecs = set()
        for f in fmts:
            if not f.get("height") or f.get("vcodec") == "none":
                continue
            codecs.add(CODEC_NAMES.get((f.get("vcodec") or "").split(".")[0]))
            sizes[f["height"]] = max(sizes.get(f["height"]) or 0, size(f) or 0) or None
            rank = lambda x: (x.get("fps") or 0, x.get("tbr") or 0)
            if f["height"] not in best or rank(f) > rank(best[f["height"]]):
                best[f["height"]] = f
        audio = max((f for f in fmts if f.get("vcodec") == "none" and f.get("acodec") not in (None, "none")),
                    key=lambda f: f.get("abr") or f.get("tbr") or 0, default=None)
        self.json(200, {
            "title": i.get("title"),
            "thumbnail": i.get("thumbnail"),
            "duration": i.get("duration"),
            "uploader": i.get("uploader"),
            "site": i.get("extractor_key"),
            "qualities": [{"height": h, "fps": round(f.get("fps") or 0), "size": sizes[h]}
                          for h, f in sorted(best.items(), reverse=True)],
            "codecs": sorted(codecs - {None}),
            "audio_size": size(audio),
        })

    def download(self, url, q):
        """Start a background download; the page polls /api/progress then fetches /api/file."""
        jid = uuid.uuid4().hex
        job = JOBS[jid] = {"status": "downloading", "pct": 0, "speed": None, "eta": None, "part": 1, "error": None}
        threading.Thread(target=run_job, args=(job, url, q), daemon=True).start()
        self.json(200, {"id": jid})

    def send_file(self, jid):
        job = JOBS.get(jid)
        if not job or job["status"] != "done":
            return self.json(404, {"error": "file not ready"})
        f = job["file"]
        try:
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(f.stat().st_size))
            self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{quote(f.name)}")
            self.end_headers()
            with f.open("rb") as fh:
                shutil.copyfileobj(fh, self.wfile)
        finally:
            JOBS.pop(jid, None)
            shutil.rmtree(f.parent, ignore_errors=True)


def run_job(job, url, q):
    tmp = tempfile.mkdtemp(prefix="vidgrab-")
    seen = set()

    def hook(d):
        if d["status"] != "downloading":
            return
        seen.add(d.get("filename"))
        total = d.get("total_bytes") or d.get("total_bytes_estimate")
        job.update(part=len(seen), speed=d.get("speed"), eta=d.get("eta"),
                   pct=round(100 * d.get("downloaded_bytes", 0) / total, 1) if total else None)

    def pp_hook(d):
        if d["status"] == "started":
            job.update(status="processing")

    opts = ydl_opts(q, tmp)
    opts.update(progress_hooks=[hook], postprocessor_hooks=[pp_hook])
    try:
        with ydl(opts, q) as y:
            y.download([url])
        job.update(status="done", file=next(Path(tmp).iterdir()))
    except Exception as e:  # noqa: BLE001 - surface any failure to the page
        job.update(status="error", error=str(e).replace("ERROR: ", ""))
        shutil.rmtree(tmp, ignore_errors=True)

if __name__ == "__main__":
    assert allowed("https://www.youtube.com/watch?v=x") and allowed("https://youtu.be/x")
    assert allowed("https://www.instagram.com/reel/x/") and allowed("https://fb.watch/x")
    assert not allowed("https://evilyoutube.com/x") and not allowed("file:///etc/passwd")
    o = ydl_opts({"quality": "1080", "vcodec": "h264", "container": "webm"}, "/t")
    assert o["format_sort"] == ["res:1080", "vcodec:vp9"] and o["merge_output_format"] == "webm/mkv"
    o = ydl_opts({"kind": "audio", "afmt": "flac", "abr": "320"}, "/t")["postprocessors"][0]
    assert o == {"key": "FFmpegExtractAudio", "preferredcodec": "flac"}
    assert ydl_opts({"kind": "audio", "afmt": "x;rm", "abr": "9999"}, "/t")["postprocessors"][0]["preferredquality"] == "192"
    c = clean_cookies(".youtube.com\tTRUE\t/\tTRUE\t0\tSID\tx\n#HttpOnly_.google.com\tTRUE\t/\tTRUE\t0\tS\ty\n"
                      ".bank.com\tTRUE\t/\tTRUE\t0\tS\tz\n.evilyoutube.com\tTRUE\t/\tTRUE\t0\tS\tz\n")
    assert "SID" in c and "google" in c and "bank" not in c and "evil" not in c
    port = int(os.environ.get("PORT", 8000))
    host = os.environ.get("HOST", "127.0.0.1")  # Docker sets 0.0.0.0
    server = ThreadingHTTPServer((host, port), Handler)
    print(f"VidGrab on http://localhost:{port}")
    if LOCAL:
        webbrowser.open(f"http://localhost:{port}")
    server.serve_forever()
