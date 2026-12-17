"""Web page + job queue. One job at a time, files deleted after use: made for 1 GB of RAM."""

import base64
import ipaddress
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, Response
from pydantic import BaseModel, Field

from subloc.errors import SublocError
from subloc.langs import LANGS

from . import core

PASSWORD = os.getenv("APP_PASSWORD", "")
DATA = Path(os.getenv("DATA_DIR", "data")).resolve()
MAX_MB = int(os.getenv("MAX_UPLOAD_MB", "500"))
KEEP = 6 * 3600  # seconds a finished subtitle file is kept
QUEUE = 3

if not PASSWORD or not core.API_KEY:
    raise SystemExit("Set APP_PASSWORD and API_KEY first (see .env.example).")

shutil.rmtree(DATA, ignore_errors=True)  # leftovers of a previous run
DATA.mkdir(parents=True)
app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
jobs: dict[str, dict] = {}
worker = ThreadPoolExecutor(1)
lock = threading.Lock()


@app.middleware("http")
async def auth(request: Request, call_next):
    """Any user name + APP_PASSWORD."""
    try:
        kind, value = request.headers.get("authorization", "").split(" ", 1)
        given = base64.b64decode(value).decode().split(":", 1)[1]
        ok = kind.lower() == "basic" and secrets.compare_digest(given.encode(), PASSWORD.encode())
    except (ValueError, IndexError):
        ok = False
    if not ok:
        return Response(status_code=401, headers={"WWW-Authenticate": 'Basic realm="Subloc"'})
    return await call_next(request)


@app.get("/", response_class=HTMLResponse)
def home():
    return (Path(__file__).parent / "index.html").read_text(encoding="utf-8")


def run(job_id: str, media: Path, source: str | None, target: str) -> None:
    job = jobs[job_id]

    def progress(stage: str, frac: float) -> None:
        job.update(status=stage, progress=round(frac * 100))

    try:
        warning = core.make_srt(media, DATA / f"{job_id}.srt", source, target, progress)
        job.update(status="done", progress=100, warning=warning)
    except SublocError as e:
        job.update(status="error", error=str(e))
    except Exception as e:
        print(repr(e))
        job.update(status="error", error="Processing failed. Check the server log.")
    finally:
        media.unlink(missing_ok=True)
        job["finished"] = time.time()


def cleanup() -> None:
    for k, j in list(jobs.items()):
        if j.get("finished") and time.time() - j["finished"] > KEEP:
            (DATA / f"{k}.srt").unlink(missing_ok=True)
            del jobs[k]


@app.post("/jobs")
async def create(request: Request, name: str = "video", target: str = "ar", source: str = ""):
    """The request body is the file itself, streamed to disk (never held in memory)."""
    if target not in LANGS or target == "mixed" or (source and source not in LANGS):
        raise HTTPException(400, "Unknown language")
    cleanup()
    job_id = uuid.uuid4().hex
    with lock:
        if sum(1 for j in jobs.values() if not j.get("finished")) >= QUEUE:
            raise HTTPException(429, "The queue is full, try again later")
        jobs[job_id] = {"status": "upload", "progress": 0, "name": Path(name).stem[:100] or "video", "target": target}
    media = DATA / f"{job_id}.media"
    try:
        size = 0
        with media.open("wb") as f:
            async for chunk in request.stream():
                size += len(chunk)
                if size > MAX_MB * 1024 * 1024:
                    raise HTTPException(413, f"The file is larger than {MAX_MB} MB")
                f.write(chunk)
        if not size:
            raise HTTPException(400, "Empty file")
    except BaseException:
        media.unlink(missing_ok=True)
        jobs.pop(job_id, None)
        raise
    jobs[job_id]["status"] = "queued"
    worker.submit(run, job_id, media, source or None, target)
    return {"id": job_id}


def check_url(url: str) -> None:
    """Only public web addresses: the server must not be used to reach its own network."""
    try:
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError
        for info in socket.getaddrinfo(parts.hostname, None):
            if not ipaddress.ip_address(info[4][0]).is_global:
                raise ValueError
    except (ValueError, OSError):
        raise HTTPException(400, "Bad link") from None


def cookie_file(cookies: list, path: Path) -> None:
    """The browser's cookies in the Netscape format yt-dlp reads."""
    lines = ["# Netscape HTTP Cookie File"]
    for c in cookies[:500]:
        try:
            domain = str(c["domain"])
            row = [domain, "TRUE" if domain.startswith(".") else "FALSE", str(c.get("path", "/")),
                   "TRUE" if c.get("secure") else "FALSE", str(int(c.get("expirationDate") or 0)),
                   str(c["name"]), str(c["value"])]  # fmt: skip
        except (KeyError, TypeError, ValueError):
            continue
        if not any(ch in field for field in row for ch in "\t\r\n"):
            lines.append("\t".join(row))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def why(url: str, message: str) -> str:
    """One readable line per address, without the secret part after '?'."""
    parts = urlsplit(url)
    message = re.sub(r"\?[^\s'\")>]+", "?…", message)
    hints = {"404": "اللينك مش موجود أو انتهى", "403": "الموقع رافض السيرفر", "401": "محتاج تسجيل دخول",
             "429": "طلبات كتير، استنى شوية", "Unsupported URL": "الصفحة دي مفيهاش فيديو الأداة تعرفه",
             "DRM": "الفيديو محمي ومش هينزل", "Cloudflare": "فحص الروبوت منع السيرفر",
             "not a bot": "فحص الروبوت منع السيرفر", "timed out": "الموقع اتأخر في الرد"}  # fmt: skip
    hint = next((v for k, v in hints.items() if k in message), "خطأ غير معروف")
    return f"{parts.hostname}{parts.path[-40:]}: {hint}\n{message[:200]}"


def fetch_audio(urls: list[str], media: Path, session: dict) -> str:
    """Try each address until one gives the sound; return the title. Cookies live only in the temp folder."""
    errors = []
    for n, url in enumerate(urls, 1):
        with tempfile.TemporaryDirectory(dir=DATA) as tmp:
            cmd = [sys.executable, "-m", "yt_dlp", "--no-playlist", "--no-progress", "-f", "bestaudio/best",
                   "--max-filesize", f"{MAX_MB}M", "--no-simulate", "--print", "title", "--encoding", "utf-8",
                   "-o", str(Path(tmp) / "media.%(ext)s")]  # fmt: skip
            if session.get("cookies"):
                cookie_file(session["cookies"], Path(tmp) / "cookies.txt")
                cmd += ["--cookies", str(Path(tmp) / "cookies.txt")]
            if session.get("userAgent"):
                cmd += ["--user-agent", session["userAgent"]]
            if session.get("referer") and session["referer"] != url:
                cmd += ["--referer", session["referer"]]
            try:
                r = subprocess.run([*cmd, "--", url], capture_output=True, encoding="utf-8",
                                   errors="replace", timeout=1800)  # fmt: skip
            except subprocess.TimeoutExpired:
                errors.append(f"{n}) " + why(url, "timed out"))
                continue
            files = [f for f in Path(tmp).glob("media.*") if f.suffix not in (".part", ".ytdl")]
            if r.returncode or not files:
                last = (r.stderr.strip().splitlines() or ["file too large or not available"])[-1]
                errors.append(f"{n}) " + why(url, last))
                print(errors[-1])
                continue
            files[0].replace(media)
            return (r.stdout.strip().splitlines() or ["video"])[0]
    raise SublocError("مقدرتش أنزّل:\n" + "\n".join(errors))


def run_link(job_id: str, urls: list[str], session: dict, source: str | None, target: str) -> None:
    job = jobs[job_id]
    media = DATA / f"{job_id}.media"
    try:
        job["status"] = "download"
        title = fetch_audio(urls, media, session)
        job["name"] = "".join(c for c in title if c not in '\\/:*?"<>|')[:100] or "video"
    except Exception as e:
        print(type(e).__name__)
        error = str(e) if isinstance(e, SublocError) else "Download failed. Check the server log."
        job.update(status="error", error=error, finished=time.time())
        return
    run(job_id, media, source, target)


def queue_link(urls: list[str], session: dict, source: str, target: str) -> dict:
    if target not in LANGS or target == "mixed" or (source and source not in LANGS):
        raise HTTPException(400, "Unknown language")
    for url in urls:
        check_url(url)
    cleanup()
    job_id = uuid.uuid4().hex
    with lock:
        if sum(1 for j in jobs.values() if not j.get("finished")) >= QUEUE:
            raise HTTPException(429, "The queue is full, try again later")
        jobs[job_id] = {"status": "queued", "progress": 0, "name": "video", "target": target}
    worker.submit(run_link, job_id, urls, session, source or None, target)
    return {"id": job_id}


@app.post("/link")
def create_from_link(url: str, target: str = "ar", source: str = ""):
    return queue_link([url], {}, source, target)


class Session(BaseModel):
    """What the extension sends: the addresses it found and this site's session."""

    urls: list[str] = Field(min_length=1, max_length=8)
    cookies: list[dict] = []
    userAgent: str = ""
    referer: str = ""
    target: str = "ar"
    source: str = ""


@app.post("/session")
def create_from_session(data: Session):
    session = {"cookies": data.cookies, "userAgent": data.userAgent[:400], "referer": data.referer}
    return queue_link(data.urls, session, data.source, data.target)


@app.get("/jobs/{job_id}")
def status(job_id: str):
    if job_id not in jobs:
        raise HTTPException(404, "Unknown job")
    return jobs[job_id]


@app.get("/jobs/{job_id}/srt")
def download(job_id: str):
    job = jobs.get(job_id)
    if not job or job["status"] != "done":
        raise HTTPException(404, "Not ready")
    return FileResponse(DATA / f"{job_id}.srt", filename=f"{job['name']}.{job['target']}.srt")


from .browser import add_browser  # noqa: E402

add_browser(app, check_url, queue_link)
