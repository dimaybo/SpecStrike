"""The Anthropic provider for our own agent loop: Messages API, user-defined tools, prompt caching.

Credentials come from the environment the way the SDK resolves them (`ANTHROPIC_API_KEY`, or an
`ant auth login` profile); the desktop app passes the key from the OS credential store instead.
"""
from __future__ import annotations

from atg.agent import AgentSettings
from atg.loop import ToolCall, Turn
from atg.tools import ToolResult, ToolSpec

MAX_TOKENS = 32_000
FALLBACK_BETA = "server-side-fallback-2026-07-01"
PRICES = {
    # model: (input, output, cache read) in USD per million tokens; a 5-minute cache write is 1.25x input
    "claude-fable-5-2": (8.00, 40.00, 0.20),
    "claude-opus-5-5": (4.00, 20.00, 0.20),
    "claude-sonnet-5-5": (2.00, 10.00, 0.10),
    "claude-haiku-5-5": (0.10, 0.50, 0.01),
}


class AnthropicError(RuntimeError):
    """The provider cannot be used as configured, e.g. a model without a known price."""


class AnthropicProvider:
    def __init__(self, client=None):
        if client is None:
            import anthropic

            client = anthropic.Anthropic()
        self.client = client

    def check(self, model: str) -> None:
        """Fail early, and for free, when the credentials or the model don't work."""
        try:
            self.client.models.retrieve(model)
        except Exception as error:  # missing credentials raise TypeError; the API raises its own errors
            raise AnthropicError(f"the Anthropic API cannot be used: {error}. Set ANTHROPIC_API_KEY to a key "
                                 "from platform.claude.com (or sign in with `ant auth login`).") from error

    def conversation(self, system: str, tools: list[ToolSpec], settings: AgentSettings) -> "AnthropicConversation":
        if settings.model not in PRICES:
            raise AnthropicError(f"no price known for {settings.model}; known: {', '.join(PRICES)}")
        return AnthropicConversation(self.client, system, tools, settings)


class AnthropicConversation:
    def __init__(self, client, system: str, tools: list[ToolSpec], settings: AgentSettings):
        self.client, self.system, self.settings = client, system, settings
        # Fixed for the whole conversation: tools and system render first, so the cached prefix holds.
        self.tools = [{"name": t.name, "description": t.description, "input_schema": t.schema,
                       "eager_input_streaming": True} for t in tools]
        self.messages: list[dict] = []

    def send(self, text: str | None, results: list[ToolResult]) -> Turn:
        content: list[dict] = [{"type": "tool_result", "tool_use_id": r.call_id, "content": r.text,
                                "is_error": r.is_error} for r in results]
        if text:
            content.append({"type": "text", "text": text})
        self.messages.append({"role": "user", "content": content})

        request = dict(
            model=self.settings.model, max_tokens=MAX_TOKENS, system=self.system, messages=self.messages,
            thinking={"type": "adaptive"}, output_config={"effort": self.settings.effort},
            cache_control={"type": "ephemeral"}, betas=[FALLBACK_BETA], fallbacks="default",
        )
        if self.tools:
            request["tools"] = self.tools
        with self.client.beta.messages.stream(**request) as stream:
            message = stream.get_final_message()

        # The whole content goes back unchanged, thinking blocks included.
        self.messages.append({"role": "assistant", "content": message.content})
        texts = [b.text for b in message.content if b.type == "text"]
        calls = [ToolCall(b.id, b.name, b.input if isinstance(b.input, dict) else {})
                 for b in message.content if b.type == "tool_use"]
        stop = {"tool_use": "tool_use", "max_tokens": "max_tokens", "refusal": "refusal"}.get(
            message.stop_reason, "end")
        return Turn(text="\n".join(texts), calls=calls, stop=stop, cost_usd=price(message.model, message.usage))


def price(model: str, usage) -> float:
    base = next((m for m in PRICES if model.startswith(m)), None)
    if base is None:
        raise AnthropicError(f"no price known for {model}")
    input_, output, cache_read = PRICES[base]
    tokens = ((usage.input_tokens or 0) * input_
              + (getattr(usage, "cache_creation_input_tokens", 0) or 0) * input_ * 1.25
              + (getattr(usage, "cache_read_input_tokens", 0) or 0) * cache_read
              + (usage.output_tokens or 0) * output)
    return tokens / 1_000_000
