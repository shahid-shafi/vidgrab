# VidGrab

Local web app to download YouTube, Instagram and Facebook videos (video up to 8K with resolution/fps, codec H.264/VP9/AV1, MP4/MKV/WebM, optional mute; or audio as MP3/M4A/Opus/FLAC/WAV/original at 64–320 kbps). `?url=<link>` prefills and fetches. Backed by [yt-dlp](https://github.com/yt-dlp/yt-dlp); needs `ffmpeg` on PATH, plus [deno](https://deno.com) for full-speed YouTube downloads.

```sh
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python server.py   # opens http://localhost:8000
```

**Sign-in / age-restricted videos:** open "Video needs sign-in?" on the page. Locally, pick your browser and VidGrab reads its cookies directly; when deployed, upload a `cookies.txt` instead. Cookies are used for that one request and then deleted. Use a spare account.

Keep yt-dlp updated (`.venv/bin/pip install -U yt-dlp`) — sites change often. Only download content you have rights to.
