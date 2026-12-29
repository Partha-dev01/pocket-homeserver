"""What pocket-mcp.py uses of the MCP SDK, with the standard library only, for stdin and stdout.

The SDK needs pydantic-core, which is written in Rust, and for Android there is no ready-made file of it. So on most phones
only this module is there. pocket-mcp.py takes the SDK if it is installed, and over HTTP it is still needed.

One JSON message per line (specification 2025-11-25, "Transports: stdio"). The names are those of the SDK, and so is what a
caller sees: the same list of tools, the same conversion of arguments, the same words for a mistake.
tests/test_mcp_small.py runs both side by side. A tool can have arguments of the types str, int and bool.
"""
import asyncio
import inspect
import json
import math
import os
import re
import sys
import threading

VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")
LINE = 8 << 20                  # bytes of one message. The longest that a client has a reason to send is some kilobytes
WAITING = 64                    # messages that may wait
INVALID, UNKNOWN_METHOD = -32602, -32601
TYPES = {str: "string", int: "integer", bool: "boolean"}
YES, NO = ("1", "on", "t", "true", "y", "yes"), ("0", "off", "f", "false", "n", "no")
NEEDED = inspect.Parameter.empty


class Refused(Exception):
    """An answer with a JSON-RPC error: (code, message)."""


class Wrong(Exception):
    """An argument that can't be used: (the kind of mistake, in words)."""


def ToolAnnotations(**hints):
    return {k: v for k, v in hints.items() if v is not None}


def TransportSecuritySettings(**_):
    """Only for HTTP."""


# ── Arguments ────────────────────────────────────────────────────────────────
def whole(value):
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if math.isinf(value) or math.isnan(value):
            raise Wrong("finite_number", "Input should be a finite number")
        if value != int(value):
            raise Wrong("int_from_float", "Input should be a valid integer, got a number with a fractional part")
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        if re.fullmatch(r"[+-]?[0-9]+(?:_[0-9]+)*(?:\.0+)?", text) and len(text) <= 4300:
            return int(text.partition(".")[0])
        raise Wrong("int_parsing", "Input should be a valid integer, unable to parse string as an integer")
    raise Wrong("int_type", "Input should be a valid integer")


def yes_or_no(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    if isinstance(value, str) and value.lower() in YES + NO:
        return value.lower() in YES
    if isinstance(value, (int, float, str)):
        if isinstance(value, float) and value != value // 1 or isinstance(value, int) and abs(value) >= 1 << 63:
            raise Wrong("bool_type", "Input should be a valid boolean")
        raise Wrong("bool_parsing", "Input should be a valid boolean, unable to interpret input")
    raise Wrong("bool_type", "Input should be a valid boolean")


def words(value):
    if isinstance(value, str):
        return value
    raise Wrong("string_type", "Input should be a valid string")


CHECKS = {str: words, int: whole, bool: yes_or_no}


def in_short(value):
    text = repr(value)
    return text if len(text) <= 50 else text[:25] + "..." + text[-24:]


class Function:
    """A function with its arguments: name, type and what it is without one."""
    def __init__(self, fn):
        self.fn, self.name, self.args = fn, fn.__name__, {}
        for name, p in inspect.signature(fn, eval_str=True).parameters.items():
            if p.annotation not in CHECKS or p.kind not in (p.POSITIONAL_OR_KEYWORD, p.KEYWORD_ONLY):
                raise TypeError(f"{self.name}: the argument {name} has to be str, int or bool")
            self.args[name] = (p.annotation, p.default)

    def schema(self):
        properties, needed = {}, [name for name, (_, default) in self.args.items() if default is NEEDED]
        for name, (type_, default) in self.args.items():
            properties[name] = {**({} if default is NEEDED else {"default": default}), "title": name.replace("_", " ").title(), "type": TYPES[type_]}
        return {"properties": properties, **({"required": needed} if needed else {}), "title": f"{self.name}Arguments", "type": "object"}

    def checked(self, given):
        """The arguments as the function gets them. Unknown ones are left out, as the SDK does. Raises ValueError with all that is wrong."""
        out, wrong = {}, []
        for name, (type_, default) in self.args.items():
            if name not in given:
                if default is NEEDED:
                    wrong.append((name, "missing", "Field required", given))
                else:
                    out[name] = default
                continue
            value = given[name]
            if isinstance(value, str) and type_ is not str:
                try:                                # some clients send a list or null as text
                    parsed = json.loads(value)
                    value = value if isinstance(parsed, (str, int, float)) else parsed
                except (ValueError, RecursionError):
                    pass
            try:
                out[name] = CHECKS[type_](value)
            except Wrong as e:
                wrong.append((name, *e.args, value))
        if wrong:
            raise ValueError(f"{len(wrong)} validation error{'' if len(wrong) == 1 else 's'} for {self.name}Arguments" + "".join(
                f"\n{name}\n  {said} [type={kind}, input_value={in_short(value)}, input_type={type(value).__name__}]" for name, kind, said, value in wrong))
        return out

    async def __call__(self, args):
        result = self.fn(**args)
        return await result if inspect.isawaitable(result) else result


def as_text(value):
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, indent=2, default=str)


def text_of(params, name, type_=str, default=NEEDED):
    """A field of a request. Raises Refused if it is missing or something else."""
    value = params.get(name)
    if value is None and default is not NEEDED:
        return default
    if not isinstance(value, type_):
        raise Refused(INVALID, "Invalid request parameters")
    return value


# ── The server ───────────────────────────────────────────────────────────────
class FastMCP:
    def __init__(self, name, instructions=None, **_):
        self.name, self.instructions = name, instructions
        self.tools, self.resources, self.templates, self.prompts = {}, {}, [], {}
        self.greeted, self.running, self.out = False, {}, None

    # -- what there is --
    def tool(self, annotations=None, structured_output=False):
        def add(fn):
            f = Function(fn)
            self.tools[f.name] = (f, {"name": f.name, "description": fn.__doc__ or "", "inputSchema": f.schema(), **({"annotations": annotations} if annotations else {})})
            return fn
        return add

    def resource(self, uri, mime_type="text/plain"):
        def add(fn):
            f = Function(fn)
            about = {"name": f.name, "description": fn.__doc__ or "", "mimeType": mime_type}
            if "{" in uri:
                if set(re.findall(r"{(\w+)}", uri)) != set(f.args):
                    raise ValueError(f"{uri}: its names are not those of the arguments")
                pattern = "".join(f"(?P<{part[1:-1]}>[^/]+)" if part[:1] == "{" else re.escape(part) for part in re.split(r"({\w+})", uri))
                self.templates.append((re.compile(pattern), f, mime_type, {"uriTemplate": uri, **about}))
            else:
                self.resources[uri] = (f, mime_type, {"uri": uri, **about})
            return fn
        return add

    def prompt(self, title=None):
        def add(fn):
            f = Function(fn)
            self.prompts[f.name] = (f, {"name": f.name, **({"title": title} if title else {}), "description": fn.__doc__ or "",
                                        "arguments": [{"name": n, "required": default is NEEDED} for n, (_, default) in f.args.items()]})
            return fn
        return add

    def streamable_http_app(self):
        raise RuntimeError("only the MCP SDK can serve HTTP")

    # -- what is asked --
    async def answer(self, method, params):
        if method == "initialize":
            asked = text_of(params, "protocolVersion")
            text_of(params, "capabilities", dict)
            for field in ("name", "version"):
                text_of(text_of(params, "clientInfo", dict), field)
            self.greeted = True
            return {"protocolVersion": asked if asked in VERSIONS else VERSIONS[-1],
                    "capabilities": {"experimental": {}, "prompts": {"listChanged": False}, "resources": {"subscribe": False, "listChanged": False}, "tools": {"listChanged": False}},
                    "serverInfo": {"name": self.name, "version": "1"}, **({"instructions": self.instructions} if self.instructions else {})}
        if method == "ping":
            return {}
        if not self.greeted:
            raise Refused(INVALID, "Invalid request parameters")
        if method == "tools/list":
            return {"tools": [about for _, about in self.tools.values()]}
        if method == "tools/call":
            return await self.call(text_of(params, "name"), text_of(params, "arguments", dict, {}))
        if method == "resources/list":
            return {"resources": [about for _, _, about in self.resources.values()]}
        if method == "resources/templates/list":
            return {"resourceTemplates": [about for *_, about in self.templates]}
        if method == "resources/read":
            return await self.read(text_of(params, "uri"))
        if method == "prompts/list":
            return {"prompts": [about for _, about in self.prompts.values()]}
        if method == "prompts/get":
            return await self.ask(text_of(params, "name"), text_of(params, "arguments", dict, {}))
        raise Refused(UNKNOWN_METHOD, "Method not found")

    async def call(self, name, args):
        """A mistake is an answer too, with isError, so that a model can read it and do better."""
        def said(text, wrong):
            return {"content": [] if text is None else [{"type": "text", "text": as_text(text)}], "isError": wrong}
        if name not in self.tools:
            return said(f"Unknown tool: {name}", True)
        f = self.tools[name][0]
        try:
            return said(await f(f.checked(args)), False)
        except Exception as e:                  # noqa: BLE001
            return said(f"Error executing tool {name}: {e}", True)

    async def read(self, uri):
        if uri in self.resources:
            (f, mime_type, _), given = self.resources[uri], {}
        else:
            for pattern, f, mime_type, _ in self.templates:
                if m := pattern.fullmatch(uri):
                    given = m.groupdict()
                    break
            else:
                raise Refused(0, f"Unknown resource: {uri}")
        try:
            return {"contents": [{"uri": uri, "mimeType": mime_type, "text": as_text(await f(given))}]}
        except Exception as e:                  # noqa: BLE001
            raise Refused(0, f"Error creating resource from template: {e}" if given else str(e)) from None

    async def ask(self, name, args):
        if name not in self.prompts:
            raise Refused(0, f"Unknown prompt: {name}")
        f, about = self.prompts[name]
        missing = {n for n, (_, default) in f.args.items() if default is NEEDED} - set(args)
        if missing:
            raise Refused(0, f"Missing required arguments: {missing}")
        if any(not isinstance(v, str) for v in args.values()):
            raise Refused(INVALID, "Invalid request parameters")
        return {"description": about["description"], "messages": [{"role": "user", "content": {"type": "text", "text": await f(f.checked(args))}}]}

    # -- line by line --
    def write(self, message):
        try:
            self.out.write(json.dumps({"jsonrpc": "2.0", **message}, ensure_ascii=False).encode("utf-8", "replace") + b"\n")
            self.out.flush()
        except (OSError, ValueError):           # nobody reads any more: the end of our input follows
            pass

    def not_understood(self):
        self.write({"method": "notifications/message", "params": {"level": "error", "logger": "pocket-mcp", "data": "Internal Server Error"}})

    async def handle(self, number, method, params):
        try:
            self.write({"id": number, "result": await self.answer(method, params)})
        except Refused as e:
            self.write({"id": number, "error": {"code": e.args[0], "message": e.args[1]}})
        except asyncio.CancelledError:
            self.write({"id": number, "error": {"code": 0, "message": "Request cancelled"}})
        finally:
            self.running.pop(number, None)

    def take(self, line):
        try:
            message = json.loads(line)
        except (ValueError, RecursionError):
            return self.not_understood()
        number = message.get("id") if isinstance(message, dict) else None
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0" or number is not None and (isinstance(number, bool) or not isinstance(number, (int, str))):
            return self.not_understood()
        method, params = message.get("method"), message.get("params")
        if method is None and ("result" in message or "error" in message):
            return None                         # we ask nothing, so this is no answer to us
        if not isinstance(method, str) or params is not None and not isinstance(params, dict):
            return self.not_understood()
        if number is None:
            unwanted = (params or {}).get("requestId")
            if method == "notifications/cancelled" and isinstance(unwanted, (int, str)) and unwanted in self.running:
                self.running[unwanted].cancel()
            return None
        self.running[number] = asyncio.get_running_loop().create_task(self.handle(number, method, params or {}))
        return None

    async def serve(self):
        """Requests run as tasks of one loop. A tool that is no coroutine keeps it, so such tools run one after the other, as in the SDK."""
        loop, lines = asyncio.get_running_loop(), asyncio.Queue(WAITING)

        def pass_on(line):
            asyncio.run_coroutine_threadsafe(lines.put(line), loop).result()

        def reader():
            """Plain reads: a thread that waits in a buffered one can't be left behind when the program ends."""
            rest, size, skip = [], 0, False
            try:
                while piece := os.read(0, 65536):
                    *whole_ones, last = piece.split(b"\n")
                    for part in whole_ones:
                        if not skip and size + len(part) <= LINE:
                            pass_on(b"".join([*rest, part]))
                        elif not skip:
                            pass_on(b"")
                        rest, size, skip = [], 0, False
                    if not skip:
                        rest, size = [*rest, last], size + len(last)
                        if size > LINE:         # not kept, and named once
                            pass_on(b"")
                            rest, skip = [], True
                if rest and size and not skip:
                    pass_on(b"".join(rest))
            except OSError:
                pass
            finally:
                try:
                    pass_on(None)
                except RuntimeError:            # the loop has ended before
                    pass
        threading.Thread(target=reader, daemon=True).start()
        while (line := await lines.get()) is not None:
            if line.strip() or not line:
                self.take(line)
                await asyncio.sleep(0)          # tasks are begun in the order of their lines
        for task in list(self.running.values()):
            task.cancel()
        await asyncio.gather(*self.running.values(), return_exceptions=True)

    def run(self, transport="stdio"):
        if transport != "stdio":
            raise ValueError(f"Unknown transport: {transport}")
        self.out = sys.stdout.buffer
        try:
            asyncio.run(self.serve())
        except KeyboardInterrupt:
            pass
