"""Lightweight pipeline: ffmpeg -> speech API -> Subloc segmentation and translation -> SRT."""

import json
import os
import subprocess
import tempfile
import time
from pathlib import Path

import httpx

from subloc import translate as tr
from subloc.asr import _is_junk
from subloc.errors import ContextTooLong, ModelNotAvailable, SublocError, TranslatorUnavailable
from subloc.langs import LANGS
from subloc.media import probe
from subloc.models import Cue, Word
from subloc.segment import segment
from subloc.subtitles import write_srt

API_URL = os.getenv("API_URL", "https://api.groq.com/openai/v1").rstrip("/")
API_KEY = os.getenv("API_KEY", "")
ASR_MODEL = os.getenv("ASR_MODEL", "whisper-large-v3")
LLM_URL = os.getenv("LLM_URL", API_URL).rstrip("/")
LLM_KEY = os.getenv("LLM_KEY", API_KEY)
LLM_MODEL = os.getenv("LLM_MODEL", "openai/gpt-oss-120b")
CHUNK = 600  # seconds of audio per speech request
MAX_WAIT = 120  # longest rate-limit pause we sit through
tr.BATCH = int(os.getenv("BATCH", "15"))  # smaller requests suit free-tier token limits

FORMAT_HINT = (
    ' Answer with JSON only, shaped {"lines": [{"id": 1, "src": "first words of the line", "text": "translation"}]}.'
)


def post(url: str, key: str, **kw) -> httpx.Response:
    """POST that waits out short rate limits (429) and brief server errors."""
    for attempt in range(6):
        try:
            r = httpx.post(url, headers={"Authorization": f"Bearer {key}"}, timeout=300, **kw)
        except httpx.HTTPError as e:
            if attempt == 5:
                raise TranslatorUnavailable("Couldn't reach the API.", str(e)) from e
            time.sleep(2**attempt)
            continue
        if r.status_code not in (429, 500, 502, 503) or attempt == 5:
            return r
        try:
            wait = float(r.headers.get("retry-after", 2**attempt))
        except ValueError:
            wait = 2**attempt
        if wait > MAX_WAIT:
            break
        time.sleep(wait + 0.5)
    raise TranslatorUnavailable("The API rate limit is used up. Try again later.", r.text[:300])


class ApiClient:
    """Stands in for subloc.llm.LMStudio: same chat() signature, hosted API with a key."""

    def __init__(self):
        self.formats = ["json_schema", "json_object", None]  # drop the ones the provider rejects

    def chat(self, model, messages, json_schema=None, temperature=0.3, reasoning=None) -> str:
        messages = [{**messages[0], "content": messages[0]["content"] + FORMAT_HINT}, *messages[1:]]
        while True:
            fmt = self.formats[0]
            body = {"model": model, "messages": messages, "temperature": temperature}
            if fmt == "json_schema" and json_schema:
                body["response_format"] = {"type": fmt, "json_schema": {"name": "result", "schema": json_schema}}
            elif fmt:
                body["response_format"] = {"type": "json_object"}
            r = post(f"{LLM_URL}/chat/completions", LLM_KEY, json=body)
            if r.status_code == 400 and len(self.formats) > 1:
                self.formats = self.formats[1:]
                continue
            if r.status_code == 413:
                raise ContextTooLong("Request too large.", r.text[:300])
            if r.status_code in (401, 403, 404):
                raise ModelNotAvailable(f"The API refused the request ({r.status_code}). Check key and model.",
                                        r.text[:300])  # fmt: skip
            if r.status_code >= 400:
                raise SublocError(f"The API returned an error ({r.status_code}).", r.text[:300])
            return r.json()["choices"][0]["message"]["content"] or ""


def language_code(name: str | None) -> str | None:
    """Whisper APIs answer "english"; Subloc uses "en"."""
    name = (name or "").lower()
    if name in LANGS:
        return name
    return next((k for k, v in LANGS.items() if v.lower().split(" ")[0] == name), None)


def transcribe(media: Path, source: str | None, progress) -> tuple[list[Cue], str | None]:
    info = probe(media)
    if not info.has_audio:
        raise SublocError("This file has no sound track.")
    cues: list[Cue] = []
    lang = source
    with tempfile.TemporaryDirectory(dir=media.parent) as tmp:
        start = 0
        while start < info.duration:
            progress("transcribe", start / info.duration)
            part = Path(tmp) / "part.mp3"
            subprocess.run(
                ["ffmpeg", "-nostdin", "-v", "error", "-y", "-ss", str(start), "-t", str(CHUNK), "-i", str(media),
                 "-map", "0:a:0", "-ac", "1", "-ar", "16000", "-b:a", "48k", "-threads", "1", str(part)],
                check=True,
            )  # fmt: skip
            data = {"model": ASR_MODEL, "response_format": "verbose_json",
                    "timestamp_granularities[]": ["segment", "word"]}  # fmt: skip
            if lang:
                data["language"] = lang
            r = post(f"{API_URL}/audio/transcriptions", API_KEY, data=data,
                     files={"file": ("part.mp3", part.read_bytes(), "audio/mpeg")})  # fmt: skip
            if r.status_code >= 400:
                raise SublocError(f"Speech API error ({r.status_code}).", r.text[:300])
            answer = r.json()
            lang = lang or language_code(answer.get("language"))
            cues += to_cues(answer, start, lang)
            start += CHUNK
    return cues, lang


def to_cues(answer: dict, offset: float, lang: str | None) -> list[Cue]:
    words = answer.get("words") or []
    out, i = [], 0
    segments = answer.get("segments") or []
    for n, seg in enumerate(segments):
        text = seg["text"].strip()
        mine = []
        while i < len(words) and (words[i]["start"] < seg["end"] or n == len(segments) - 1):
            mine.append(words[i])
            i += 1
        silent = seg.get("no_speech_prob", 0) > 0.6 and seg.get("avg_logprob", 0) < -1.0
        if _is_junk(text) or silent:
            continue
        # API word entries have no leading space; Subloc joins tokens as they are.
        gap = "" if lang in ("ja", "zh", "th") else " "
        out.append(Cue(
            id=0, start=seg["start"] + offset, end=seg["end"] + offset, text=text, lang=lang,
            words=[Word(w["start"] + offset, w["end"] + offset, gap + w["word"].strip()) for w in mine],
        ))  # fmt: skip
    return out


def make_srt(media: Path, out: Path, source: str | None, target: str, progress) -> str:
    """Write the subtitles to `out`; return a warning ("" when everything went fine)."""
    cues, lang = transcribe(media, source, progress)
    cues = segment(cues)
    if not cues:
        raise SublocError("No speech was found in this file.")
    if lang == target:
        write_srt(cues, out, translated=False, lang=lang)
        return ""
    progress("translate", 0)
    tr.translate(cues, ApiClient(), LLM_MODEL, lang, target, workers=1, log=print,
                 on_progress=lambda done, total: progress("translate", done / total))  # fmt: skip
    missing = 0
    for c in cues:
        if not c.translation:
            c.translation, missing = c.text, missing + 1
    write_srt(cues, out, translated=True, lang=target)
    return f"{missing} lines were left untranslated." if missing else ""
