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

The messages are the same as [`SERPAgent`](serp_agent.md) and [`LocalSERPAgent`](local_serp_agent.md):

- **Input:** `SERPQuery(engine, query, id, num, start)`.
- **Output:** `SERPResults`, each result a `MediaLink`.
- **Errors:** `SearchError`, sent on the error transport. Its `response` comes from the provider: SerpAPI failures carry a `code` (`search_timeout`, `search_unavailable`, `search_provider_error`, `search_rejected`, `invalid_provider_response`), and local browser failures carry `engine` and `reason` (see [LocalSERPAgent errors](local_serp_agent.md#errors)).

## Providers

| Resolver | Provider | Settings |
|---|---|---|
| `rustic_ai.serpapi.search.SerpApiSearchResolver` | SerpAPI | `api_key_env`: the environment variable holding the key, `SERP_API_KEY` by default. Resolution fails when it is not set. |
| `rustic_ai.serpapi.search.LocalBrowserSearchResolver` | A real browser on the user's machine, with no API key | The [LocalSERPAgent configuration](local_serp_agent.md#configuration): `headless`, `captcha_wait_s`, `browser_channel`, `user_data_dir` and the rest. Requires the `local` extra. |

The local browser provider has the same limits as `LocalSERPAgent`: it is for one user running Rustic AI on their own computer, and each agent gets its own browser, which is closed when the resolver shuts down. Use the SerpAPI provider on shared or hosted infrastructure.

## Custom providers

A provider implements `rustic_ai.serpapi.search.SearchProvider`:

```python
from rustic_ai.core.guild.agent_ext.depends.dependency_resolver import DependencyResolver
from rustic_ai.serpapi.agent import SERPQuery, SERPResults
from rustic_ai.serpapi.search import SearchProvider, SearchProviderError


class MySearch(SearchProvider):
    def search(self, query: SERPQuery) -> SERPResults:
        ...  # raise SearchProviderError({"status": "Error", "code": "...", "error": "..."}) on failure


class MySearchResolver(DependencyResolver[SearchProvider]):
    def resolve(self, org_id: str, guild_id: str, agent_id: str) -> SearchProvider:
        return MySearch()
```
