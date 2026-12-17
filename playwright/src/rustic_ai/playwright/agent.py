import asyncio
from concurrent.futures import Future
from datetime import datetime, timezone
from enum import StrEnum
import mimetypes
import os
import re
import threading
from typing import Any, Dict, List, Optional, Sequence, Set, TypeVar
from urllib.parse import urljoin, urlparse, urlsplit
from uuid import uuid4

from install_playwright import install
from markdownify import markdownify as md
from playwright.async_api import BrowserContext
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Frame, Page, Playwright, async_playwright
from pydantic import BaseModel, Field
import shortuuid

from rustic_ai.core.agents.commons.media import MediaLink
from rustic_ai.core.agents.commons.message_formats import ErrorMessage
from rustic_ai.core.guild import Agent, agent
from rustic_ai.core.guild.agent_ext.depends.filesystem.filesystem import FileSystem
from rustic_ai.core.guild.dsl import BaseAgentProps
from rustic_ai.core.utils.json_utils import JsonDict

T = TypeVar("T")


class ScrapingOutputFormat(StrEnum):
    TEXT_HTML = "text/html"
    MARKDOWN = "text/markdown"


class BrowserLifecycle(StrEnum):
    PER_REQUEST = "per_request"  # Close after each request
    IDLE_TIMEOUT = "idle_timeout"  # Close after idle period (use browser_idle_timeout_s)
    PERSISTENT = "persistent"  # Keep alive until agent shutdown


class WebScrapingRequest(BaseModel):
    id: str = Field(default_factory=shortuuid.uuid, title="ID of the request")
    links: List[MediaLink] = Field(..., title="URL to scrape")
    output_format: ScrapingOutputFormat = Field(
        default=ScrapingOutputFormat.TEXT_HTML,
        title="Output format of the scraped content",
        description="The format in which the scraped content will be saved. Default is text/html.",
    )

    transformer_options: JsonDict = Field(
        default={},
        title="Options for the transformer",
        description="Options for the transformer to be applied to the scraped content. Default is an empty dictionary.",
    )

    max_pages: Optional[int] = Field(
        default=None, ge=1, le=10000, description="Maximum page attempts for this request, including recursive links."
    )

    depth: int = Field(
        default=0,
        title="Depth of recursive link scraping",
        description=(
            "If 0, only scrape the input page. If 1, also scrape all links on the page. "
            "If 2, recurse into those links, and so on."
        ),
    )

    scrape_external_links: bool = Field(
        default=False,
        title="Scrape external links",
        description="If True, allows scraping of links pointing to domains outside the initial one.",
    )

    force: bool = Field(
        default=False,
        title="Force scrape the url",
        description=(
            "Scrape a previously visited URL when force is true. "
            "Otherwise avoid scraping the same URL multiple times."
        ),
    )


class WebScrapingCompleted(BaseModel):
    id: str = Field(..., title="ID of the request")
    links: List[MediaLink] = Field(..., title="URL to scrape")
    requested: int = Field(default=0, title="How many links the scrape was asked to read; links holds those read")


class PlaywrightScraperConfig(BaseAgentProps):
    headless: bool = Field(
        default=True,
        title="Run browser in headless mode",
        description="If True, the browser will run in headless mode (no GUI).",
    )
    parallel_pages: int = Field(
        default=5,
        title="Number of parallel pages to scrape",
        description="The number of pages to scrape in parallel.",
    )
    browser_lifecycle: BrowserLifecycle = Field(
        default=BrowserLifecycle.PERSISTENT,
        title="Browser lifecycle strategy",
        description=(
            "Strategy for managing browser lifecycle: "
            "PER_REQUEST - close after each request, "
            "IDLE_TIMEOUT - close after idle period, "
            "PERSISTENT - keep alive until shutdown."
        ),
    )
    browser_idle_timeout_s: float = Field(
        default=10.0,
        title="Browser idle close timeout (seconds)",
        description="How long to wait before closing browser when using IDLE_TIMEOUT lifecycle strategy.",
        ge=0.0,
    )
    max_document_bytes: int = Field(
        default=16 * 1024 * 1024,
        title="Largest document to save (bytes)",
        description=(
            "A link that serves a PDF is saved as the PDF itself, up to this size; a larger one is reported as a "
            "DOCUMENT_TOO_LARGE error."
        ),
        ge=1,
    )
    browser_channel: Optional[str] = Field(
        default="chrome",
        title="Browser channel",
        description=(
            "Playwright channel to read pages with: 'chrome' uses the installed Google Chrome. When the channel can't "
            "be launched, or is None, the bundled Chromium is used."
        ),
    )
    user_data_dir: Optional[str] = Field(
        default=None,
        title="Browser profile folder",
        description=(
            "Folder of the persistent browser profile, which keeps cookies and consent choices between reads; one "
            "profile per browser channel is kept inside it. Defaults to ~/.rustic_ai/rustic_assistant/reader."
        ),
    )


def default_profile_root() -> str:
    """Where the Web Reader keeps its browser profiles when `user_data_dir` is not set."""
    return os.path.join(os.path.expanduser("~"), ".rustic_ai", "rustic_assistant", "reader")


def resolve_profile_dir(user_data_dir: Optional[str], channel: Optional[str], suffix: Optional[str] = None) -> str:
    """
    Create and return the profile folder for a browser channel. Each channel gets its own folder, since Chromium
    refuses a profile written by a newer Chrome; `suffix` names a profile private to one agent.
    """
    name = channel or "chromium"
    if suffix:
        name = f"{name}-{suffix}"
    path = os.path.join(os.path.expanduser(user_data_dir) if user_data_dir else default_profile_root(), name)
    os.makedirs(path, exist_ok=True)
    return path


def unheadless_user_agent(user_agent: str) -> str:
    """The browser's own user agent without the headless marker, which sites flag as a bot."""
    return user_agent.replace("HeadlessChrome", "Chrome")


_PROFILE_LOCKED = ("ProcessSingleton", "SingletonLock")
# Chrome's sandbox can't start: unprivileged user namespaces are restricted (Ubuntu 23.10 and later, with AppArmor)
# or the agent already runs in another sandbox's namespace (bubblewrap).
_NO_SANDBOX = ("No usable sandbox",)
_VIEWPORT = {"width": 1920, "height": 1080}

# Accept buttons of common consent managers, tried before the button texts below.
CONSENT_ACCEPT_SELECTORS: Sequence[str] = (
    "#onetrust-accept-btn-handler",  # OneTrust
    "#accept-recommended-btn-handler",  # OneTrust preference centre
    "#CybotCookiebotDialogBodyLevelButtonLevelOptinAllowAll",  # Cookiebot
    "#CybotCookiebotDialogBodyButtonAccept",  # Cookiebot
    "#didomi-notice-agree-button",  # Didomi
    ".qc-cmp2-summary-buttons button[mode='primary']",  # Quantcast
    "#truste-consent-button",  # TrustArc banner
    ".truste-consent-button",  # TrustArc
    "button[data-testid='uc-accept-all-button']",  # Usercentrics (CSS reaches its open shadow root)
    "#uc-btn-accept-banner",  # Usercentrics, older
    "button#L2AGLb",  # Google's consent ("Accept all")
    "form[action*='consent.google'] button[aria-label='Accept all']",  # Google's consent page
)

_CONSENT_ACCEPT_CSS = ", ".join(CONSENT_ACCEPT_SELECTORS)

# A consent button by its text, matched whole and ignoring case ("Accept all cookies" too).
CONSENT_BUTTON_TEXT = re.compile(r"^\s*(accept all|allow all|i agree|accept)( cookies)?\s*$", re.IGNORECASE)

# Frames that hold a consent dialog, by their URL; other frames (ads, embeds) are never clicked in.
CONSENT_FRAME_URL = re.compile(r"consent|cmp|cookie|privacy|gdpr|truste|didomi|usercentrics|sp_message", re.IGNORECASE)

# How long to look for a consent banner once the page has loaded, and how long to let the page settle after.
CONSENT_LOOK_S = 1.0
CONSENT_SETTLE_MS = 3000


# Documents the scraper keeps as they are, by the content type the server sends: a browser downloads them
# instead of showing a page, whatever the URL looks like.
DOCUMENT_MIMETYPES = {"application/pdf": ".pdf"}

# Links never followed: files the scraper can't read. PDFs are read, by their content type.
SKIPPED_EXTENSIONS = (".zip", ".doc", ".docx", ".xls", ".xlsx")


def document_mimetype(content_type: Optional[str]) -> Optional[str]:
    """The document type `content_type` names, if the scraper saves that type as it is."""
    mimetype = (content_type or "").split(";", 1)[0].strip().lower()
    return mimetype if mimetype in DOCUMENT_MIMETYPES else None


def _is_download_error(error: Exception) -> bool:
    """A navigation that ended because the browser downloads the response instead of showing it."""
    text = str(error)
    return "Download is starting" in text or "net::ERR_ABORTED" in text


class PlaywrightEventLoopThread:
    """
    A dedicated thread with its own asyncio event loop for running playwright operations.
    This ensures all playwright operations run in the same event loop context.
    """

    def __init__(self):
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._started = threading.Event()
        self._lock = threading.Lock()

    def start(self):
        """Start the event loop thread if not already running."""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return

            self._started.clear()
            self._thread = threading.Thread(target=self._run_loop, daemon=True)
            self._thread.start()
            self._started.wait(timeout=10.0)

    def _run_loop(self):
        """Run the event loop in this thread."""
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        self._started.set()
        self._loop.run_forever()

    def run_coroutine(self, coro, timeout: float = 120.0) -> Any:
        """
        Run a coroutine in the dedicated event loop thread and wait for the result.
        This method is thread-safe and can be called from any thread.

        Args:
            coro: The coroutine to run.
            timeout: Seconds to wait for the result (default 2 minutes).
        """
        if self._loop is None or not self._thread or not self._thread.is_alive():
            self.start()

        if self._loop is None:
            raise RuntimeError("Playwright event loop failed to start")

        future: Future = Future()
        finished = threading.Event()
        result_lock = threading.Lock()
        owned_tasks: list[asyncio.Future] = []
        self._loop.call_soon_threadsafe(self._schedule_coroutine, coro, future, finished, result_lock, owned_tasks)
        try:
            return future.result(timeout=timeout)
        except TimeoutError:
            with result_lock:
                cancelled = not future.done()
                if cancelled:
                    future.cancel()
            if cancelled:
                self._loop.call_soon_threadsafe(self._cancel_owned_task, owned_tasks)
                # Wait for cooperative cancellation/finally blocks, without
                # cancelling another request or stopping the shared event loop.
                finished.wait(timeout=5.0)
            raise

    def _schedule_coroutine(self, coro, future, finished, result_lock, owned_tasks):
        # The caller may expire while this callback is still queued.
        if future.cancelled():
            if hasattr(coro, "close"):
                coro.close()
            finished.set()
            return
        try:
            task = asyncio.ensure_future(coro, loop=self._loop)
            owned_tasks.append(task)
            task.add_done_callback(lambda done: self._complete_coroutine(done, future, finished, result_lock))
        except Exception as error:
            with result_lock:
                if not future.done():
                    future.set_exception(error)
            finished.set()

    @staticmethod
    def _complete_coroutine(task, future, finished, result_lock):
        try:
            result = task.result()
            with result_lock:
                if not future.done():
                    future.set_result(result)
        except (Exception, asyncio.CancelledError) as error:
            with result_lock:
                if not future.done():
                    future.set_exception(error)
        finally:
            finished.set()

    @staticmethod
    def _cancel_owned_task(owned_tasks):
        for task in owned_tasks:
            if not task.done():
                task.cancel()

    def stop(self):
        """Stop the event loop and thread."""
        with self._lock:
            if self._loop is not None:
                self._loop.call_soon_threadsafe(self._loop.stop)
            if self._thread is not None:
                self._thread.join(timeout=5.0)
                self._thread = None
                self._loop = None


# Global event loop thread for playwright operations
_playwright_loop_thread: Optional[PlaywrightEventLoopThread] = None
_playwright_loop_lock = threading.Lock()


def get_playwright_loop_thread() -> PlaywrightEventLoopThread:
    """Get or create the global playwright event loop thread."""
    global _playwright_loop_thread
    with _playwright_loop_lock:
        if _playwright_loop_thread is None:
            _playwright_loop_thread = PlaywrightEventLoopThread()
            _playwright_loop_thread.start()
        return _playwright_loop_thread


class PlaywrightScraperAgent(Agent[PlaywrightScraperConfig]):
    # What this agent does outside the chat window, read by Forge when the app is packed.
    rustic_effects = [
        {
            "id": "opens-window",
            "where": "desktop",
            "when": {"headless": False},
            "summary": "Opens a Chrome window on this computer to read web pages.",
        },
        {
            "id": "browser-profile",
            "where": "desktop",
            "summary": "Reads web pages in its own browser on this computer, which keeps cookies between chats and "
            "accepts cookie banners for you.",
        },
        {
            "id": "browser-profile",
            "where": "hosted",
            "summary": "Reads web pages in a browser on the server that runs this chat, which keeps cookies between "
            "chats, shared with other chats on that server, and accepts cookie banners for you.",
        },
    ]

    def __init__(self):
        self._playwright: Optional[Playwright] = None
        # One persistent context (a browser on a profile folder) serves every scrape, so cookies and consent
        # choices carry over from one page to the next and from one run to the next.
        self._context: Optional[BrowserContext] = None
        self._browser_lock = asyncio.Lock()
        self._initialized = False
        self._chromium_installed = False
        self._channel: Optional[str] = self.config.browser_channel or None
        self._sandbox_off = False
        self._profile_suffix: Optional[str] = None
        self._profile_dir: Optional[str] = None
        self._user_agent: Optional[str] = None
        self._browser_version: Optional[str] = None
        self._active_ops: int = 0
        self._idle_cleanup_task: Optional[asyncio.Task] = None
        self._loop_thread = get_playwright_loop_thread()

    def _run_in_playwright_loop(self, coro):
        """Run a coroutine in the playwright event loop thread."""
        return self._loop_thread.run_coroutine(coro)

    async def _ensure_context(self, force: bool = False) -> BrowserContext:
        """Ensure the persistent browser context is launched and open."""
        async with self._browser_lock:
            if force or not self._initialized or self._context is None:
                await self._initialize_context()
            assert self._context is not None
            return self._context

    def _forget_context(self, context: BrowserContext) -> None:
        # The browser closed or crashed: the next scrape launches it again.
        if self._context is context:
            self._context = None
            self._initialized = False

    async def _initialize_context(self):
        """Launch (or relaunch) the browser on its persistent profile."""
        try:
            await self._close_owned()
            self._playwright = await async_playwright().start()
            context = await self._launch_with_fallbacks()
            if self.config.headless and self._user_agent is None:
                # Headless Chrome names itself "HeadlessChrome"; relaunch with the browser's own user agent
                # without that marker, true to its version, platform and engine.
                probe = context.pages[0] if context.pages else await context.new_page()
                user_agent = await probe.evaluate("navigator.userAgent")
                self._user_agent = unheadless_user_agent(user_agent)
                if self._user_agent != user_agent:
                    await context.close()
                    context = await self._launch_with_fallbacks()
            if context.browser is not None:
                self._browser_version = context.browser.version
            context.on("close", self._forget_context)
            self._context = context
            self._initialized = True
            mode = "headless" if self.config.headless else "headed"
            sandbox = ", browser sandbox off" if self._sandbox_off else ""
            self.logger.info(
                f"Browser initialized ({self._channel or 'chromium'}, {mode}{sandbox}, profile {self._profile_dir})"
            )
        except Exception as e:
            self.logger.error(f"Failed to initialize browser: {e}")
            raise

    async def _launch_with_fallbacks(self) -> BrowserContext:
        """
        Launch the persistent context, falling back to the bundled Chromium when the configured channel can't be
        launched, and to a profile private to this agent when the shared one is open in another browser.

        When Chrome's sandbox can't start, the browser starts without it, and says so. That is matched first: the
        channel fallback takes any error while a channel is set, and Chromium would fail the same way.
        """
        assert self._playwright is not None
        while True:
            self._profile_dir = resolve_profile_dir(self.config.user_data_dir, self._channel, self._profile_suffix)
            if self._channel is None:
                self._install_chromium()
            try:
                return await self._playwright.chromium.launch_persistent_context(
                    self._profile_dir, **self._launch_kwargs()
                )
            except PlaywrightError as e:
                if any(marker in str(e) for marker in _NO_SANDBOX) and not self._sandbox_off:
                    self.logger.warning(
                        "Chrome's sandbox can't start here (no usable sandbox); starting the browser without it: "
                        "browser sandbox off"
                    )
                    self._sandbox_off = True
                elif any(marker in str(e) for marker in _PROFILE_LOCKED) and not self._profile_suffix:
                    self.logger.warning(f"The browser profile {self._profile_dir} is in use; using a private profile")
                    self._profile_suffix = self.id
                elif self._channel is not None:
                    self.logger.warning(
                        f"Browser channel '{self._channel}' could not be launched ({e}); using Chromium"
                    )
                    self._channel = None
                else:
                    raise

    def _install_chromium(self):
        """Install the bundled Chromium if needed (checked once)."""
        assert self._playwright is not None
        if self._chromium_installed:
            return
        self.logger.info("Checking if Chromium is installed...")
        if not install([self._playwright.chromium]):
            raise RuntimeError("Failed to install Chromium browser")
        self.logger.info("Chromium installation check completed")
        self._chromium_installed = True

    def _launch_kwargs(self) -> Dict[str, Any]:
        # No user agent is set when headed: the browser sends its own.
        kwargs: Dict[str, Any] = {
            "headless": self.config.headless,
            "viewport": _VIEWPORT,
            # Playwright adds --no-sandbox unless this is set.
            "chromium_sandbox": not self._sandbox_off,
        }
        if self._channel:
            kwargs["channel"] = self._channel
        if self.config.headless and self._user_agent:
            kwargs["user_agent"] = self._user_agent
        return kwargs

    async def _close_owned(self):
        """Close the browser and the playwright driver this agent owns."""
        context, playwright = self._context, self._playwright
        self._context = None
        self._playwright = None
        self._initialized = False
        if context is not None:
            try:
                await context.close()
            except Exception:
                pass
        if playwright is not None:
            try:
                await playwright.stop()
            except Exception:
                pass

    async def _extract_links(self, page, base_url: str, request: WebScrapingRequest) -> List[str]:
        """Extract valid links from a page."""
        try:
            raw_links = await page.eval_on_selector_all("a[href]", "els => els.map(e => e.href)")
            seen = set()
            valid_links = []
            for link in raw_links:
                parsed = urlparse(link)
                if parsed.scheme == "mailto":
                    continue
                full_url = link if parsed.scheme and parsed.netloc else urljoin(base_url, link)
                if not request.scrape_external_links and urlparse(base_url).netloc != urlparse(full_url).netloc:
                    continue
                if full_url not in seen:
                    seen.add(full_url)
                    valid_links.append(full_url)
            return valid_links
        except Exception as e:
            self.logger.error(f"Error extracting links from {base_url}: {e}")
            return []

    async def _scrape_page(
        self,
        url: str,
        context: BrowserContext,
        request: WebScrapingRequest,
        filesystem: FileSystem,
        semaphore: asyncio.Semaphore,
    ):
        """Scrape a single page and return the MediaLink and extracted links."""
        page = None
        try:
            async with semaphore:  # Limit concurrent pages
                page = await context.new_page()
                page.set_default_timeout(30000)  # 30 seconds

                response, document = await self._open(page, url, context, request, filesystem)
                if document is not None:
                    return document

                if not response:
                    self.logger.error(f"No response received for URL: {url}")
                    return None, [], None

                if response.status >= 400:
                    error = ErrorMessage(
                        agent_type=self.get_qualified_class_name(),
                        error_type=f"HTTP_ERROR_{response.status}",
                        error_message=f"HTTP error: {response.status} for URL: {url}",
                    )
                    return None, [], error

                await self._accept_consent(page)

                # Extract content. A page can still be mid-navigation (e.g. a client-side
                # redirect firing right after "domcontentloaded") when we read it, which makes
                # page.content() raise transiently; wait for the page to settle and retry once.
                try:
                    title = await page.title()
                    content = await page.content()
                except PlaywrightError as e:
                    if "navigating and changing the content" not in str(e):
                        raise
                    await page.wait_for_load_state("load")
                    title = await page.title()
                    content = await page.content()

                # Extract links for recursive scraping
                links = await self._extract_links(page, url, request) if request.depth > 0 else []

                # Process content
                urls = urlsplit(url)
                upath = urls.path
                basename = os.path.basename(upath)
                _, filetype = os.path.splitext(basename)

                if not filetype and request.output_format == ScrapingOutputFormat.TEXT_HTML:
                    filetype = ".html"
                elif request.output_format == ScrapingOutputFormat.MARKDOWN:
                    filetype = ".md"
                elif not filetype:
                    filetype = ".txt"

                filename = uuid4().hex + filetype
                mimetype = mimetypes.guess_type(filename)[0]

                if request.output_format == ScrapingOutputFormat.MARKDOWN:
                    content = md(content, **request.transformer_options)

                # Save to filesystem. When the filesystem dependency is configured with
                # asynchronous=True (e.g. AsyncFileSystemWrapper-backed), its sync bridge
                # loop is None by design and calling the sync method raises
                # "Loop is not running" -- the async method must be awaited directly instead.
                if getattr(filesystem, "asynchronous", False):
                    await filesystem._pipe_file(f"scraped_data/{filename}", content.encode("utf-8"))
                else:
                    filesystem.pipe_file(f"scraped_data/{filename}", content.encode("utf-8"))

                metadata = self._source_metadata(url, response.url, title, request, response.headers)

                output = MediaLink(
                    url=f"scraped_data/{filename}",
                    name=filename,
                    metadata=metadata,
                    on_filesystem=True,
                    mimetype=mimetype,
                    encoding="utf-8",
                )

                return output, links, None

        except asyncio.TimeoutError:
            error = ErrorMessage(
                agent_type=self.get_qualified_class_name(),
                error_type="TIMEOUT_ERROR",
                error_message=f"Timeout while scraping URL: {url}",
            )
            return None, [], error
        except Exception as e:
            self.logger.error(f"Error scraping {url}: {e}")
            error = ErrorMessage(
                agent_type=self.get_qualified_class_name(),
                error_type="SCRAPE_ERROR",
                error_message=f"Error scraping URL {url}: {str(e)}",
            )
            return None, [], error
        finally:
            if page:
                try:
                    await page.close()
                except Exception:
                    pass

    async def _accept_consent(self, page: Page) -> None:
        """
        Accept a cookie consent banner covering the page, in the page or its consent iframe: the accept button of a
        common consent manager, or a button reading "Accept all", "Allow all", "I agree" or "Accept". The choice is
        kept in the profile, so a site asks once. A banner that isn't recognised is left alone, and nothing here ever
        fails the page.
        """
        try:
            try:
                # Consent managers usually show their banner once the page's scripts have loaded.
                await page.wait_for_load_state("load", timeout=5000)
            except PlaywrightError:
                pass
            loop = asyncio.get_running_loop()
            deadline = loop.time() + CONSENT_LOOK_S
            while True:
                if await self._click_consent(page):
                    try:
                        await page.wait_for_load_state("networkidle", timeout=CONSENT_SETTLE_MS)
                    except PlaywrightError:
                        pass
                    return
                if loop.time() >= deadline:
                    return
                await asyncio.sleep(0.25)
        except Exception as e:
            self.logger.debug(f"Consent banner step skipped for {page.url}: {e}")

    async def _click_consent(self, page: Page) -> bool:
        """Click a visible consent accept button in the page or a consent iframe; True when one was clicked."""
        frames: List[Frame] = [page.main_frame] + [
            frame
            for frame in page.frames
            if frame is not page.main_frame
            and (CONSENT_FRAME_URL.search(frame.url) or CONSENT_FRAME_URL.search(frame.name))
        ]
        for frame in frames:
            button = (
                frame.locator(_CONSENT_ACCEPT_CSS)
                .or_(frame.get_by_role("button", name=CONSENT_BUTTON_TEXT))
                .filter(visible=True)
                .first
            )
            try:
                if await button.count():
                    await button.click(timeout=2000)
                    self.logger.debug(f"Accepted a consent banner on {page.url}")
                    return True
            except PlaywrightError:
                continue
        return False

    async def _open(self, page, url: str, context: BrowserContext, request: WebScrapingRequest, filesystem: FileSystem):
        """
        Navigate `page` to `url`. Returns `(response, None)`, or `(None, result)` when the URL serves a document the
        scraper keeps (a PDF), whatever the URL looks like.
        """
        try:
            response = await page.goto(url, wait_until="domcontentloaded")
        except PlaywrightError as e:
            if not _is_download_error(e):
                raise
            # The browser downloads what it can't show, such as a PDF: fetch it as a document.
            document = await self._fetch_document(url, context, request, filesystem)
            if document is None:
                raise
            return None, document
        if response and response.status < 400 and document_mimetype(response.headers.get("content-type")):
            # A browser with a PDF viewer shows the document as a page: save the document instead.
            document = await self._fetch_document(url, context, request, filesystem)
            if document is not None:
                return None, document
        return response, None

    @staticmethod
    def _source_metadata(url: str, response_url: str, title: str, request: WebScrapingRequest, headers) -> dict:
        hostname = urlparse(response_url).hostname
        now = str(datetime.now(timezone.utc))
        return {
            "scraped_url": url,
            "title": title,
            "request_id": request.id,
            "source_system": f"internet:{hostname}" if hostname else "internet",
            "was_derived_from": response_url,
            "was_generated_by": "playwright_scraper_agent",
            "description": f"Web page scraped from {url}",
            "tags": ["web", "scraped", hostname] if hostname else ["web", "scraped"],
            "was_retrieved_at": now,
            "created_at": headers.get("last-modified", now),
            "source_etag": headers.get("etag", ""),
            "source_uri": response_url,
        }

    async def _fetch_document(
        self,
        url: str,
        context: BrowserContext,
        request: WebScrapingRequest,
        filesystem: FileSystem,
    ):
        """
        Fetch `url` outside the page and save it as it is when its content type is a document the scraper keeps
        (a PDF). Returns the `_scrape_page` result, or None when the response is not such a document.
        """
        response = await context.request.get(url, timeout=30000)
        if response.status >= 400:
            error = ErrorMessage(
                agent_type=self.get_qualified_class_name(),
                error_type=f"HTTP_ERROR_{response.status}",
                error_message=f"HTTP error: {response.status} for URL: {url}",
            )
            return None, [], error
        mimetype = document_mimetype(response.headers.get("content-type"))
        if mimetype is None:
            return None
        limit = self.config.max_document_bytes
        declared = response.headers.get("content-length", "")
        body = None if declared.isdigit() and int(declared) > limit else await response.body()
        if body is not None and not body:
            error = ErrorMessage(
                agent_type=self.get_qualified_class_name(),
                error_type="EMPTY_DOCUMENT",
                error_message=f"Empty document at URL: {url}",
            )
            return None, [], error
        if body is None or len(body) > limit:
            error = ErrorMessage(
                agent_type=self.get_qualified_class_name(),
                error_type="DOCUMENT_TOO_LARGE",
                error_message=f"Document over {limit} bytes at URL: {url}",
            )
            return None, [], error

        filename = uuid4().hex + DOCUMENT_MIMETYPES[mimetype]
        if getattr(filesystem, "asynchronous", False):
            await filesystem._pipe_file(f"scraped_data/{filename}", body)
        else:
            filesystem.pipe_file(f"scraped_data/{filename}", body)

        title = os.path.basename(urlsplit(response.url).path) or url
        metadata = self._source_metadata(url, response.url, title, request, response.headers)
        metadata["description"] = f"Document downloaded from {url}"
        output = MediaLink(
            url=f"scraped_data/{filename}",
            name=filename,
            metadata=metadata,
            on_filesystem=True,
            mimetype=mimetype,
        )
        return output, [], None

    async def _scrape_url_with_depth(
        self,
        url: str,
        depth: int,
        context: BrowserContext,
        request: WebScrapingRequest,
        filesystem: FileSystem,
        semaphore: asyncio.Semaphore,
        scraped_docs: List[MediaLink],
        errors: List[ErrorMessage],
        visited: Optional[Set[str]] = None,
    ):
        """Scrape a URL and recursively scrape its links up to the specified depth."""
        # Request-local accounting prevents concurrent crawls from resetting or
        # borrowing each other's visited URLs and page budget.
        if visited is None:
            visited = set()
        if (
            url in visited
            or url.endswith(SKIPPED_EXTENSIONS)
            or (request.max_pages is not None and len(visited) >= request.max_pages)
        ):
            return
        visited.add(url)

        # Scrape the page
        result, links, error = await self._scrape_page(url, context, request, filesystem, semaphore)
        if error:
            errors.append(error)
        if result:
            scraped_docs.append(result)

            # Recursively scrape links if depth > 0
            if depth > 0 and links:
                # Select eligible links before applying the remaining page budget.
                # Create only one batch of coroutines at a time.
                candidates = iter(dict.fromkeys(links))
                while request.max_pages is None or len(visited) < request.max_pages:
                    remaining = (
                        request.max_pages - len(visited)
                        if request.max_pages is not None
                        else self.config.parallel_pages
                    )
                    batch = []
                    batch_urls = []
                    for link in candidates:
                        if link in visited or link.endswith(SKIPPED_EXTENSIONS):
                            continue
                        batch_urls.append(link)
                        batch.append(
                            self._scrape_url_with_depth(
                                link, depth - 1, context, request, filesystem, semaphore, scraped_docs, errors, visited
                            )
                        )
                        if len(batch) >= min(self.config.parallel_pages, remaining):
                            break
                    if not batch:
                        break
                    results = await asyncio.gather(*batch, return_exceptions=True)
                    for link, result in zip(batch_urls, results):
                        if isinstance(result, Exception):
                            errors.append(
                                ErrorMessage(
                                    agent_type=self.get_qualified_class_name(),
                                    error_type="SCRAPE_ENTRY_ERROR",
                                    error_message=f"Error scraping entry URL {link}: {str(result)}",
                                )
                            )

    async def _do_scrape(
        self,
        scraping_request: WebScrapingRequest,
        filesystem: FileSystem,
    ) -> tuple[List[MediaLink], List[ErrorMessage]]:
        """
        Internal async method that performs the actual scraping.
        This runs in the playwright event loop thread.
        """
        self._active_ops += 1
        try:
            context = await self._ensure_context()
            try:
                # A cheap round trip to the browser: a closed or crashed one is relaunched once.
                await context.cookies()
            except Exception as e:
                if "closed" in str(e).lower() or "transport" in str(e).lower():
                    self.logger.warning(f"Browser connection lost, re-initializing browser: {e}")
                    context = await self._ensure_context(force=True)
                else:
                    raise

            scraped_docs: List[MediaLink] = []
            errors: List[ErrorMessage] = []
            semaphore = asyncio.Semaphore(self.config.parallel_pages)
            visited: Set[str] = set()

            self.logger.debug(f"Starting scraping for request: {scraping_request.id}")

            # Create tasks for all initial URLs
            tasks = []
            for link in scraping_request.links:
                task = self._scrape_url_with_depth(
                    link.url,
                    scraping_request.depth,
                    context,
                    scraping_request,
                    filesystem,
                    semaphore,
                    scraped_docs,
                    errors,
                    visited,
                )
                tasks.append(task)

            # Execute all tasks
            results = await asyncio.gather(*tasks, return_exceptions=True)

            # Log any exceptions
            for i, result in enumerate(results):
                if isinstance(result, Exception):
                    url = scraping_request.links[i].url
                    errors.append(
                        ErrorMessage(
                            agent_type=self.get_qualified_class_name(),
                            error_type="SCRAPE_ENTRY_ERROR",
                            error_message=f"Error scraping entry URL {url}: {str(result)}",
                        )
                    )

            self.logger.debug(
                "Scraping completed for request: %s. Total unique documents scraped: %s",
                scraping_request.id,
                len(scraped_docs),
            )

            return scraped_docs, errors

        finally:
            # Balance startup, liveness check, scraping and cancellation failures.
            self._active_ops -= 1
            if self.config.browser_lifecycle == BrowserLifecycle.PER_REQUEST:
                await self._cleanup(only_idle=True)
            elif self.config.browser_lifecycle == BrowserLifecycle.IDLE_TIMEOUT and self._active_ops == 0:
                # Idle retention must not delay successful scrape results.
                previous = getattr(self, "_idle_cleanup_task", None)
                if previous is not None and not previous.done():
                    previous.cancel()
                self._idle_cleanup_task = asyncio.create_task(self._cleanup_after_idle())

    @agent.processor(
        WebScrapingRequest, depends_on=[agent.AgentDependency(dependency_key="filesystem", guild_level=True)]
    )
    def scrape(self, ctx: agent.ProcessContext[WebScrapingRequest], filesystem: FileSystem) -> None:
        """Main entry point for scraping requests."""
        scraping_request = ctx.payload

        # Run the actual scraping in the playwright event loop thread
        scraped_docs, errors = self._run_in_playwright_loop(self._do_scrape(scraping_request, filesystem))

        # Send results back through the context (must be done in calling context)
        for doc in scraped_docs:
            ctx.send(doc)

        for error in errors:
            ctx.send_error(error)

        # Get unique documents and send completion message
        unique_scraped_docs = list({doc.name: doc for doc in scraped_docs}.values())
        requested = len({link.url for link in scraping_request.links})
        ctx.send(WebScrapingCompleted(id=scraping_request.id, links=unique_scraped_docs, requested=requested))

    async def _cleanup(self, only_idle: bool = False):
        """Cleanup method to free up resources."""
        async with self._browser_lock:
            if only_idle and self._active_ops:
                return
            await self._close_owned()

    async def _cleanup_after_idle(self):
        try:
            await asyncio.sleep(self.config.browser_idle_timeout_s)
            await self._cleanup(only_idle=True)
        finally:
            if getattr(self, "_idle_cleanup_task", None) is asyncio.current_task():
                self._idle_cleanup_task = None

    async def _shutdown_browser(self):
        pending = getattr(self, "_idle_cleanup_task", None)
        if pending is not None:
            pending.cancel()
            try:
                await pending
            except asyncio.CancelledError:
                pass
            self._idle_cleanup_task = None
        await self._cleanup()

    def on_shutdown(self) -> None:
        self._run_in_playwright_loop(self._shutdown_browser())
