# Rustic AI Playwright

This module employs [Playwright](https://playwright.dev/python/docs/intro) to facilitate web scraping tasks.

## Installing

```shell
pip install rusticai-playwright
```
**Note:** It depends on [rusticai-core](https://pypi.org/project/rusticai-core/)

## Building from Source

```shell
poetry install --with dev
poetry build
```

## Browser and profile

Pages are read with the installed Google Chrome (`browser_channel`, default `chrome`); when that channel can't be launched, or `browser_channel` is `None`, the bundled Chromium is installed if needed and used instead. The browser stays headless by default (`headless: true`).

One persistent context (`launch_persistent_context`) serves every scrape, on a profile folder that keeps cookies, third-party ones included, and consent choices between pages and between runs. `user_data_dir` sets the folder, by default `~/.rustic_ai/rustic_assistant/reader`; one profile is kept in it per channel (`chrome/`, `chromium/`), since Chromium refuses a profile written by a newer Chrome. Chrome locks a profile to one running browser, so a reader whose profile is already open in another browser (another reader agent, such as Scholar's and Scout's in one process) uses a profile private to its agent id (`chrome-<agent id>/`). A closed or crashed browser is relaunched on the next scrape.

No user agent is made up. Headed, the browser sends its own; headless, it sends its own with `HeadlessChrome` replaced by `Chrome`, so the version, platform and engine stay true.

## Consent banners

Before reading a page, the reader accepts a cookie consent banner when one is shown, in the page or in a consent iframe (a frame whose URL or name names consent, a CMP, cookies or privacy): it clicks the accept button of a common consent manager (OneTrust, Cookiebot, Didomi, Quantcast, TrustArc, Usercentrics, Google's), or a button whose text is "Accept all", "Allow all", "I agree" or "Accept" (optionally followed by "cookies"), then waits up to 3 seconds for the page to settle. It looks for a banner for about a second once the page has loaded. A banner it doesn't recognise is left alone and the page is read as it is; the banner step never fails a page.

## Cancellation and idle cleanup

An outer scrape timeout cancels the coroutine owned by that request and waits for cooperative context cleanup. Other requests on the shared browser event loop continue. Idle browser retention runs as a separate cleanup task after the result returns; its delay does not consume the successful request's result timeout. Shutdown cancels pending idle cleanup and closes owned browser resources. `per_request` and `idle_timeout` close the browser; its cookies stay in the profile folder for the next launch.

## Documents

A link whose response is a PDF (by its `Content-Type`, whatever the URL looks like) is saved as the PDF itself, up to `max_document_bytes` (16 MiB by default), and sent as an `application/pdf` `MediaLink` with the same metadata as a page, including `request_id`; it is listed in `WebScrapingCompleted.links`. A larger one is reported as a `DOCUMENT_TOO_LARGE` error. Links to `.zip`, `.doc(x)` and `.xls(x)` files are still skipped.
