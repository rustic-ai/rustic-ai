import asyncio
from concurrent.futures import Future
from datetime import datetime, timezone
from enum import StrEnum
import mimetypes
import os
import threading
from typing import Any, List, Optional, Set, TypeVar
from urllib.parse import urljoin, urlparse, urlsplit
from uuid import uuid4

from install_playwright import install
from markdownify import markdownify as md
from playwright.async_api import Browser, BrowserContext
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Playwright, async_playwright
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
    def __init__(self):
        self._playwright: Optional[Playwright] = None
        self._browser: Optional[Browser] = None
        self._browser_lock = asyncio.Lock()
        self._initialized = False
        self._chromium_installed = False
        self._active_ops: int = 0
        self._idle_cleanup_task: Optional[asyncio.Task] = None
        self._loop_thread = get_playwright_loop_thread()

    def _run_in_playwright_loop(self, coro):
        """Run a coroutine in the playwright event loop thread."""
        return self._loop_thread.run_coroutine(coro)

    async def _ensure_browser(self, force: bool = False):
        """Ensure browser is initialized and running."""
        async with self._browser_lock:
            if force or not self._initialized or self._browser is None or not self._browser.is_connected():
                await self._initialize_browser()
            return self._browser

    async def _initialize_browser(self):
        """Initialize or reinitialize the browser."""
        try:
            # Close existing browser if any
            if self._browser:
                try:
                    await self._browser.close()
                except Exception:
                    pass

            # Close existing playwright if any
            if self._playwright:
                try:
                    await self._playwright.stop()
                except Exception:
                    pass

            # Start new playwright and browser
            self._playwright = await async_playwright().start()

            # Install chromium if needed (only check once)
            if not self._chromium_installed:
                self.logger.info("Checking if Chromium is installed...")
                if install([self._playwright.chromium]):
                    self.logger.info("Chromium installation check completed")
                    self._chromium_installed = True
                else:
                    raise RuntimeError("Failed to install Chromium browser")

            # Launch browser
            self._browser = await self._playwright.chromium.launch(headless=self.config.headless)
            self._initialized = True

            self.logger.info("Browser initialized successfully")
        except Exception as e:
            self.logger.error(f"Failed to initialize browser: {e}")
            raise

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
        context = None
        try:
            browser = await self._ensure_browser()

            # Create a new context for this scraping session
            try:
                context = await browser.new_context(
                    viewport={"width": 1920, "height": 1080},
                    user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
                )
            except Exception as e:
                # Check for specific error indicating browser connection loss
                if "closed" in str(e).lower() or "transport" in str(e).lower():
                    self.logger.warning(f"Browser context creation failed, re-initializing browser: {e}")
                    browser = await self._ensure_browser(force=True)
                    context = await browser.new_context(
                        viewport={"width": 1920, "height": 1080},
                        user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
                    )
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
            try:
                if context is not None:
                    await context.close()
            finally:
                # Balance startup, context creation, scraping, close and cancellation failures.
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
        ctx.send(WebScrapingCompleted(id=scraping_request.id, links=unique_scraped_docs))

    async def _cleanup(self, only_idle: bool = False):
        """Cleanup method to free up resources."""
        async with self._browser_lock:
            if only_idle and self._active_ops:
                return
            if self._browser:
                try:
                    await self._browser.close()
                except Exception:
                    pass
            if self._playwright:
                try:
                    await self._playwright.stop()
                except Exception:
                    pass
            self._initialized = False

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
