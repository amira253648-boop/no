"""A browser that runs on the server; the person sees it as screenshots and controls it."""

import asyncio
import os
import re
import time
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from playwright.async_api import Error, async_playwright
from pydantic import BaseModel

CHANNEL = os.getenv("BROWSER_CHANNEL", "chrome")  # real Chrome plays H.264/AAC
BLOCKED = re.compile(r"(^|\.)(youtube\.com|youtu\.be|youtube-nocookie\.com|googlevideo\.com)$")
IDLE = 600


def add_browser(app, check_url, queue_link) -> None:
    router = APIRouter(prefix="/browse")
    state = {"pw": None, "browser": None, "page": None, "media": [], "used": 0.0, "reaper": None}
    lock = asyncio.Lock()

    async def allowed(url: str) -> bool:
        if url.startswith(("data:", "blob:", "about:")):
            return True
        if BLOCKED.search(urlsplit(url).hostname or ""):
            return False
        try:
            await asyncio.to_thread(check_url, url)
            return True
        except HTTPException:
            return False

    async def close() -> None:
        if state["browser"]:
            await state["browser"].close()
            await state["pw"].stop()
        state.update(pw=None, browser=None, page=None, media=[])

    async def reap() -> None:
        while True:
            await asyncio.sleep(60)
            async with lock:
                if time.time() - state["used"] > IDLE:
                    await close()

    async def route(r):
        if await allowed(r.request.url):
            await r.continue_()
        else:
            await r.abort()

    async def watch_request(req):
        # redirects skip route(), so leave the page if one reached a private address
        if req.redirected_from and not await allowed(req.url) and state["page"]:
            await state["page"].goto("about:blank")

    def watch_response(res):
        if res.status >= 300:
            return
        kind = res.headers.get("content-type", "").split(";")[0].lower()
        path = urlsplit(res.url).path.lower()
        if path.endswith((".ts", ".m4s")) or kind == "video/mp2t":
            return
        if kind.startswith(("audio/", "video/")) or "mpegurl" in kind or "dash+xml" in kind \
                or path.endswith((".m3u8", ".mpd", ".mp4", ".webm", ".mp3", ".m4a")):  # fmt: skip
            if res.url not in state["media"]:
                state["media"] = (state["media"] + [res.url])[-20:]

    async def get_page():
        state["used"] = time.time()
        if state["page"]:
            return state["page"]
        await close()
        state["pw"] = await async_playwright().start()
        state["browser"] = await state["pw"].chromium.launch(channel=CHANNEL)
        context = await state["browser"].new_context(
            viewport={"width": 900, "height": 600}, service_workers="block")
        await context.route("**/*", route)
        context.on("request", watch_request)
        context.on("response", watch_response)
        state["page"] = await context.new_page()

        async def close_popup(p):
            await p.close()

        context.on("page", close_popup)
        state["reaper"] = state["reaper"] or asyncio.create_task(reap())
        return state["page"]

    class Action(BaseModel):
        kind: str
        url: str = ""
        x: float = 0
        y: float = 0
        text: str = ""
        source: str = ""
        target: str = "ar"

    def need_json(request: Request) -> None:
        # blocks other sites from posting here with the saved password
        if not request.headers.get("content-type", "").startswith("application/json"):
            raise HTTPException(415, "JSON only")

    @router.get("", response_class=HTMLResponse)
    def home():
        return (Path(__file__).parent / "browse.html").read_text(encoding="utf-8")

    @router.get("/screen")
    async def screen():
        async with lock:
            if not state["page"]:
                return Response(status_code=204)
            state["used"] = time.time()
            try:
                image = await state["page"].screenshot(type="jpeg", quality=55, timeout=5000)
            except Error:
                return Response(status_code=204)
        return Response(image, media_type="image/jpeg", headers={"Cache-Control": "no-store"})

    @router.post("/action")
    async def action(a: Action, request: Request):
        need_json(request)
        async with lock:
            try:
                page = await get_page()
                if a.kind == "goto":
                    url = a.url if "://" in a.url else "https://" + a.url
                    if not await allowed(url):
                        raise HTTPException(400, "اللينك ده مش مدعوم")
                    state["media"] = []
                    await page.goto(url, wait_until="domcontentloaded", timeout=30000)
                elif a.kind == "click":
                    await page.mouse.click(a.x, a.y)
                elif a.kind == "scroll":
                    await page.mouse.wheel(0, a.y)
                elif a.kind == "type":
                    await page.keyboard.type(a.text[:500])
                elif a.kind == "enter":
                    await page.keyboard.press("Enter")
                elif a.kind == "back":
                    state["media"] = []
                    await page.go_back(timeout=30000)
            except Error as e:
                raise HTTPException(400, "المتصفح: " + str(e).splitlines()[0][:150]) from None
        return {"found": len(state["media"])}

    @router.post("/subtitle")
    async def subtitle(a: Action, request: Request):
        need_json(request)
        async with lock:
            page = state["page"]
            if not page or not page.url.startswith("http"):
                raise HTTPException(400, "افتح صفحة الفيديو الأول")
            # playlists first, then the newest files, then the page itself
            found = sorted(reversed(state["media"]), key=lambda u: ".m3u8" not in u and ".mpd" not in u)
            urls = [*found[:7], page.url]
            cookies = [{**c, "expirationDate": max(c.get("expires", 0), 0)}
                       for c in await page.context.cookies(urls)]  # fmt: skip
            session = {"cookies": cookies, "referer": page.url,
                       "userAgent": await page.evaluate("navigator.userAgent")}
            job = await asyncio.to_thread(queue_link, urls, session, a.source, a.target)
            await close()  # free the memory before processing
        return job

    app.include_router(router)
