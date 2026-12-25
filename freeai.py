"""Lets the agent loop talk to OpenAI-style Chat Completions APIs (FreeAI, Gemini).

It offers the same `messages.create(...)` call the loop already uses, so the loop
does not change. Your code is sent to whichever provider answers.
"""
import json
import time
import urllib.error
import urllib.request
from types import SimpleNamespace as NS

URL = "https://www.freeai.com/api/v1/chat/completions"
DEFAULT_MODEL = "auto/coding:free"
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
GEMINI_DEFAULT_MODEL = "gemini-flash-latest"  # alias; pass --model if Google rejects it


def _post(url, headers, body):
    request = urllib.request.Request(url, data=json.dumps(body).encode(), headers=headers)
    for attempt in range(6):
        try:
            with urllib.request.urlopen(request, timeout=300) as response:
                return json.load(response)
        except urllib.error.HTTPError as error:
            if error.code not in (429, 500, 502, 503, 504) or attempt == 5:
                detail = error.read().decode(errors="replace")[:500]
                raise SystemExit(f"HTTP {error.code} from {url}: {detail}")
        except (urllib.error.URLError, TimeoutError) as error:
            if attempt == 5:
                raise SystemExit(f"Could not reach {url}: {error}")
        delay = min(60, 5 * 2 ** attempt)
        print(f"  (provider busy or unreachable; retrying in {delay}s)", flush=True)
        time.sleep(delay)


SKIP_SIGNATURE = {"google": {"thought_signature": "skip_thought_signature_validator"}}


def to_chat(system, messages, signatures=False):
    """Convert the loop's history to Chat Completions messages.

    With signatures=True (Gemini), the provider's thought signature is sent back with each
    tool call, or Google's documented skip value when there is none."""
    chat, names = [{"role": "system", "content": system}], {}
    for message in messages:
        content = message["content"]
        if isinstance(content, str):
            chat.append({"role": message["role"], "content": content})
        elif message["role"] == "assistant":
            text = "".join(b.text for b in content if b.type == "text")
            turn = {"role": "assistant", "content": text or None}
            calls = []
            for b in content:
                if b.type != "tool_use":
                    continue
                call = {"id": b.id, "type": "function",
                        "function": {"name": b.name, "arguments": json.dumps(b.input)}}
                extra = getattr(b, "extra_content", None) or (SKIP_SIGNATURE if signatures else None)
                if extra:
                    call["extra_content"] = extra
                calls.append(call)
            names.update({b.id: b.name for b in content if b.type == "tool_use"})
            if calls:
                turn["tool_calls"] = calls
            chat.append(turn)
        else:  # tool results: one "tool" message each
            chat.extend({"role": "tool", "tool_call_id": r["tool_use_id"],
                         "name": names.get(r["tool_use_id"], "tool"), "content": r["content"]}
                        for r in content)
    return chat


def _arguments(raw):
    """Weaker models sometimes send broken JSON; let the tool reject it instead of crashing."""
    try:
        value = json.loads(raw or "{}")
    except json.JSONDecodeError:
        value = None
    return value if isinstance(value, dict) else {"invalid_arguments": str(raw)[:200]}


def _parameters(schema, simple):
    """Some providers reject 'additionalProperties' or an empty properties object."""
    if not simple:
        return schema
    if not schema.get("properties"):
        return None
    return {k: v for k, v in schema.items() if k != "additionalProperties"}


class ChatClient:
    free = True  # no cost estimate and no Claude-only request options

    def __init__(self, api_key, url, post=_post, min_interval=0.0, simple_schema=False):
        self.api_key, self.url, self.post = api_key, url, post
        self.min_interval, self.simple_schema = min_interval, simple_schema
        self.answered_by = []  # models that actually replied
        self._last = 0.0
        self.messages = self

    def _tool(self, tool):
        function = {"name": tool["name"], "description": tool["description"]}
        parameters = _parameters(tool["input_schema"], self.simple_schema)
        if parameters is not None:
            function["parameters"] = parameters
        return {"type": "function", "function": function}

    def create(self, model, max_tokens, system, tools, messages, output_config=None, **_claude_only):
        body = {
            "model": model,
            "max_tokens": max_tokens,
            "messages": to_chat(system, messages, self.simple_schema),
            "tools": [self._tool(t) for t in tools],
        }
        if self.simple_schema and output_config:  # Gemini: less thinking is faster
            body["reasoning_effort"] = output_config["effort"]
        headers = {"Authorization": f"Bearer {self.api_key}",
                   "Content-Type": "application/json", "User-Agent": "unit-test-agent"}
        wait = self.min_interval - (time.time() - self._last)
        if wait > 0:
            time.sleep(wait)  # stay under free-tier rate limits
        reply = self.post(self.url, headers, body)
        self._last = time.time()
        if not reply.get("choices"):
            raise SystemExit(f"Unexpected reply: {json.dumps(reply)[:500]}")
        choice = reply["choices"][0]
        message = choice["message"]
        name = reply.get("model", model)
        if name not in self.answered_by:
            self.answered_by.append(name)

        content = []
        if message.get("content"):
            content.append(NS(type="text", text=message["content"]))
        for number, call in enumerate(message.get("tool_calls") or []):
            content.append(NS(type="tool_use", id=call.get("id") or f"call_{len(messages)}_{number}",
                              name=call["function"]["name"],
                              input=_arguments(call["function"].get("arguments")),
                              extra_content=call.get("extra_content")))
        stop = {"length": "max_tokens", "content_filter": "refusal"}.get(
            choice.get("finish_reason"), "end_turn")
        usage = NS(input_tokens=0, output_tokens=0,
                   cache_read_input_tokens=0, cache_creation_input_tokens=0)
        return NS(content=content, stop_reason=stop, usage=usage)


class FreeAIClient(ChatClient):
    def __init__(self, api_key, post=_post):
        super().__init__(api_key, URL, post)


class GeminiClient(ChatClient):
    def __init__(self, api_key, post=_post, min_interval=6.0):
        super().__init__(api_key, GEMINI_URL, post, min_interval, simple_schema=True)
