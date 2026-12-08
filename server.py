"""VidGrab: tiny local video downloader for YouTube, Instagram, Facebook (yt-dlp backed)."""
import json
import shutil
import tempfile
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


def allowed(url):
    host = (urlparse(url).hostname or "").lower()
    return urlparse(url).scheme in ("http", "https") and any(
        host == d or host.endswith("." + d) for d in ALLOWED
    )


def pick(q, key, allowed, default):
    return q.get(key) if q.get(key) in allowed else default


def ydl_opts(q, outdir):
    opts = {"quiet": True, "noplaylist": True, "outtmpl": f"{outdir}/%(title).80s.%(ext)s"}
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

    def do_GET(self):
        u = urlparse(self.path)
        if not u.path.startswith("/api/"):
            return super().do_GET()
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        url = q.get("url", "")
        if not allowed(url):
            return self.json(400, {"error": "Only YouTube, Instagram and Facebook links are supported."})
        try:
            if u.path == "/api/info":
                return self.info(url)
            if u.path == "/api/download":
                return self.download(url, q)
            self.json(404, {"error": "not found"})
        except yt_dlp.utils.DownloadError as e:
            self.json(422, {"error": str(e).replace("ERROR: ", "")})

    def info(self, url):
        with yt_dlp.YoutubeDL({"quiet": True, "noplaylist": True}) as y:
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
        tmp = tempfile.mkdtemp(prefix="vidgrab-")
        try:
            # ponytail: downloads fully to disk before sending; stream-through if huge files matter
            with yt_dlp.YoutubeDL(ydl_opts(q, tmp)) as y:
                y.download([url])
            f = next(Path(tmp).iterdir())
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(f.stat().st_size))
            self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{quote(f.name)}")
            self.end_headers()
            with f.open("rb") as fh:
                shutil.copyfileobj(fh, self.wfile)
        finally:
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
    print("VidGrab on http://localhost:8000")
    ThreadingHTTPServer(("127.0.0.1", 8000), Handler).serve_forever()
