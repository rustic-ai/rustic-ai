"""The Web Reader's browser: its user agent, one persistent profile for every scrape, and consent banners."""

import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import re
import threading
from unittest.mock import AsyncMock, MagicMock, patch

from playwright.async_api import Error as PlaywrightError
import pytest

from rustic_ai.core.agents.commons.media import MediaLink
from rustic_ai.core.guild.builders import AgentBuilder
from rustic_ai.core.guild.dsl import DependencySpec
from rustic_ai.playwright.agent import (
    PlaywrightScraperAgent,
    WebScrapingRequest,
    unheadless_user_agent,
)

from rustic_ai.testing.helpers import wrap_agent_for_testing

ONETRUST_PAGE = """<html><head><title>OneTrust</title></head><body>
<p>Article intro</p>
<div id="onetrust-banner-sdk" style="position:fixed;inset:0;background:#fff">
  <p>We use cookies</p>
  <button id="onetrust-accept-btn-handler"
    onclick="document.getElementById('onetrust-banner-sdk').remove();
             document.body.insertAdjacentHTML('beforeend', '<p>Consented ' + 'article body</p>')">I Accept</button>
</div></body></html>"""

# The banner shows a moment after the page loads, as consent scripts often do. Markers checked in the saved page are
# built by concatenation, so the script's own source never contains them.
ACCEPT_ALL_PAGE = """<html><head><title>Accept all</title></head><body>
<p>Article intro</p>
<script>
setTimeout(() => {
  document.body.insertAdjacentHTML('beforeend',
    '<div id="ban' + 'ner"><p>Cookie choices</p><button>Manage</button><button id="yes">Accept all</button></div>');
  document.getElementById('yes').onclick = () => {
    document.getElementById('banner').remove();
    document.body.insertAdjacentHTML('beforeend', '<p>Consented ' + 'article body</p>');
  };
}, 300);
</script></body></html>"""

IFRAME_PAGE = """<html><head><title>Framed</title></head><body>
<p>Article intro</p>
<div id="banner"><iframe src="/consent-frame"></iframe></div>
<script>
window.addEventListener('message', (event) => {
  if (event.data === 'accepted') {
    document.getElementById('banner').remove();
    document.body.insertAdjacentHTML('beforeend', '<p>Consented ' + 'article body</p>');
  }
});
</script></body></html>"""

CONSENT_FRAME = """<html><body><button onclick="parent.postMessage('accepted', '*')">Allow all</button></body></html>"""

UNKNOWN_BANNER_PAGE = """<html><head><title>Unknown</title></head><body>
<p>Article intro</p><div id="banner"><button>Proceed as you are</button></div></body></html>"""


class Server(BaseHTTPRequestHandler):
    user_agents: list = []

    def do_GET(self):
        self.user_agents.append(self.headers.get("User-Agent", ""))
        headers = []
        if self.path == "/set":
            body = "<title>Set</title>cookie set"
            headers.append(("Set-Cookie", "reader_session=kept-42; Path=/; Max-Age=3600"))
        elif self.path == "/check":
            body = f"<title>Check</title>cookies: {self.headers.get('Cookie', 'none')}"
        elif self.path == "/onetrust":
            body = ONETRUST_PAGE
        elif self.path == "/accept-all":
            body = ACCEPT_ALL_PAGE
        elif self.path == "/framed":
            body = IFRAME_PAGE
        elif self.path == "/consent-frame":
            body = CONSENT_FRAME
        elif self.path == "/unknown":
            body = UNKNOWN_BANNER_PAGE
        else:
            body = "<title>Page</title>plain page"
        data = body.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        for name, value in headers:
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


@pytest.fixture
def server():
    Server.user_agents = []
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Server)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{httpd.server_port}"
    httpd.shutdown()
    httpd.server_close()
    thread.join(5)


def make_reader(tmp_path, **properties):
    agent, _ = wrap_agent_for_testing(
        AgentBuilder(PlaywrightScraperAgent)
        .set_id("reader")
        .set_name("Reader")
        .set_description("Web Reader")
        .set_properties(properties)
        .build_spec(),
        {
            "filesystem": DependencySpec(
                class_name="rustic_ai.core.guild.agent_ext.depends.filesystem.FileSystemResolver",
                properties={"path_base": str(tmp_path), "protocol": "file", "storage_options": {"auto_mkdir": True}},
            )
        },
    )
    fs = agent._dependency_resolvers["filesystem"].get_or_resolve(agent.get_organization(), agent.guild_id, None)
    return agent, fs


async def read(agent, fs, *urls, request_id="req"):
    request = WebScrapingRequest(id=request_id, links=[MediaLink(url=url) for url in urls])
    docs, errors = await asyncio.to_thread(agent._run_in_playwright_loop, agent._do_scrape(request, fs))
    texts = {doc.metadata["scraped_url"]: fs.cat_file(doc.url.removeprefix("file:///")).decode() for doc in docs}
    return texts, errors


def test_unheadless_user_agent_keeps_everything_but_the_marker():
    user_agent = (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
        "HeadlessChrome/131.0.0.0 Safari/537.36"
    )
    assert unheadless_user_agent(user_agent) == user_agent.replace("HeadlessChrome/", "Chrome/")


@pytest.mark.asyncio
async def test_headless_reader_sends_the_browsers_own_user_agent_without_the_headless_marker(tmp_path, server):
    agent, fs = make_reader(tmp_path)
    try:
        texts, errors = await read(agent, fs, f"{server}/plain")
        assert not errors and texts
        page_agents = [ua for ua in Server.user_agents if ua]
        assert page_agents
        version = agent._browser_version
        assert version
        major = version.split(".")[0]
        for user_agent in page_agents:
            assert "HeadlessChrome" not in user_agent
            assert re.search(rf"\bChrome/{major}\.", user_agent), (user_agent, version)
            assert "AppleWebKit/537.36" in user_agent and "Safari/537.36" in user_agent
        assert agent._user_agent == page_agents[0]
    finally:
        agent.on_shutdown()


@pytest.mark.asyncio
async def test_two_scrapes_share_one_context_and_its_cookies(tmp_path, server):
    agent, fs = make_reader(tmp_path)
    try:
        await read(agent, fs, f"{server}/set", request_id="first")
        first_context = agent._context
        texts, errors = await read(agent, fs, f"{server}/check", request_id="second")
        assert not errors
        assert agent._context is first_context
        assert "reader_session=kept-42" in texts[f"{server}/check"]
    finally:
        agent.on_shutdown()


@pytest.mark.asyncio
async def test_cookies_outlive_the_browser_in_the_profile_folder(tmp_path, server):
    """A browser closed after each request keeps its cookies in the profile folder for the next launch."""
    profile = tmp_path / "profile"
    agent, fs = make_reader(tmp_path, browser_lifecycle="per_request", user_data_dir=str(profile))
    try:
        await read(agent, fs, f"{server}/set", request_id="first")
        assert agent._context is None
        texts, _ = await read(agent, fs, f"{server}/check", request_id="second")
        assert "reader_session=kept-42" in texts[f"{server}/check"]
        assert agent._profile_dir and agent._profile_dir.startswith(str(profile))
    finally:
        agent.on_shutdown()


@pytest.mark.asyncio
async def test_default_profile_is_kept_under_the_reader_folder(tmp_path, server, reader_profile_root):
    agent, fs = make_reader(tmp_path)
    try:
        await read(agent, fs, f"{server}/plain")
        assert agent._profile_dir == str(reader_profile_root / "chrome") or agent._profile_dir == str(
            reader_profile_root / "chromium"
        )
    finally:
        agent.on_shutdown()


def test_default_profile_root_is_the_rustic_assistant_reader_folder(monkeypatch):
    import os

    from rustic_ai.playwright import agent as module

    monkeypatch.undo()  # the autouse fixture replaces it
    assert module.default_profile_root() == os.path.join(
        os.path.expanduser("~"), ".rustic_ai", "rustic_assistant", "reader"
    )


@pytest.mark.asyncio
async def test_a_channel_that_cannot_launch_falls_back_to_bundled_chromium(tmp_path, server):
    agent, fs = make_reader(tmp_path, browser_channel="no-such-channel")
    try:
        texts, errors = await read(agent, fs, f"{server}/plain")
        assert not errors and "plain page" in texts[f"{server}/plain"]
        assert agent._channel is None
        assert agent._profile_dir.endswith("chromium")
    finally:
        agent.on_shutdown()


@pytest.mark.asyncio
async def test_a_profile_in_use_by_another_reader_falls_back_to_a_private_profile(tmp_path, server):
    profile = str(tmp_path / "shared")
    first, fs = make_reader(tmp_path, user_data_dir=profile)
    second, _ = make_reader(tmp_path, user_data_dir=profile)
    second.id = "second-reader"
    try:
        await read(first, fs, f"{server}/plain")
        texts, errors = await read(second, fs, f"{server}/plain")
        assert not errors and texts
        assert first._profile_dir != second._profile_dir and second._profile_dir.endswith("-second-reader")
    finally:
        first.on_shutdown()
        second.on_shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/onetrust", "/accept-all", "/framed"])
async def test_a_consent_banner_is_accepted_before_the_page_is_read(tmp_path, server, path):
    agent, fs = make_reader(tmp_path)
    try:
        texts, errors = await read(agent, fs, f"{server}{path}")
        assert not errors
        text = texts[f"{server}{path}"]
        assert "Consented article body" in text
        assert 'id="banner"' not in text and "onetrust-banner-sdk" not in text
    finally:
        agent.on_shutdown()


@pytest.mark.asyncio
async def test_an_unrecognised_banner_is_left_and_the_page_read(tmp_path, server):
    agent, fs = make_reader(tmp_path)
    try:
        texts, errors = await read(agent, fs, f"{server}/unknown")
        assert not errors
        assert "Proceed as you are" in texts[f"{server}/unknown"]
    finally:
        agent.on_shutdown()


@pytest.mark.asyncio
async def test_a_failing_consent_step_never_fails_the_page():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock

    page = SimpleNamespace(url="https://example.test/", wait_for_load_state=AsyncMock(side_effect=RuntimeError("boom")))
    state = SimpleNamespace(logger=Mock())
    await PlaywrightScraperAgent._accept_consent(state, page)
    state.logger.debug.assert_called_once()


NO_SANDBOX = (
    "BrowserType.launchPersistentContext: Target page, context or browser has been closed\n"
    "[pid=4242][err] [4242:4242:FATAL:zygote_host_impl_linux.cc(128)] No usable sandbox! If you are running on "
    "Ubuntu 23.10+ or another Linux distro that has disabled unprivileged user namespaces with AppArmor, see "
    "https://chromium.googlesource.com/chromium/src/+/main/docs/security/apparmor-userns-restrictions.md."
)


def launch_reader(tmp_path, *errors, **properties):
    """Run the reader's launch fallbacks against a fake Playwright that fails with `errors` before succeeding."""
    agent, _ = make_reader(tmp_path, user_data_dir=str(tmp_path / "profiles"), **properties)
    chromium = MagicMock()
    chromium.launch_persistent_context = AsyncMock(side_effect=[*(PlaywrightError(e) for e in errors), "context"])
    agent._playwright = MagicMock(chromium=chromium)
    return agent, chromium.launch_persistent_context


def test_the_reader_launches_with_chromes_sandbox(tmp_path):
    agent, _ = make_reader(tmp_path)
    assert agent._launch_kwargs()["chromium_sandbox"] is True


@pytest.mark.asyncio
async def test_no_usable_sandbox_starts_without_it_before_the_channel_fallback(tmp_path):
    agent, launch = launch_reader(tmp_path, NO_SANDBOX)
    with patch.object(agent.logger, "warning") as warning, patch.object(agent, "_install_chromium") as install:
        assert await agent._launch_with_fallbacks() == "context"

    first, second = launch.call_args_list
    assert first.kwargs["chromium_sandbox"] is True and first.kwargs["channel"] == "chrome"
    # The installed Chrome is kept: the sandbox matcher runs before the channel fallback.
    assert second.kwargs["chromium_sandbox"] is False and second.kwargs["channel"] == "chrome"
    assert agent._channel == "chrome" and agent._sandbox_off
    install.assert_not_called()
    assert "browser sandbox off" in warning.call_args.args[0]


@pytest.mark.asyncio
async def test_the_sandbox_is_given_up_once_then_the_channel_falls_back(tmp_path):
    agent, launch = launch_reader(tmp_path, NO_SANDBOX, NO_SANDBOX)
    with patch.object(agent, "_install_chromium"):
        assert await agent._launch_with_fallbacks() == "context"

    kwargs = [call.kwargs for call in launch.call_args_list]
    assert [k["chromium_sandbox"] for k in kwargs] == [True, False, False]
    assert kwargs[1]["channel"] == "chrome" and "channel" not in kwargs[2]


@pytest.mark.asyncio
async def test_a_started_reader_reports_the_sandbox_off(tmp_path):
    agent, _ = make_reader(tmp_path, headless=False, user_data_dir=str(tmp_path / "profiles"))
    chromium = MagicMock()
    chromium.launch_persistent_context = AsyncMock(side_effect=[PlaywrightError(NO_SANDBOX), MagicMock(browser=None)])
    playwright = MagicMock(chromium=chromium)
    with (
        patch("rustic_ai.playwright.agent.async_playwright") as start,
        patch.object(agent.logger, "info") as info,
        patch.object(agent.logger, "warning"),
    ):
        start.return_value.start = AsyncMock(return_value=playwright)
        await agent._initialize_context()

    assert "browser sandbox off" in info.call_args.args[0]


def test_the_reader_declares_its_effects():
    effects = PlaywrightScraperAgent.rustic_effects
    assert [(e["id"], e["where"], e.get("when")) for e in effects] == [
        ("opens-window", "desktop", {"headless": False}),
        ("browser-profile", "desktop", None),
        ("browser-profile", "hosted", None),
    ]
    assert all(e["summary"].endswith(".") for e in effects)
