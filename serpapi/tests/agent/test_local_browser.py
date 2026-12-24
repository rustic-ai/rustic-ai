import asyncio
import logging
import os
from unittest.mock import AsyncMock, MagicMock, patch

from playwright.async_api import Error as PlaywrightError
import pytest

from rustic_ai.serpapi.local_browser import (
    BrowserOptions,
    LocalBrowser,
    ProfileInUseError,
    default_profile_root,
    legacy_profile_root,
    resolve_profile_dir,
)

LOGGER = logging.getLogger(__name__)
NO_DISPLAY = PlaywrightError("Looks like you launched a headed browser without having a XServer running")
PROFILE_LOCKED = PlaywrightError("Failed to create a ProcessSingleton for your profile directory")
CHROME_MISSING = PlaywrightError("Chromium distribution 'chrome' is not found at /opt/google/chrome/chrome")
NO_SANDBOX = PlaywrightError(
    "BrowserType.launchPersistentContext: Target page, context or browser has been closed\n"
    "[pid=4242][err] [4242:4242:FATAL:zygote_host_impl_linux.cc(128)] No usable sandbox! If you are running on "
    "Ubuntu 23.10+ or another Linux distro that has disabled unprivileged user namespaces with AppArmor, see "
    "https://chromium.googlesource.com/chromium/src/+/main/docs/security/apparmor-userns-restrictions.md."
)


def launch(browser: LocalBrowser, *errors: Exception):
    """Run the launch-with-fallbacks logic against a fake Playwright that fails with `errors` before succeeding."""
    chromium = MagicMock()
    chromium.launch_persistent_context = AsyncMock(side_effect=[*errors, "context"])
    browser._playwright = MagicMock(chromium=chromium)
    assert asyncio.run(browser._launch_with_fallbacks()) == "context"
    return chromium.launch_persistent_context.call_args_list


class TestLaunchOptions:
    def test_headless(self, tmp_path):
        kwargs = LocalBrowser(BrowserOptions(user_data_dir=str(tmp_path)), LOGGER)._launch_kwargs()
        assert kwargs["headless"] is True
        assert kwargs["viewport"] == {"width": 1366, "height": 768}
        assert kwargs["channel"] == "chrome"
        assert "--start-minimized" not in kwargs["args"]

    def test_headed_hidden(self, tmp_path):
        kwargs = LocalBrowser(BrowserOptions(headless=False), LOGGER)._launch_kwargs()
        assert kwargs["headless"] is False
        assert kwargs["no_viewport"] is True
        assert "viewport" not in kwargs
        assert "--start-minimized" in kwargs["args"]

    def test_headed_visible(self):
        kwargs = LocalBrowser(BrowserOptions(headless=False, hide_window=False), LOGGER)._launch_kwargs()
        assert "--start-minimized" not in kwargs["args"]

    def test_the_sandbox_is_on(self):
        assert LocalBrowser(BrowserOptions(), LOGGER)._launch_kwargs()["chromium_sandbox"] is True
        assert LocalBrowser(BrowserOptions(headless=False), LOGGER)._launch_kwargs()["chromium_sandbox"] is True

    def test_bundled_chromium_has_no_channel(self):
        assert "channel" not in LocalBrowser(BrowserOptions(channel=None), LOGGER)._launch_kwargs()


class TestLaunchFallbacks:
    def test_missing_display_falls_back_to_headless_when_allowed(self, tmp_path):
        browser = LocalBrowser(
            BrowserOptions(headless=False, headless_without_display=True, user_data_dir=str(tmp_path)), LOGGER
        )
        calls = launch(browser, NO_DISPLAY)

        assert browser.headless
        assert calls[1].kwargs["headless"] is True

    def test_missing_display_is_an_error_otherwise(self, tmp_path):
        browser = LocalBrowser(BrowserOptions(headless=False, user_data_dir=str(tmp_path)), LOGGER)
        with pytest.raises(PlaywrightError):
            launch(browser, NO_DISPLAY)

    def test_locked_profile_uses_private_profile_when_allowed(self, tmp_path):
        browser = LocalBrowser(BrowserOptions(private_profile_id="agent1", user_data_dir=str(tmp_path)), LOGGER)
        calls = launch(browser, PROFILE_LOCKED)

        assert calls[0].args[0] == str(tmp_path / "chrome")
        assert calls[1].args[0] == str(tmp_path / "chrome-agent1")
        assert browser.profile_dir == str(tmp_path / "chrome-agent1")

    def test_locked_profile_is_reported_otherwise(self, tmp_path):
        browser = LocalBrowser(BrowserOptions(user_data_dir=str(tmp_path)), LOGGER)
        with pytest.raises(ProfileInUseError):
            launch(browser, PROFILE_LOCKED)

    def test_missing_chrome_installs_and_uses_chromium(self, tmp_path):
        browser = LocalBrowser(BrowserOptions(user_data_dir=str(tmp_path)), LOGGER)
        with patch("rustic_ai.serpapi.local_browser.install", return_value=True) as install:
            calls = launch(browser, CHROME_MISSING)

        install.assert_called_once()
        assert "channel" not in calls[1].kwargs
        assert calls[1].args[0] == str(tmp_path / "chromium")

    def test_no_usable_sandbox_starts_without_it_and_says_so(self, tmp_path, caplog):
        browser = LocalBrowser(BrowserOptions(user_data_dir=str(tmp_path)), LOGGER)
        with caplog.at_level(logging.WARNING, logger=LOGGER.name):
            calls = launch(browser, NO_SANDBOX)

        assert calls[0].kwargs["chromium_sandbox"] is True
        assert calls[1].kwargs["chromium_sandbox"] is False
        assert browser.sandbox_off
        assert "browser sandbox off" in caplog.text

    def test_no_usable_sandbox_keeps_the_channel(self, tmp_path):
        browser = LocalBrowser(BrowserOptions(user_data_dir=str(tmp_path)), LOGGER)
        with patch("rustic_ai.serpapi.local_browser.install", return_value=True) as install:
            calls = launch(browser, NO_SANDBOX)

        install.assert_not_called()
        assert calls[1].kwargs["channel"] == "chrome"
        assert calls[1].args[0] == str(tmp_path / "chrome")

    def test_the_sandbox_is_given_up_once(self, tmp_path):
        browser = LocalBrowser(BrowserOptions(user_data_dir=str(tmp_path)), LOGGER)
        with pytest.raises(PlaywrightError, match="No usable sandbox"):
            launch(browser, NO_SANDBOX, NO_SANDBOX)

    def test_a_started_browser_reports_the_sandbox_off(self, tmp_path, caplog):
        browser = LocalBrowser(BrowserOptions(user_data_dir=str(tmp_path), channel=None), LOGGER)
        browser._user_agent = "Mozilla/5.0 Chrome/131"  # no relaunch to drop the headless marker
        context = MagicMock()
        chromium = MagicMock()
        chromium.launch_persistent_context = AsyncMock(side_effect=[NO_SANDBOX, context])
        browser._playwright = MagicMock(chromium=chromium)
        with caplog.at_level(logging.INFO, logger=LOGGER.name):
            asyncio.run(browser._ensure_context())

        assert "Local search browser started (chromium, headless, browser sandbox off)" in caplog.text

    def test_other_errors_propagate(self, tmp_path):
        browser = LocalBrowser(BrowserOptions(user_data_dir=str(tmp_path)), LOGGER)
        with pytest.raises(PlaywrightError, match="boom"):
            launch(browser, PlaywrightError("boom"))


def test_profile_dirs(tmp_path):
    assert resolve_profile_dir(str(tmp_path), "chrome") == str(tmp_path / "chrome")
    assert resolve_profile_dir(str(tmp_path), None) == str(tmp_path / "chromium")
    assert resolve_profile_dir(str(tmp_path), "chrome", "agent1") == str(tmp_path / "chrome-agent1")
    assert (tmp_path / "chrome-agent1").is_dir()


class TestDefaultProfile:
    @pytest.fixture(autouse=True)
    def home(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        return tmp_path

    @staticmethod
    def make_legacy_profile(home, marker="old"):
        profile = home / ".rustic_ai" / "local_serp" / "profile" / "chrome"
        profile.mkdir(parents=True)
        (profile / "Cookies").write_text(marker)
        return profile

    def test_default_folder(self, home):
        assert default_profile_root() == str(home / ".rustic_ai" / "rustic_assistant" / "search")
        assert legacy_profile_root() == str(home / ".rustic_ai" / "local_serp" / "profile")
        assert resolve_profile_dir(None, "chrome") == str(
            home / ".rustic_ai" / "rustic_assistant" / "search" / "chrome"
        )

    def test_old_profile_moved_once(self, home, caplog):
        self.make_legacy_profile(home)
        with caplog.at_level(logging.INFO):
            path = resolve_profile_dir(None, "chrome")

        assert (home / ".rustic_ai" / "rustic_assistant" / "search" / "chrome" / "Cookies").read_text() == "old"
        assert path == str(home / ".rustic_ai" / "rustic_assistant" / "search" / "chrome")
        assert not (home / ".rustic_ai" / "local_serp" / "profile").exists()
        assert "Moved the search browser profile" in caplog.text

        # A later old folder (say, an older version run again) is never moved over the new one.
        self.make_legacy_profile(home, marker="older")
        resolve_profile_dir(None, "chrome")
        assert (home / ".rustic_ai" / "rustic_assistant" / "search" / "chrome" / "Cookies").read_text() == "old"
        assert (home / ".rustic_ai" / "local_serp" / "profile" / "chrome" / "Cookies").read_text() == "older"

    def test_existing_new_folder_is_not_overwritten(self, home, caplog):
        self.make_legacy_profile(home)
        new = home / ".rustic_ai" / "rustic_assistant" / "search" / "chrome"
        new.mkdir(parents=True)
        (new / "Cookies").write_text("new")
        with caplog.at_level(logging.INFO):
            resolve_profile_dir(None, "chrome")

        assert (new / "Cookies").read_text() == "new"
        assert (home / ".rustic_ai" / "local_serp" / "profile" / "chrome" / "Cookies").read_text() == "old"
        assert "already exists" in caplog.text

    def test_failed_move_uses_a_new_empty_folder(self, home, caplog):
        self.make_legacy_profile(home)
        with patch("rustic_ai.serpapi.local_browser.shutil.move", side_effect=OSError("denied")):
            with caplog.at_level(logging.WARNING):
                path = resolve_profile_dir(None, "chrome")

        assert path == str(home / ".rustic_ai" / "rustic_assistant" / "search" / "chrome")
        assert list((home / ".rustic_ai" / "rustic_assistant" / "search" / "chrome").iterdir()) == []
        assert (home / ".rustic_ai" / "local_serp" / "profile" / "chrome" / "Cookies").read_text() == "old"
        assert "Could not move" in caplog.text

    def test_failed_rename_puts_the_old_profile_back(self, home):
        self.make_legacy_profile(home)
        with patch("rustic_ai.serpapi.local_browser.os.rename", side_effect=OSError("denied")):
            resolve_profile_dir(None, "chrome")

        assert (home / ".rustic_ai" / "local_serp" / "profile" / "chrome" / "Cookies").read_text() == "old"
        assert not any(p.name.startswith("search.moving") for p in (home / ".rustic_ai" / "rustic_assistant").iterdir())

    def test_no_move_when_user_data_dir_is_set(self, home, tmp_path_factory):
        self.make_legacy_profile(home)
        root = tmp_path_factory.mktemp("custom")
        assert resolve_profile_dir(str(root), "chrome") == str(root / "chrome")

        assert (home / ".rustic_ai" / "local_serp" / "profile" / "chrome" / "Cookies").read_text() == "old"
        assert not (home / ".rustic_ai" / "rustic_assistant").exists()

    def test_browser_launch_moves_the_old_profile(self, home):
        self.make_legacy_profile(home)
        calls = launch(LocalBrowser(BrowserOptions(), LOGGER))

        assert calls[0].args[0] == str(home / ".rustic_ai" / "rustic_assistant" / "search" / "chrome")
        assert (home / ".rustic_ai" / "rustic_assistant" / "search" / "chrome" / "Cookies").read_text() == "old"


class TestTabs:
    def test_tabs_asking_at_once_launch_one_browser(self):
        browser = LocalBrowser(BrowserOptions(), LOGGER)
        launches = []

        async def launch():
            launches.append(1)
            await asyncio.sleep(0.01)  # other callers arrive while the browser is starting
            return MagicMock()

        async def ask_three_times():
            with patch.object(browser, "_launch", launch):
                return await asyncio.gather(*(browser._ensure_context() for _ in range(3)))

        contexts = asyncio.run(ask_three_times())
        assert len(launches) == 1
        assert contexts[0] is contexts[1] is contexts[2]

    def test_each_named_tab_has_its_own_page_and_the_main_tab_is_kept(self):
        browser = LocalBrowser(BrowserOptions(), LOGGER)
        main = MagicMock(is_closed=MagicMock(return_value=False))
        opened = []

        async def new_page():
            page = MagicMock(is_closed=MagicMock(return_value=False))
            opened.append(page)
            return page

        context = MagicMock(pages=[main], new_page=new_page)

        async def pages():
            with patch.object(browser, "_ensure_context", AsyncMock(return_value=context)):
                return [await browser.page("google"), await browser.page("bing"), await browser.page("google")]

        google, bing, google_again = asyncio.run(pages())
        assert google is google_again and google is not bing
        assert opened == [google, bing]
        assert browser._page is main

    def test_a_hidden_window_opens_tabs_in_the_background(self):
        browser = LocalBrowser(BrowserOptions(headless=False), LOGGER)
        main = MagicMock(is_closed=MagicMock(return_value=False))
        cdp = MagicMock(send=AsyncMock(return_value={"windowId": 1}), detach=AsyncMock())
        context = MagicMock(pages=[main], new_page=AsyncMock(), new_cdp_session=AsyncMock(return_value=cdp))
        main.context = context
        tab = MagicMock()

        async def opened():
            return tab

        context.expect_page.return_value.__aenter__ = AsyncMock(side_effect=lambda: MagicMock(value=opened()))
        context.expect_page.return_value.__aexit__ = AsyncMock(return_value=False)

        with patch.object(browser, "_ensure_context", AsyncMock(return_value=context)):
            assert asyncio.run(browser.page("google")) is tab

        cdp.send.assert_awaited_with("Target.createTarget", {"url": "about:blank", "background": True})
        context.new_page.assert_not_awaited()


@pytest.mark.skipif(
    os.getenv("RUSTIC_LOCAL_SERP_LIVE") != "1", reason="set RUSTIC_LOCAL_SERP_LIVE=1 to open a real Chrome window"
)
def test_the_real_window_stays_minimized_until_shown(tmp_path):
    (tmp_path / "next.html").write_text("<p>second page</p>")
    for name in ("google", "bing", "duckduckgo"):
        (tmp_path / f"{name}.html").write_text(
            f"<p>{name}</p><button id='ok' onclick='this.remove()'>Accept</button><a id='next' href='next.html'>Next</a>"
        )

    async def window_state(browser):
        page = await browser.page()
        cdp = await page.context.new_cdp_session(page)
        try:
            return (await cdp.send("Browser.getWindowForTarget"))["bounds"]["windowState"]
        finally:
            await cdp.detach()

    async def check():
        browser = LocalBrowser(
            BrowserOptions(headless=False, user_data_dir=str(tmp_path / "profile"), navigation_timeout_s=10), LOGGER
        )
        try:
            tabs = {name: browser.tab(name) for name in ("google", "bing", "duckduckgo")}
            pages = await asyncio.gather(
                *(tab.goto((tmp_path / f"{name}.html").as_uri(), ["#ok"]) for name, tab in tabs.items())
            )
            for name, page in zip(tabs, pages):
                assert f"<p>{name}</p>" in page.html
                assert "Accept" not in page.html
            following = await asyncio.gather(*(tab.click_next("#next") for tab in tabs.values()))
            assert all("second page" in page.html for page in following)
            assert await window_state(browser) == "minimized"

            await tabs["bing"].show_window()
            await asyncio.sleep(0.5)
            assert await window_state(browser) == "normal"
            await tabs["bing"].hide_window()
            await asyncio.sleep(0.5)
            assert await window_state(browser) == "minimized"
        finally:
            await browser.close()

    asyncio.run(check())
