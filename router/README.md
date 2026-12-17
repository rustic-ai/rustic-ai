# Rustic AI Router

A scope agent that decides how an app handles each request: handle it, handle it another way, or reply that the
app can't help. It checks the maker's rules first and, when none match, asks its **router**, a dependency bound like
any other, so the way it decides can be swapped without changing the app.

## Installing

```shell
pip install rusticai-router
```
**Note:** It depends on [rusticai-core](https://pypi.org/project/rusticai-core/). An LLM router,
`rustic_ai.llm_agent.router.LLMRouterResolver`, ships in
[rusticai-llm-agent](https://pypi.org/project/rusticai-llm-agent/).

## The scope agent

`rustic_ai.router.agent.ScopeAgent` handles `ChatCompletionRequest`. It tries each route's `rules` in order
(`regex`, `keywords`, `has_attachment`, `has_link`); when none matches it asks its router, the `router` dependency,
with the text, the user's recent turns, the attachments and the routes. It takes `default_route` when the router is
unsure (below `min_confidence`), names no route, fails, times out (`timeout_seconds`, which also covers resolving it),
is still busy with a call that timed out, or isn't bound. It records the decision in the turn's session state under
`scope` and sends a `rustic_ai.router.models.RouteDecision`; the router's reason is only logged.

It keeps each user's last `history_turns` turns in its agent state. A turn's answer is the first message of that
request on `user_message_broadcast` that isn't a step, an error or the user's own: an app that sends an interim
message ("Working on it…") must mark it as a step, or the router reads it as the answer.

```yaml
id: scope
name: Request Sorter
description: Decides how the app handles each message
class_name: rustic_ai.router.agent.ScopeAgent
additional_topics: [SCOPE, user_message_broadcast]
listen_to_default_topic: false
properties:
  routes:
    - name: handle
      description: Tracking tasks — adding, listing, updating, completing and deleting them
      examples: [Add buy milk for tomorrow]
      topic: ORCHESTRATE
      rules:
        - regex: '^(add|list|show|delete|remove|complete|mark)\b'
    - name: out_of_scope
      description: Carrying out a task — sending, booking, buying, writing, researching
      reply: "…"
  default_route: handle
  min_confidence: 0.7
  history_turns: 3
  timeout_seconds: 20
```

A route has exactly one of `reply` (sent to the user) or `topic` (where the request goes). The agent refuses to start
on a properties error: a route with both or neither, a `default_route` that names no route, a duplicate route name or
a rule that doesn't compile.

The agent's name and description are shown to users, so choose ones they can read.

## Routes in the guild

The user proxy's route sends requests to the scope agent's topic. One route on the decision then acts on it:

```yaml
- agent_type: rustic_ai.core.agents.utils.user_proxy_agent.UserProxyAgent
  method_name: unwrap_and_forward_message
  message_format: rustic_ai.core.guild.agent_ext.depends.llm.models.ChatCompletionRequest
  destination: {topics: SCOPE}
  route_times: -1
- agent: {name: Request Sorter}
  message_format: rustic_ai.router.models.RouteDecision
  route_times: -1
  transformer:
    style: content_based_router
    handler: >
      ($d := $.payload;
       $d.reply
         ? {"topics": "user_message_broadcast",
            "format": "rustic_ai.core.guild.agent_ext.depends.llm.models.ChatCompletionResponse",
            "payload": {"choices": [{"message": {"content": $d.reply}}]},
            "process_status": "completed"}
         : {"topics": $d.topic, "format": $d.request_format, "payload": $d.request,
            "forward_header": {"origin_message_id": $.origin.id, "on_behalf_of": $.origin.sender}})
```

The forward is marked as made on the user proxy's behalf, so the agents behind it take the request as the user's (an
`LLMAgent`'s history names the turn after the user, not after the scope agent). The reply isn't marked: it is the
scope agent's own message.

No agent that handles the request may listen on the default topic: the user proxy also sends every message there when
the client names no topic, and the request would reach it without the scope agent. The scope agent routes requests;
it isn't a permission boundary.

## Writing a router

A router implements `rustic_ai.router.models.Router`:

```python
class Router(ABC):
    def route(self, request: RouteInput) -> RouterResult: ...
```

It is generic: what is specific to the app comes in `RouteInput` (`text`, `history`, `attachments`, `routes`).
`RouterResult` has `route`, `confidence` (0 to 1) and `reason`. Bind its resolver under `router`.

## Building from Source

```shell
poetry install --with dev
poetry build
```
