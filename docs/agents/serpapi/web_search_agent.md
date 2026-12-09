# WebSearchAgent

`WebSearchAgent` answers search queries with whichever search provider its guild selects. The provider is a dependency, `search`, so a guild can switch between SerpAPI and a key-free local browser by changing a dependency profile, without changing the agent or its routes.

## Installation

```shell
pip install rusticai-serpapi            # SerpAPI provider
pip install "rusticai-serpapi[local]"   # adds the local browser provider
```

## Usage

```json
{
  "name": "Search Agent",
  "class_name": "rustic_ai.serpapi.search.WebSearchAgent",
  "properties": {},
  "dependency_map": {
    "search": {
      "class_name": "rustic_ai.serpapi.search.LocalBrowserSearchResolver",
      "properties": {"headless": false}
    }
  }
}
```

The `search` dependency can also come from the guild's `dependency_map`, or from a deployment's dependency profiles, which lets a launcher offer the provider as a choice.

The messages are the same as [`SERPAgent`](serp_agent.md) and [`LocalSERPAgent`](local_serp_agent.md), which are deprecated in favour of this agent. All three name their handler `search` and send errors the same way, so a guild can switch by changing `class_name` and adding the `search` dependency.

- **Input:** `SERPQuery(engine, query, id, num, start)`.
- **Output:** `SERPResults`, each result a `MediaLink`.
- **Errors:** `SearchError`, sent with `send_error`: it reaches the guild's error topic and any route for `SearchError`. Every provider sets the same fields in its `response`:

| Field | Meaning |
|---|---|
| `status` | Always `"Error"`. |
| `provider` | `serpapi` or `local_browser`. |
| `code` | Why the search failed. SerpAPI: `search_timeout`, `search_unavailable`, `search_provider_error`, `search_rejected`, `invalid_provider_response`, `unsupported_engine`. Local browser: `captcha`, `consent`, `timeout`, `unsupported_engine`, `browser_error` (see [LocalSERPAgent errors](local_serp_agent.md#errors)). |
| `error` | A human-readable message. SerpAPI errors never include the client's own message, which can contain the API key. |

The local browser provider also sets `engine` and `reason` (the same value as `code`).

- **Progress:** `SearchUpdate(id, engine, reason, wait_s)`, when the local browser's window waits for the user to solve a CAPTCHA (`reason: "captcha"`) or consent page (`"consent"`) shown by `engine` (its display name, such as `Google`), for up to `wait_s` seconds. It is sent as the wait starts, before the `SERPResults` or `SearchError`. SerpAPI never sends one.

If the `search` dependency itself cannot be created, the agent does not start: for example, `SerpApiSearchResolver` checks that its key is set.

## Providers

| Resolver | Provider | Settings |
|---|---|---|
| `rustic_ai.serpapi.search.SerpApiSearchResolver` | SerpAPI | `api_key_env`: the environment variable holding the key, `SERP_API_KEY` by default. The agent fails to start when it is not set. |
| `rustic_ai.serpapi.search.LocalBrowserSearchResolver` | A real browser on the user's machine, with no API key | The [LocalSERPAgent configuration](local_serp_agent.md#configuration): `headless`, `captcha_wait_s`, `browser_channel`, `user_data_dir` and the rest. Requires the `local` extra. |

The local browser provider has the same limits as `LocalSERPAgent`: it is for one user running Rustic AI on their own computer, and each agent gets its own browser, which is closed when the resolver shuts down. Use the SerpAPI provider on shared or hosted infrastructure.

## Custom providers

A provider implements `rustic_ai.serpapi.search.SearchProvider`:

```python
from rustic_ai.core.guild.agent_ext.depends.dependency_resolver import DependencyResolver
from rustic_ai.serpapi.agent import SERPQuery, SERPResults
from rustic_ai.serpapi.search import SearchProvider, SearchProviderError


class MySearch(SearchProvider):
    def search(self, query: SERPQuery, on_blocked=None) -> SERPResults:
        ...  # on failure: raise SearchProviderError({"status": "Error", "provider": "my_search", "code": "...", "error": "..."})


class MySearchResolver(DependencyResolver[SearchProvider]):
    def resolve(self, org_id: str, guild_id: str, agent_id: str) -> SearchProvider:
        return MySearch()
```

A provider that waits for the user calls `on_blocked(engine, reason, wait_s)` once per wait, just before it, from any thread; the agent sends it on as a `SearchUpdate`. A provider whose `search` takes only the query still works and never sends one.
