"""tests/test_assistant_endless.py: answers without an end, the limit of the day when the clock jumps, and a key that comes in pieces.

The server here is a bare socket, so that exactly these bytes come. The engine's own code runs, in a process of its own."""
import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

ENGINE = Path(__file__).resolve().parents[1] / "scripts/assistant"


@pytest.fixture
def run(tmp_path):
    def run(code, *args):
        r = subprocess.run([sys.executable, "-c", code, *map(str, args)], cwd=ENGINE, capture_output=True, text=True, timeout=60,
                           env={**os.environ, "HOME": str(tmp_path), "DATA_DIR": str(tmp_path / "data"), "ASSISTANT_HOME": str(tmp_path / "a"), "PYTHONDONTWRITEBYTECODE": "1"})
        assert r.returncode == 0, r.stderr
        return r.stdout
    return run


PIECES = {"one line": (b"text/event-stream", b"x" * 10_000, 0.01), "a drop now and then": (b"text/event-stream", b"x", 0.3), "a drop of JSON": (b"application/json", b" ", 0.3),
          "remarks": (b"text/event-stream", b": still here\n\n", 0.1), "words": (b"text/event-stream", b'data: {"choices":[{"delta":{"content":"word "}}]}\n\n', 0.01)}


@pytest.fixture
def endless():
    """serve(kind, close) -> address. It sends until the other end is gone, 30 seconds at the most."""
    open_ = []

    def serve(kind, close):
        s = socket.create_server(("127.0.0.1", 0))
        open_.append(s)
        head, piece, pause = PIECES[kind]

        def talk():
            c, _ = s.accept()
            try:
                c.recv(65536)
                c.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: " + head + (b"\r\nConnection: close" if close else b"\r\nContent-Length: 9000000000") + b"\r\n\r\n" + (b"data: " if kind == "one line" else b""))
                end = time.time() + 30
                while time.time() < end:
                    c.sendall(piece)
                    time.sleep(pause)
            except OSError:
                pass
            finally:
                c.close()
        threading.Thread(target=talk, daemon=True).start()
        return f"http://127.0.0.1:{s.getsockname()[1]}/v1"
    yield serve
    for s in open_:
        s.close()


ASK = """
import sys, threading, time, model
stopped, c = threading.Event(), model.Client(model.Choice("network", sys.argv[1], "x"))
if sys.argv[2] == "stop":
    threading.Timer(1, lambda: (stopped.set(), c.cut())).start()
began = time.monotonic()
try:
    c.names(2) if sys.argv[2] == "names" else c.chat([{"role": "user", "content": "x"}], [], lambda t: None, 2 if sys.argv[2] == "limit" else 60, stopped.is_set)
    print("an answer")
except model.Stopped:
    print("stopped", end=" ")
except model.base.Problem as e:
    print(e.text, end=" ")
print(round(time.monotonic() - began, 1))
"""


@pytest.mark.parametrize("close", [False, True], ids=["keeps the connection", "Connection: close"])
@pytest.mark.parametrize("kind", PIECES)
def test_the_time_limit_and_the_stop_hold_for_an_answer_without_an_end(run, endless, kind, close):
    """The limit was looked at after each line only. A server that sent none, or a byte now and then, went on for ever, and with
    "Connection: close" the stop button did not reach it either."""
    said, seconds = run(ASK, endless(kind, close), "limit").rsplit(None, 1)
    assert said == "The model took too long to answer." and 1.5 < float(seconds) < 4
    said, seconds = run(ASK, endless(kind, close), "stop").rsplit(None, 1)
    assert said == "stopped" and float(seconds) < 3


def test_the_list_of_models_has_a_time_limit_too(run, endless):
    said, seconds = run(ASK, endless("a drop of JSON", True), "names").rsplit(None, 1)
    assert said == "The list of models did not come (no answer)." and float(seconds) < 4


@pytest.mark.parametrize("piece,most", [('"x" * 5_000_000 + "\\n"', 5), ("""'data: {"choices":[{"delta":{"content":"word "}}]}\\n\\n'""", 1), ("""'data: {"choices":[{"delta":{"reasoning_content":"' + "x" * 100_000 + '"}}]}\\n\\n'""", 40)])
def test_an_answer_that_is_too_long_is_cut_off(run, piece, most):
    """Of 4.7 MB the panel could read nothing any more, and one line without an end filled the memory."""
    said = run("import io, formats\n"
               f"class R(io.RawIOBase):\n    n = 0; piece = ({piece}).encode(); rest = b''\n    def readable(self): return True\n"
               "    def readinto(self, b):\n        self.rest = self.rest or self.piece; n = min(len(b), len(self.rest)); b[:n] = self.rest[:n]; self.rest = self.rest[n:]; R.n += n; return n\n"
               "seen = []\ntry:\n    formats.Chat.stream(io.BufferedReader(R()), formats.Text(seen.append), lambda: None)\n"
               "except formats.base.Problem as e:\n    print(e.text, R.n // 1_000_000, len(''.join(seen)))")
    text, came, shown = said.rsplit(None, 2)
    assert "too long and was cut off" in text and int(came) <= most and int(shown) <= 50_000


METER = """
import sys, time, model
real, day = time.strftime, ["2026-12-29"]
time.strftime = lambda f, *a: day[0] if f == "%Y-%m-%d" and not a else real(f, *a)
c = model.Choice("provider", "https://127.0.0.1:9", "x", "k" * 20, "other", 5000, True)
def spend():
    n = 0
    try:
        while True:
            model.Meter.end(model.Meter.begin(c, 1000), 1000)
            n += 1000
    except model.base.Problem:
        return n
"""


def test_a_clock_that_jumps_gives_no_day_twice(run):
    """After a boot a phone can think that it is 1970 until it has asked somebody. Then the day began at nought again."""
    assert run(METER + "print(spend(), spend())\nday[0] = '1970-01-01'\nspend()\nday[0] = '2026-12-29'\nprint(spend())\nday[0] = '2026-12-30'\nprint(spend())").split() == ["5000", "0", "0", "5000"]
    out = run(METER + "day[0] = '2026-12-31'\nmodel.Meter.end(model.Meter.begin(c, 4900), 4900)\nday[0] = '1971-01-01'\n"
              "try: model.Client(c).chat([{'role': 'user', 'content': 'x'}], [], lambda t: None, 5, lambda: False)\nexcept model.base.Problem as e: print(e.code)\n"
              "print(model.Meter.today()['tokens'])\nday[0] = '2026-12-31'\nprint(model.Meter.today()['tokens'])")
    assert out.split() == ["model_unreachable", "0", "4900"], "what never went out costs nothing"


def test_a_request_across_midnight_belongs_to_the_day_on_which_it_began(run):
    out = run(METER + "b = model.Meter.begin(c, 1000, 500)\nday[0] = '2026-12-30'\nmodel.Meter.end(b, 1200)\nprint(model.Meter.today()['tokens'])\nday[0] = '2026-12-29'\nprint(model.Meter.today()['tokens'], model.Meter._of(day[0])[1]['held'])")
    assert out.split() == ["0", "1200", "0"]


def test_a_damaged_count_does_not_begin_the_day_again(run, tmp_path):
    """Nobody knows how much was used, so with a limit nothing more goes out until midnight. Without a file nothing was ever used."""
    folder = tmp_path / "a"
    folder.mkdir()
    full = '{"days": {"2026-12-28": {"tokens": 70, "requests": 1, "held": 0}, "2026-12-29": %s}}'
    for strange in ("", "[]", '{"days": {"2026-12-29": {"tok', '{"days": 5}', '{"days": null}', full % "[1]", full % '{"tokens": "4900", "requests": 1, "held": 0}', full % '{"tokens": 1, "requests": 1, "held": -5}', full % "{}"):
        (folder / "usage.json").write_text(strange)
        assert run(METER + "print(spend(), model.Meter.today()['lost'])\nday[0] = '2026-12-30'\nprint(spend(), model.Meter.today()['lost'])\nday[0] = '2026-12-29'\nprint(spend())").split() == ["0", "True", "5000", "False", "0"], strange
        (folder / "usage.json").write_text(strange)
        assert run(METER + "c.limit = None\nmodel.Meter.end(model.Meter.begin(c, 10), 7)\nc.limit = 5000\nprint(model.Meter.today()['tokens'], spend())").split()[1] == "0", strange
    (folder / "usage.json").write_text(full % '{"tokens": 4000, "requests": 1, "held": 0}')
    assert run(METER + "print(spend())").split() == ["1000"]
    (folder / "usage.json").unlink()
    assert run(METER + "print(spend())").split() == ["5000"]


def test_only_the_last_days_are_kept(run, tmp_path):
    folder = tmp_path / "a"
    run(METER + "for n in range(200):\n    day[0] = f'2027-{n}'\n    model.Meter.end(model.Meter.begin(c, 10), 10)")
    days = json.loads((folder / "usage.json").read_text())["days"]
    assert len(days) == 60 and "2027-199" in days


def test_thoughts_count_when_an_answer_is_stopped(run):
    """The company counts what the model has thought until then."""
    out = run("import formats, json\nt = formats.Text(lambda x: None)\n"
              "lines = [json.dumps({'type': 'message_start', 'message': {}}), json.dumps({'type': 'content_block_start', 'index': 0, 'content_block': {'type': 'thinking', 'thinking': ''}})] + "
              "[json.dumps({'type': 'content_block_delta', 'index': 0, 'delta': {'type': 'thinking_delta', 'thinking': 'x' * 300}})] * 100\n"
              "import io\ntry: formats.Messages.stream(io.BytesIO(''.join('data: ' + l + '\\n\\n' for l in lines).encode()), t, lambda: None)\nexcept ConnectionError: print(t.hidden)\n"
              "t = formats.Text(lambda x: None)\ntry: formats.Responses.stream(io.BytesIO(b'data: {\"type\":\"response.function_call_arguments.delta\",\"delta\":\"12345\"}\\n\\n'), t, lambda: None)\nexcept ConnectionError: print(t.hidden)")
    assert out.split() == ["30000", "5"]


def test_only_the_networks_of_a_home_count_as_home(run):
    """198.18/15 is what programs for a VPN give to every name on the internet, and Python calls it private."""
    out = run("import model\nclass S:\n    def __init__(s, a): s.a = a\n    def getpeername(s): return (s.a, 1)\n    def getsockname(s): return ('192.168.1.5', 2)\n"
              "for a in ('10.1.2.3', '172.16.0.9', '172.31.255.1', '192.168.1.20', '100.64.1.1', '100.127.0.1', '127.0.0.1', '169.254.3.4', 'fd00::5', 'fe80::1%wlan0', '::ffff:192.168.1.20', '|', "
              "'198.18.0.5', '198.19.9.9', '203.0.113.9', '192.0.2.1', '240.0.0.9', '172.32.0.1', '100.128.0.1', '93.184.215.14', '2001:4860::8', '::ffff:93.184.215.14', '0.0.0.0'):\n"
              "    print('|' if a == '|' else int(model.at_home(S(a))), end='')")
    assert out == "1" * 11 + "|" + "0" * 11


def test_a_key_that_comes_in_pieces_is_masked(run):
    out = run("import base\nkey = 'sk-test-0123456789abcdefsk-tes'\nbase.hide(key)\nbase.hide('k3y-Home9')\n"
              "for size in (1, 2, 3, 7, 100):\n    got = []\n    p = base.Pieces(got.append)\n    text = f'it is {key}, or sk-test-01 or k3y-Home9 or k3y-Home99, sk-te'\n"
              "    for i in range(0, len(text), size): p.add(text[i:i + size])\n    assert key not in ''.join(got); p.end(); print(''.join(got))\n"
              "    assert size > 1 or len(got) > 20, 'it still comes in pieces'")
    assert set(out.splitlines()) == {"it is <hidden>, or sk-test-01 or <hidden> or k3y-Home99, sk-te"}
