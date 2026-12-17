"""Web page + job queue. One job at a time, files deleted after use: made for 1 GB of RAM."""

import base64
import ipaddress
import os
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


def fetch_audio(url: str, media: Path) -> str:
    """Download only the sound of the video at `url` into `media`; return its title."""
    with tempfile.TemporaryDirectory(dir=DATA) as tmp:
        try:
            r = subprocess.run(
                [sys.executable, "-m", "yt_dlp", "--no-playlist", "--no-progress", "-f", "bestaudio/best",
                 "--max-filesize", f"{MAX_MB}M", "--no-simulate", "--print", "title", "--encoding", "utf-8",
                 "-o", str(Path(tmp) / "media.%(ext)s"), "--", url],
                capture_output=True, encoding="utf-8", errors="replace", timeout=1800,
            )  # fmt: skip
        except subprocess.TimeoutExpired as e:
            raise SublocError("The download took too long.") from e
        files = [f for f in Path(tmp).glob("media.*") if f.suffix not in (".part", ".ytdl")]
        if r.returncode or not files:
            print(r.stderr[-1000:])
            last = (r.stderr.strip().splitlines() or ["file too large or not available"])[-1]
            raise SublocError(f"Couldn't download the link: {last[:200]}")
        files[0].replace(media)
        return (r.stdout.strip().splitlines() or ["video"])[0]


def run_link(job_id: str, url: str, source: str | None, target: str) -> None:
    job = jobs[job_id]
    media = DATA / f"{job_id}.media"
    try:
        job["status"] = "download"
        title = fetch_audio(url, media)
        job["name"] = "".join(c for c in title if c not in '\\/:*?"<>|')[:100] or "video"
    except Exception as e:
        print(repr(e))
        error = str(e) if isinstance(e, SublocError) else "Download failed. Check the server log."
        job.update(status="error", error=error, finished=time.time())
        return
    run(job_id, media, source, target)


@app.post("/link")
def create_from_link(url: str, target: str = "ar", source: str = ""):
    if target not in LANGS or target == "mixed" or (source and source not in LANGS):
        raise HTTPException(400, "Unknown language")
    check_url(url)
    cleanup()
    job_id = uuid.uuid4().hex
    with lock:
        if sum(1 for j in jobs.values() if not j.get("finished")) >= QUEUE:
            raise HTTPException(429, "The queue is full, try again later")
        jobs[job_id] = {"status": "queued", "progress": 0, "name": "video", "target": target}
    worker.submit(run_link, job_id, url, source or None, target)
    return {"id": job_id}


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
