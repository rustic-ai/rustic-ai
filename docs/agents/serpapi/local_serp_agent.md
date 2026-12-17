# LocalSERPAgent

> **Deprecated.** Use [`WebSearchAgent`](web_search_agent.md) with the `LocalBrowserSearchResolver` for its `search` dependency. It takes the same settings and sends the same messages, and the guild can switch to SerpAPI without changing its routes. `LocalSERPAgent` keeps working; see [Changes](#changes) for the one difference in how it sends errors.

`LocalSERPAgent` searches for guilds that run on a user's own machine. It needs no SerpAPI key. Instead, it drives a real browser locally: the user's installed Google Chrome, with a persistent profile. Searches therefore come from the user's own IP address and browser, like ordinary browsing.

> **Local use only.** `LocalSERPAgent` is meant for one user running Rustic AI on their own computer. Use SerpAPI on shared or hosted infrastructure.

## Installation

```shell
pip install "rusticai-serpapi[local]"
```

The `local` extra adds `rusticai-playwright` and `beautifulsoup4`. The agent uses the installed Google Chrome. If Chrome isn't installed, the agent downloads Playwright's bundled Chromium the first time it runs.

## Usage

The messages are the same as `SERPAgent`'s, so switching agents only means changing `class_name` in the guild spec:

```json
{
  "name": "SERP Agent",
  "description": "Searches the web from the user's machine",
  "class_name": "rustic_ai.serpapi.local_agent.LocalSERPAgent",
  "properties": {"headless": false}
}
```

- **Input:** `SERPQuery(engine, query, id, num, start)`. By default every query searches Google, Bing and DuckDuckGo at once (see [Several engines](#several-engines)), and `engine` is only echoed back in the results. With `engines: null`, the agent searches only `engine`, which can be `google`, `bing` or `duckduckgo`.
- **Output:** `SERPResults`. Each result is a `MediaLink` with the same metadata keys as `SERPAgent` (`title`, `snippet`, `date`, `search_position`, `query_id`, `favicon`), plus `engine` (the first engine that returned the page), `engines` (every engine that did) and `source: "local_browser"`. A search that finds nothing returns an empty `SERPResults`.
- **Errors:** `SearchError`, sent when every engine searched failed.
- **While waiting for the user:** `SearchUpdate(id, engine, reason, wait_s)`, sent when the window comes forward for the user to solve a CAPTCHA or consent page, before the `SERPResults` or `SearchError`. `engine` is the engine's display name (`Google`, `Bing`, `DuckDuckGo`), `reason` is `captcha` or `consent`, and `wait_s` is how long the search waits. Nothing is sent in headless mode or with `captcha_wait_s: 0`, which never wait.
- **Waiting for the user:** during that wait the agent reports itself as waiting for the user (`ctx.waiting_for_user`), with the reason "Google wants to check you're not a robot. Solve it in the Chrome window to continue." for a CAPTCHA, or "Google wants you to accept its cookie choices in the Chrome window to continue." for a consent page, naming the engine. It is Working again (`ctx.done_waiting`) when the page is cleared, when the wait times out, or when the search returns.

### Errors

When a search can't be completed, `SearchError.response` is:

```json
{"status": "Error", "provider": "local_browser", "code": "captcha", "engine": "google", "reason": "captcha", "error": "google showed a captcha page", "waited": false, "headless": true}
```

`code` and `reason` hold the same value; `code` is the field every search provider sets. `waited` says whether the search waited for the user, and `headless` whether the browser ran headless, so a guild can word each case of a `captcha` or `consent` error:

| `waited` | `headless` | Case |
|---|---|---|
| `false` | `true` | A headless browser, which can't show the page to the user. This includes a headed browser that fell back to headless for want of a display. |
| `false` | `false` | A visible window with `captcha_wait_s: 0`, which never waits. |
| `true` | `false` | The window waited, and the user didn't clear the page within `captcha_wait_s`. The window is minimized again (`hide_window`). |

Both keys are in every `SearchError` this agent and the local browser provider send. One from an earlier `rusticai-serpapi` has neither.

| `code` / `reason` | Meaning |
|---|---|
| `captcha` | The engine showed a bot check. In headed mode, this also means the user didn't solve it within `captcha_wait_s`. |
| `consent` | The engine showed a consent page that couldn't be dismissed. |
| `timeout` | A page load or the whole search took too long. |
| `unsupported_engine` | The requested engine isn't `google`, `bing` or `duckduckgo`. |
| `browser_error` | The browser failed to launch or navigate. |

What to do next is up to the guild. For example, it can retry a `captcha` error with `engine: "bing"`, or pass the error back to the user.

If an engine blocks the agent after one or more pages have already loaded, the agent returns the results collected so far instead of an error.

When several engines are searched and all of them fail, `code` and `reason` are the first engine's, `error` lists every engine's failure, and `engines` maps each engine to its reason:

```json
{"status": "Error", "provider": "local_browser", "code": "captcha", "engine": "google", "reason": "captcha", "error": "No search engine completed the search (Google: ...; Bing: ...; DuckDuckGo: ...)", "engines": {"google": "captcha", "bing": "timeout", "duckduckgo": "captcha"}}
```

## Several engines

The `engines` property lists the engines every query searches, by default `["google", "bing", "duckduckgo"]`. They run at the same time, each in its own tab of the agent's one browser, so a search takes about as long as the slowest engine rather than the sum of all of them.

- **Merging.** The engines' lists are merged by reciprocal-rank fusion: a page scores `1 / (60 + rank)` on each engine that returns it. Pages several engines agree on come first, and pages at the same rank on different engines alternate in the order `engines` lists them. Each engine fetches `num` results from `start`, and the merged list keeps the first `num`.
- **Duplicates.** A page appears once. Two URLs count as the same page when they differ only in scheme, a leading `www.`, a trailing slash, the fragment, tracking parameters (`utm_*`, `gclid` and similar) or parameter order. The listing from the earliest engine in `engines` is kept, with a snippet or date it lacks taken from another engine.
- **Failures.** An engine that shows a CAPTCHA, times out or fails is left out, and the search succeeds with the others. The agent sends a `SearchError` only when every engine failed.
- **CAPTCHAs.** In headed mode the user is asked to solve a CAPTCHA only when no engine returned anything: the agent then searches the first blocked engine again and waits for the user there, sending a `SearchUpdate` as usual.

Set `engines` to one engine to always use that engine, or to `null` to use whichever engine each query names, as earlier versions did.

## Modes

The `headless` property selects one of two modes:

| | `headless: true` (default) | `headless: false` |
|---|---|---|
| Browser | Invisible headless Chrome | Real Chrome window, kept minimized (`hide_window`) |
| Google | Often returns a `captcha` error | Usually answers |
| On a CAPTCHA | Returns a `captcha` error | Brings the window forward and waits up to `captcha_wait_s` for the user to solve it, then minimizes the window again. It asks at most once per search. |
| Needs a display | No | Yes. Without one, the agent falls back to headless mode. |

Use `headless: false` when a person is at the machine and Google results matter. Use `headless: true` for unattended runs, preferably with `bing` or `duckduckgo`.

## One-time profile setup (recommended)

Open the agent's browser profile once to accept consent banners, solve a CAPTCHA and, optionally, sign in to Google. The session is saved in the profile and used in both modes.

```shell
python -m rustic_ai.serpapi.local_setup          # or: rustic-local-serp-setup
```

Close the window when you're done. Stop any running `LocalSERPAgent` first, because a profile can be open in only one browser at a time. If the agent doesn't use the default profile location or browser, pass the same values with `--user-data-dir` and `--channel`.

## Configuration

| Property | Default | Description |
|---|---|---|
| `engines` | `["google", "bing", "duckduckgo"]` | Engines every query searches at once, merged and de-duplicated (see [Several engines](#several-engines)). `null` searches only the engine the query names. |
| `headless` | `true` | `false` runs a real, minimized Chrome window (see [Modes](#modes)). |
| `hide_window` | `true` | Headed mode: keep the window minimized except while a CAPTCHA needs solving. |
| `captcha_wait_s` | `120` | Headed mode: seconds to wait for the user to solve a CAPTCHA or consent page. `0` turns waiting off. |
| `browser_channel` | `"chrome"` | Playwright browser channel. `null` uses bundled Chromium. |
| `user_data_dir` | `~/.rustic_ai/rustic_assistant/search` | Root folder of the persistent browser profile. With the default, a profile left at the old default, `~/.rustic_ai/local_serp/profile`, is moved there on first start, unless the new folder already exists. |
| `hl` / `gl` | `"en"` / `"us"` | Language and region. |
| `min_delay_s` / `max_delay_s` | `1.0` / `3.0` | Random pause between result pages. |
| `max_pages` | `5` | Maximum result pages loaded per search. |
| `navigation_timeout_s` | `30` | Timeout for each page load. |
| `search_timeout_s` | `120` | Timeout for a whole search, not counting time spent waiting for the user to solve a CAPTCHA. |
| `close_browser_after_request` | `false` | Close the browser after each search instead of keeping it open. |

## Notes

- Each agent runs one search at a time. With several engines, that search loads its engines in parallel tabs.
- Google's result links point to encrypted `/goto?url=...` redirects. The agent resolves them to the real URLs using the browser's session, and only for the results it returns.
- Bing and DuckDuckGo are paginated by clicking "Next". A large `start` therefore costs extra page loads and is limited by `max_pages`.
- If another browser already has the shared profile open, the agent uses a separate profile of its own.

## Changes

- Every query now searches Google, Bing and DuckDuckGo at once by default, and merges the results. Set `engines: null` to keep searching only the query's engine. Results carry a new `engines` metadata key, and an error from a multi-engine search carries an `engines` map.

- `SearchError` is now sent with `send_error`, as `SERPAgent` and `WebSearchAgent` send it. It reaches the guild's error topic and any route for `SearchError`. A guild that relied on it arriving on the default route needs a route for `rustic_ai.serpapi.agent.SearchError`.
- `SearchError.response` gained `provider` and `code`. The existing fields are unchanged.
- `SearchError.response` gained `waited` and `headless`, and the agent reports "Waiting for you" while the window waits for the user. The package now requires `rusticai-core` 1.5.7 or later.
- The agent closes its browser when it shuts down.
