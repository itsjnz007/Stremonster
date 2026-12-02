import sys
import asyncio
import threading, logging
import hashlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from app.core.proxy import Proxy
from playwright.async_api import Browser, async_playwright, Request, Response
from app.models.responses import *
import re, time
from app.core.logger import Logger
from urllib.parse import urlparse
from threading import Event
from typing import Optional, Callable, Awaitable
from playwright.async_api import Page, Playwright

STREAM_URL_PATTERN = r'https?://\S*(?:\.m3u8|\.mp4|/hls/|/stream/|/mp4)\S*'
SUBTITLE_PATTERN   = r'https?://\S*[._/?&#=-](?:vtt|srt|ass)(?:\W|$)'
IGNORED_REQUEST_PATTERNS = ["google-analytics", "doubleclick", "analytics.google.com"]
STREAM_IGNORE_PATTERN = r'https?://\S*(?:www\.google-analytics\.com|init\.mp4)\S*'
STREAM_CONTENT_TYPES = [
    "application/vnd.apple.mpegurl",
    "application/x-mpegurl",
    "video/mp4",
    "application/mp4",
    "video/mp2t",
]
SUBTITLE_CONTENT_TYPES = ["text/vtt", "text/srt"]

class Scraper:
    _playwright: Optional[Playwright] = None
    _browser: Optional[Browser] = None
    _loop: Optional[asyncio.AbstractEventLoop] = None
    _loop_thread: Optional[threading.Thread] = None
    _loop_ready = threading.Event()
    _browser_lock: Optional[asyncio.Lock] = None
    
    def __init__(self, 
                 base_url: str,
                 headless: bool = True, 
                 source: str = "scraper", 
                 timeout: int = 30000, 
                 subtitle_timeout: int = 1000, 
                 idle_timeout: int = 5000,
                 stream_url_pattern: str = STREAM_URL_PATTERN, 
                 subtitle_url_pattern: str = SUBTITLE_PATTERN,
                 stream_ignore_pattern: str = STREAM_IGNORE_PATTERN,
                 log_requests: bool = False,
                 page_hook: Optional[Callable[[Page, Optional[Event]], Awaitable[None]]] = None,
                 extra_http_headers: Optional[dict[str, str]] = None
    ) -> None:
        self.logger = Logger(f"scraper.{source}", level=logging.DEBUG)
        self.source = source.upper()
        self.timeout = timeout
        self.subtitle_timeout = subtitle_timeout
        self.idle_timeout = idle_timeout
        self.headless = headless
        self.stream_url_pattern = stream_url_pattern
        self.subtitle_url_pattern = subtitle_url_pattern
        self.stream_ignore_pattern = stream_ignore_pattern
        self.log_requests = log_requests
        self.page_hook = page_hook
        self.base_url = base_url
        self.headers = {
            "Origin": base_url,
            "Referer": base_url + '/'
        }
        self.extra_http_headers = extra_http_headers

    def _start_loop(self):
        Scraper._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(Scraper._loop)
        Scraper._browser_lock = asyncio.Lock()
        Scraper._loop_ready.set()
        Scraper._loop.run_forever()

    def _ensure_loop(self):
        if Scraper._loop and Scraper._loop.is_running():
            return

        Scraper._loop_ready.clear()
        Scraper._loop_thread = threading.Thread(
            target=self._start_loop,
            daemon=True,
            name=f"playwright-loop-{self.source}",
        )
        Scraper._loop_thread.start()
        if not Scraper._loop_ready.wait(timeout=10):
            raise RuntimeError("Playwright event loop failed to start")

    async def _start_browser_async(self):
        if Scraper._playwright is not None:
            try:
                await Scraper._playwright.stop()
            except Exception as error:
                self.logger.warning(f"Unable to stop stale Playwright instance: {error}")
            finally:
                Scraper._playwright = None
                Scraper._browser = None

        Scraper._playwright = await async_playwright().start()
        browser = await Scraper._playwright.chromium.launch(
            headless=self.headless,
            args=[
                "--disable-blink-features=AutomationControlled",
                "--disable-dev-shm-usage",
                "--no-sandbox",
                "--disable-setuid-sandbox",
                "--disable-features=IsolateOrigins,site-per-process",
            ],
            ignore_default_args=["--enable-automation"],
        )
        Scraper._browser = browser
        browser.on(
            "disconnected",
            lambda _: self._on_browser_disconnected(browser),
        )
        self.logger.info("Browser instance successfully launched in background")

    def _on_browser_disconnected(self, browser: Browser) -> None:
        if Scraper._browser is browser:
            Scraper._browser = None
            self.logger.warning(
                "Browser disconnected; it will be restarted on the next stream request."
            )

    def _invalidate_browser(self, browser: Browser) -> None:
        if Scraper._browser is browser:
            Scraper._browser = None
            self.logger.warning(
                "Playwright target closed; browser will be restarted on the next stream request."
            )

    def _ensure_browser(self):
        self._ensure_loop()
        if Scraper._browser is not None and Scraper._browser.is_connected(): return

        assert Scraper._loop is not None and Scraper._loop.is_running()
        future = asyncio.run_coroutine_threadsafe(
            self._ensure_browser_async(),
            Scraper._loop,
        )
        future.result(timeout=30)

    async def _ensure_browser_async(self) -> None:
        lock = Scraper._browser_lock
        if lock is None:
            raise RuntimeError("Playwright browser lock is not initialized")

        async with lock:
            if Scraper._browser is not None and Scraper._browser.is_connected():
                return
            self.logger.warning("Browser is not found or is disconnected, creating now browser instance.")
            await self._start_browser_async()

    async def _get_stream_async(self, url: str, stop_event: Optional[Event] = None,
                                title: Optional[str] = None,
                                name: Optional[str] = None) -> Optional[WebResponse]:
        if stop_event and stop_event.is_set(): return

        local_stop_event = Event()

        domain = urlparse(url).netloc
        await self._ensure_browser_async()
        browser = Scraper._browser
        if browser is None or not browser.is_connected():
            raise RuntimeError("Browser disconnected before the scrape started")
        context = await browser.new_context(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
            viewport={"width": 854, "height": 480},
            locale="en-US",
            java_script_enabled=True,
            # extra_http_headers={"Referer": f"{self.base_url}/", "Origin": f"{self.base_url}"},
            extra_http_headers=self.extra_http_headers
        )
        assert context
        await context.add_init_script(path='./app/core/plugins/anti-anti-debug.js')
        page = await context.new_page()
        context.on("page", lambda new_page: asyncio.create_task(new_page.close()))

        stream_url: Optional[str] = None
        stream_headers: Optional[dict[str, Any]] = None
        subtitle_urls: list[Subtitle] = []
        start_time = time.time()

        pending_requests: dict[str, int] = {}

        def on_request_done(request: Request):
            nonlocal pending_requests
            if any(ignored in request.url for ignored in IGNORED_REQUEST_PATTERNS):
                return
            count = pending_requests.get(request.url, 0)
            if count <= 1:
                pending_requests.pop(request.url, None)
            else:
                pending_requests[request.url] = count - 1

        def on_request(request: Request):
            nonlocal pending_requests
            if any(ignored in request.url for ignored in IGNORED_REQUEST_PATTERNS):
                return
            pending_requests[request.url] = pending_requests.get(request.url, 0) + 1
            if self.log_requests: self.logger.info(f">>> Request -> {request.url}")

        async def on_response(response: Response):
            nonlocal stream_url
            nonlocal stream_headers
            nonlocal subtitle_urls
            nonlocal pending_requests

            if any(ignored in response.url for ignored in IGNORED_REQUEST_PATTERNS):
                return

            if self.log_requests: self.logger.info(f"<<< Response -> {response.url}")
            if response.ok and not stream_url and (
                response.headers.get("content-type") in STREAM_CONTENT_TYPES
                and not re.search(self.stream_ignore_pattern, response.url, re.I)
            ):
                stream_url = response.url
                raw_headers = await response.request.all_headers()
                clean_headers: dict[str, Any] = {}
                
                for key, value in raw_headers.items():
                    # Strip outer escaped or duplicate quotes if present
                    cleaned_val = value.replace('\"', '')
                    clean_headers[key.lower()] = cleaned_val

                stream_headers = {}
                if clean_headers.get('referer'): stream_headers['referer'] = clean_headers['referer']
                if clean_headers.get('origin'): stream_headers['origin'] = clean_headers['origin']
                local_stop_event.set()
                self.logger.info(f"🎥 Stream from {domain}: {stream_url}")

            if response.ok and (
                re.search(self.subtitle_url_pattern, response.url, re.I) 
                or response.headers.get("content-type") in SUBTITLE_CONTENT_TYPES
            ):
                subtitle_urls.append(
                    Subtitle(
                        id=hashlib.blake2b(response.url.encode("utf-8"), digest_size=8).hexdigest(),
                        url=response.url,
                        lang="eng",
                        label="English",
                        synced=None,
                        subtitleFileName=None,
                        releaseGroup="SUB-UNSYNCED"
                    )
                )
                self.logger.info(f'💬 Subtitles from {domain}: {subtitle_urls}')


        try:
            page.on("request", on_request)
            page.on("response", on_response)
            page.on("requestfinished", on_request_done)
            page.on("requestfailed", on_request_done)
            await page.goto(url)
            if self.page_hook: await self.page_hook(page, local_stop_event)

            # Wait 30 seconds for stream url
            start_time = time.time()
            idle_begin_time = None
            while not stream_url:
                pending_count = sum(pending_requests.values())
                if self.log_requests: print(f"Pending requests: {pending_count} | Idle begin time: {idle_begin_time} | Elapsed: {int((time.time() - start_time) * 1000)}ms")
                if pending_count == 0 and not idle_begin_time: idle_begin_time = time.time()
                elif idle_begin_time and pending_count > 0: idle_begin_time = None
                if stop_event and stop_event.is_set(): 
                    self.logger.warning(f"Fetch stream skipped for {domain} due to stop event.")
                    return
                if idle_begin_time and time.time() - idle_begin_time > self.idle_timeout / 1000:
                    self.logger.warning(f"Fetch stream skipped for {domain} due to network idle.")
                    return
                if time.time() - start_time > (self.timeout / 1000): 
                    self.logger.warning(f"Fetch stream skipped for {domain} due to timeout.")
                    return
                await asyncio.sleep(0.1)

            # Wait additional 3 seconds for subtitles url
            start_time = time.time()
            while not subtitle_urls:
                if stop_event and stop_event.is_set(): 
                    self.logger.warning(f"Fetch subtitle skipped for {domain} due to stop event.")
                    break
                if time.time() - start_time > (self.subtitle_timeout / 1000):
                    self.logger.warning(f"Fetch subtitle skipped for {domain} due to timeout.")
                    break
                await asyncio.sleep(0.1)

            if stream_url:
                return WebResponse(
                    title=title or self.source.title(),  # TODO: Extract actual title from page content if needed
                    name=name or "1080p / 720p",
                    url=stream_url,
                    subtitles=subtitle_urls,
                    headers=stream_headers
                )

        except Exception as e:
            if (
                not stream_url
                and "Target page, context or browser has been closed" in str(e)
            ):
                raise
            self.logger.error(f" [_get_stream_async] Scraping error: {e}")
            if stream_url:
                return WebResponse(
                    title=title or "Web",
                    name=name or "1080p / 720p",
                    url=stream_url,
                    subtitles=subtitle_urls,
                )

        finally:
            elapsed_ms = int((time.time() - start_time) * 1000)
            self.logger.info(f"Response time: {elapsed_ms / 1000:.2f}s")
            try: await page.close()
            except Exception: pass
            try:
                await context.close()
            except Exception:
                pass
        
        self.logger.info(f"END {url}")

        return None

    def get_stream(self, url: str, stop_event: Optional[Event] = None,
                   title: Optional[str] = None,
                   name: Optional[str] = None) -> Optional[WebResponse]:

        self.logger.info(f"GET stream: {url}")
        self._ensure_loop()
        assert Scraper._loop

        try:
            self._ensure_browser()
            future = asyncio.run_coroutine_threadsafe(
                self._get_stream_async(url, stop_event, title=title, name=name),
                Scraper._loop,
            )
            result = future.result(timeout=(self.timeout / 1000) + 15)
            if result:
                result = Proxy.apply_proxy(result)
                if result:
                    return result
        except Exception as e:
            browser = Scraper._browser
            if browser is not None and not browser.is_connected():
                self._on_browser_disconnected(browser)
            elif (
                browser is not None
                and "Target page, context or browser has been closed" in str(e)
            ):
                self._invalidate_browser(browser)
            self.logger.error(f" [get_stream] Scraping error: {e}")
        return None

    def build_response(self, stream_url: Optional[str], subtitles: list[Subtitle] = [], 
                       headers: dict[str, str] | None = None, title: Optional[str] = None, 
                       quality: Optional[str] = None) -> Optional[WebResponse]:

            if not stream_url: return
    
            return Proxy.apply_proxy(WebResponse(
                url=stream_url,
                name=quality or "1080p / 720p",
                title=title or self.source.title(),
                headers=headers or self.headers,
                subtitles=subtitles,
                contentType = None,
                behaviorHints = None,
                cacheMaxAge = None,
                staleRevalidate = None,
                staleError = None,
            ))


    @classmethod
    async def _shutdown_async(cls):
        if Scraper._browser is not None:
            try:
                # if context is not None: await context.close()
                await Scraper._browser.close()
            except Exception:
                pass
            # self.context = None
            Scraper._browser = None

        if Scraper._playwright is not None:
            try:
                await Scraper._playwright.stop()
            except Exception:
                pass
            Scraper._playwright = None

    @classmethod
    def shutdown(cls):
        print("Closing browser and cleaning system processes...")
        if Scraper._loop and Scraper._loop.is_running():
            asyncio.run_coroutine_threadsafe(cls._shutdown_async(), Scraper._loop).result(timeout=30)
            Scraper._loop.call_soon_threadsafe(Scraper._loop.stop)
            if Scraper._loop_thread is not None:
                Scraper._loop_thread.join(timeout=5)
        print("🧹 Clean shutdown complete.")

import atexit
atexit.register(Scraper.shutdown)


if __name__ == "__main__":
    test_url = "https://www.moviesda.vision/download/8715"

    scraper = Scraper(source="flickystream", base_url="https://flickystream.su", headless=False)
    response = scraper.get_stream(test_url)
    print(f"Response: {response}")