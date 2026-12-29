"""The three ways in which models are spoken to over HTTP. Each class turns our messages into a request and the stream of the
answer into (text, calls, keep, used):

    calls   [{id, name, arguments (text)}]
    keep    what this server wants back unchanged with the results of its calls (its own thinking, signatures), or None
    used    (tokens read, tokens written) as the server counts them, or None

Our messages are those of the OpenAI format "chat completions"; `keep` hangs on the assistant's message. What a model may do is
not decided here but in rules.py, and it is the same for all of them.
Sources, read on 2026-12-28: developers.openai.com/api/docs (chat, function-calling, reasoning, streaming-responses),
platform.claude.com/docs (messages-streaming, thinking, versioning), aistudio.google.com/docs/openai,
api-docs.deepseek.com/guides/thinking_mode, docs.grok.com/developers."""
import json
import re

import base


def cut_off():
    return base.Problem("model_failed", "The model's answer became too long and was cut off.", "Ask for less at once, or choose another model.")


def declined():
    return base.Problem("model_failed", "The model declined to answer this.", "Ask in other words, or choose another model.")


class Failed(Exception):
    """The server reports a fault in the middle of its answer: (its kind of fault). Its words are not passed on."""


# An answer has at most 8192 tokens, some 40,000 characters. More comes only from a program with a fault, and it must not fill the phone.
LONGEST, ALL, LINE = 50_000, 32 << 20, 4 << 20          # characters that are shown; bytes of all events; bytes of one


def events(r, alive):
    """The JSON of each event. `alive()` raises when it is time to stop."""
    size = 0
    while line := r.readline(LINE + 1):
        alive()
        size += len(line)
        if len(line) > LINE or size > ALL:
            raise cut_off()
        if not line.startswith(b"data:"):
            continue
        data = line[5:].strip()
        if data == b"[DONE]":
            yield None
            return
        yield json.loads(data)


def as_object(text):
    try:
        value = json.loads(text or "{}")
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


class Chat:
    """OpenAI's "chat completions", which most programs and providers speak."""
    path = "/chat/completions"

    @staticmethod
    def headers(key):
        return {"Authorization": "Bearer " + key} if key else {}

    @staticmethod
    def body(c, messages, tools, most, final):
        out = []
        for m in messages:
            keep, m = m.get("keep") or {}, {k: v for k, v in m.items() if k != "keep"}
            if keep:
                m.update(keep.get("message", {}))
                m["tool_calls"] = [{**call, **more} for call, more in zip(m.get("tool_calls", []), keep["calls"])]
            out.append(m)
        body = {"model": c.name, "messages": out, "stream": True, "max_tokens": most}
        if tools and not final:
            body["tools"] = tools
        if c.where == "provider":
            body.update(c.known.get("more", {}))
            if c.known.get("usage"):
                body["stream_options"] = {"include_usage": True}
        else:
            # Thinking aloud costs a small machine minutes. Servers that don't know this ignore it.
            body.update(temperature=0.2, chat_template_kwargs={"enable_thinking": False})
        return body

    @staticmethod
    def stream(r, text, alive):
        calls, ended, used, thought, extra = {}, False, None, {}, {}
        for msg in events(r, alive):
            if msg is None:
                ended = True
                break
            if msg.get("error"):
                raise Failed(str(msg["error"].get("code") if isinstance(msg["error"], dict) else ""))
            used = msg.get("usage") or (msg.get("x_groq") or {}).get("usage") or used
            for choice in msg.get("choices") or []:
                delta = choice.get("delta") or {}
                if isinstance(delta.get("content"), str):
                    text.add(delta["content"])
                for hidden in ("reasoning_content", "reasoning"):
                    text.hidden += len(delta[hidden]) if isinstance(delta.get(hidden), str) else 0
                if isinstance(delta.get("reasoning_content"), str):
                    thought["reasoning_content"] = thought.get("reasoning_content", "") + delta["reasoning_content"]
                if isinstance(delta.get("reasoning_details"), list):
                    thought["reasoning_details"] = thought.get("reasoning_details", []) + delta["reasoning_details"]
                for part in delta.get("tool_calls") or []:
                    at = collect(calls, part)
                    text.hidden += len(str((part.get("function") or {}).get("arguments") or ""))
                    if part.get("extra_content"):              # Gemini's signature, without which it refuses the next request
                        extra[at] = {"extra_content": part["extra_content"]}
                ended = ended or bool(choice.get("finish_reason"))
        if not ended:
            raise ConnectionError("it ended in the middle")
        order = sorted(calls)
        keep = {"message": thought, "calls": [extra.get(k, {}) for k in order]} if thought or extra else None
        return [calls[k] for k in order], keep, count(used, "prompt_tokens", "completion_tokens")

    @staticmethod
    def whole(msg, text):
        """An answer in one piece: some servers don't stream when there are tools."""
        m, calls = msg["choices"][0]["message"], {}
        text.add(m.get("content") or "")
        for i, part in enumerate(m.get("tool_calls") or []):
            collect(calls, {**part, "index": i})
        return [calls[k] for k in sorted(calls)], None, count(msg.get("usage"), "prompt_tokens", "completion_tokens")


class Messages:
    """Anthropic's Messages API."""
    path = "/messages"
    VERSION = "2026-10-21"

    @classmethod
    def headers(cls, key):
        return {"anthropic-version": cls.VERSION, **({"x-api-key": key} if key else {})}

    @staticmethod
    def body(c, messages, tools, most, final):
        out, system = [], ""

        def user(block):
            if out and out[-1]["role"] == "user":
                out[-1]["content"].append(block)
            else:
                out.append({"role": "user", "content": [block]})
        for m in messages:
            if m["role"] == "system":
                system = m["content"]
            elif m["role"] == "user":
                user({"type": "text", "text": m["content"]})
            elif m["role"] == "tool":
                user({"type": "tool_result", "tool_use_id": m["tool_call_id"], "content": m["content"]})
            else:
                blocks = m.get("keep") or ([{"type": "text", "text": m["content"]}] if m["content"] else []) + [
                    {"type": "tool_use", "id": t["id"], "name": t["function"]["name"], "input": as_object(t["function"]["arguments"])} for t in m.get("tool_calls", [])]
                blocks = [b for b in blocks if b.get("type") != "text" or b.get("text")]          # an empty text is refused
                if blocks:
                    out.append({"role": "assistant", "content": blocks})
        body = {"model": c.name, "max_tokens": most, "stream": True, "system": system, "messages": out}
        if tools:
            # They stay in the last request too: it repeats their calls. No temperature, that is an error since this version.
            body["tools"] = [{"name": t["function"]["name"], "description": t["function"]["description"], "input_schema": t["function"]["parameters"]} for t in tools]
            if final:
                body["tool_choice"] = {"type": "none"}
        return body

    @staticmethod
    def stream(r, text, alive):
        blocks, parts, stop, ended, read, written = {}, {}, None, False, 0, 0
        for e in events(r, alive):
            kind = (e or {}).get("type")
            if kind == "message_start":
                u = e["message"].get("usage") or {}
                read = sum(u.get(k) or 0 for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
            elif kind == "content_block_start":
                blocks[e["index"]], parts[e["index"]] = dict(e["content_block"]), ""
            elif kind == "content_block_delta":
                b, d = blocks[e["index"]], e["delta"]
                if d.get("type") == "text_delta":
                    b["text"] = b.get("text", "") + d["text"]
                    text.add(d["text"])
                elif d.get("type") == "input_json_delta":
                    parts[e["index"]] += d["partial_json"]
                    text.hidden += len(d["partial_json"])
                elif d.get("type") in ("thinking_delta", "signature_delta"):
                    name = d["type"].removesuffix("_delta")
                    b[name] = (b.get(name) or "") + d[name]
                    text.hidden += len(d[name]) if name == "thinking" else 0
            elif kind == "message_delta":
                stop, written = e["delta"].get("stop_reason") or stop, (e.get("usage") or {}).get("output_tokens") or written
            elif kind == "message_stop":
                ended = True
                break
            elif kind == "error":
                raise Failed(str((e.get("error") or {}).get("type")))
        if not ended:
            raise ConnectionError("it ended in the middle")
        if stop == "refusal":
            raise declined()
        calls = []
        for i, b in sorted(blocks.items()):
            if b.get("type") == "tool_use":
                b["input"] = as_object(parts[i]) if parts[i] else b.get("input") or {}
                calls.append({"id": b["id"], "name": b["name"], "arguments": parts[i] or json.dumps(b["input"])})
        if stop in ("max_tokens", "model_context_window_exceeded") and (calls or not text.raw.strip()):
            raise cut_off()                 # a call can be incomplete then, so none of them counts
        return calls, [b for _, b in sorted(blocks.items())], (read, written) if read or written else None


class Responses:
    """OpenAI's Responses API: its newer models use tools only with this one. Grok speaks it too."""
    path = "/responses"
    headers = staticmethod(Chat.headers)

    @staticmethod
    def body(c, messages, tools, most, final):
        items, system = [], ""
        for m in messages:
            if m["role"] == "system":
                system = m["content"]
            elif m["role"] == "tool":
                items.append({"type": "function_call_output", "call_id": m["tool_call_id"], "output": m["content"]})
            elif m.get("keep"):
                items += m["keep"]
            else:
                if m["content"]:
                    items.append({"role": m["role"], "content": m["content"]})
                items += [{"type": "function_call", "call_id": t["id"], **t["function"]} for t in m.get("tool_calls", [])]
        # store: they would keep the answer for later requests otherwise. What we need again comes back encrypted.
        body = {"model": c.name, "instructions": system, "input": items, "stream": True, "store": False, "include": ["reasoning.encrypted_content"], "max_output_tokens": most}
        if tools:
            body["tools"] = [{"type": "function", **t["function"], "strict": False} for t in tools]
            if final:
                body["tool_choice"] = "none"
        return body

    @staticmethod
    def stream(r, text, alive):
        items, end = {}, None
        for e in events(r, alive):
            kind = (e or {}).get("type")
            if kind in ("response.output_text.delta", "response.refusal.delta"):
                text.add(e["delta"])
            elif isinstance((e or {}).get("delta"), str):          # its thoughts in short, the arguments of a call
                text.hidden += len(e["delta"])
            elif kind == "response.output_item.done":
                items[e["output_index"]] = e["item"]
            elif kind in ("response.completed", "response.incomplete"):
                end = e["response"]
                break
            elif kind == "response.failed":
                raise Failed(str(((e.get("response") or {}).get("error") or {}).get("code")))
            elif kind == "error":
                raise Failed(str(e.get("code")))
        if end is None:
            raise ConnectionError("it ended in the middle")
        keep = [item for _, item in sorted(items.items())]
        calls = [{"id": i["call_id"], "name": i["name"], "arguments": i.get("arguments") or "{}"} for i in keep if i.get("type") == "function_call"]
        if end.get("status") == "incomplete":
            if (end.get("incomplete_details") or {}).get("reason") == "content_filter":
                raise declined()
            if calls or not text.raw.strip():
                raise cut_off()
        return calls, keep, count(end.get("usage"), "input_tokens", "output_tokens")


FORMATS = {"chat": Chat, "messages": Messages, "responses": Responses}


def count(used, read, written):
    used = used if isinstance(used, dict) else {}
    pair = tuple(v if isinstance(v, int) and v >= 0 else 0 for v in (used.get(read), used.get(written)))
    return pair if any(pair) else None


def names(data, known):
    """The models in the answer to GET /models, without those of which the list itself says that they can't use tools."""
    out = []
    for m in data.get("data") or [] if isinstance(data, dict) else []:
        if not isinstance(m, dict) or not isinstance(m.get("id"), str):
            continue
        said = m.get(known.get("list", ""))
        if isinstance(said, dict) and said.get("function_calling") is False or isinstance(said, list) and "tools" not in said:
            continue
        name = base.one_line(m["id"].removeprefix("models/") if known.get("id") == "google" else m["id"], 100)
        if name not in out:
            out.append(name)
    return out[:1000]


def collect(calls, part):
    """Pieces of a call belong together by `index`. Some servers send 0 for every call: a new id then begins a new one. Returns the place."""
    f, i = part.get("function") or {}, part.get("index")
    if not isinstance(i, int):
        i = max(calls, default=-1) + 1 if part.get("id") or f.get("name") else max(calls, default=0)
    elif i in calls and part.get("id") and calls[i]["id"] and part["id"] != calls[i]["id"] and f.get("name"):
        i = max(calls) + 1
    call = calls.setdefault(i, {"id": "", "name": "", "arguments": ""})
    call["id"] = call["id"] or str(part.get("id") or "")
    if f.get("name") and not call["name"]:
        call["name"] = str(f["name"])
    args = f.get("arguments")
    if isinstance(args, dict):
        args = json.dumps(args)
    call["arguments"] += args or ""
    return i


class Text:
    """Passes text on as it comes, without <think> parts. An answer that begins like a call that
    the server did not understand is held back until its end."""
    CALL = re.compile(r"^\s*(?:```(?:json)?\s*)?(?:<\|?tool_call|<function|\[TOOL_|\{\s*\"(?:name|function|tool)\"\s*:)")

    def __init__(self, on_text):
        self.on_text, self.raw, self.sent, self.hidden = on_text, "", 0, 0       # hidden: characters that are not shown, but cost as much

    def visible(self, done):
        out = re.sub(r"<think>.*?(</think>\s*|$)", "", self.raw, flags=re.S)
        if not done:
            # The beginning of a mark may be all that has come so far.
            cut = out.rfind("<")
            if cut >= 0 and "<think>".startswith(out[cut:]):
                out = out[:cut]
        return out.lstrip()

    def add(self, piece):
        self.raw += piece
        if len(self.raw) > LONGEST:
            raise cut_off()
        out = self.visible(False)
        if not self.sent and (not out or out[0] in "<{[`"):
            return
        if len(out) > self.sent:
            self.on_text(out[self.sent:])
            self.sent = len(out)

    def end(self):
        out = self.visible(True)
        if not self.sent and self.CALL.search(out):
            raise base.Problem("no_tools", "This model can't use tools: it writes them down as text instead of calling them.",
                               "Choose a model that supports tools (function calling). docs/ASSISTANT.md names some.")
        if len(out) > self.sent:
            self.on_text(out[self.sent:])
        return out.strip()
