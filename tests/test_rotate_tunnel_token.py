"""tests/test_rotate_tunnel_token.py — "rotated" means that the new tunnel is connected.

The script took any "Registered tunnel connection" line in the log for the new
connection, also one from last week. The real script runs with a stub proot-distro.
"""
import json
import os
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
OLD_LOG = ("2026-12-20T07:52:45Z INF Starting metrics server on 127.0.0.1:{port}/metrics\n"
           "2026-12-20T07:52:46Z INF Registered tunnel connection connIndex=0 location=ams01 protocol=http2\n")


@pytest.fixture()
def ready():
    """A server that answers /ready like cloudflared, with `n` connections."""
    class Ready(BaseHTTPRequestHandler):
        n = 4

        def do_GET(self):
            body = json.dumps({"status": 200, "readyConnections": Ready.n, "connectorId": "x"}).encode()
            self.send_response(200 if Ready.n else 503)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass
    server = HTTPServer(("127.0.0.1", 0), Ready)
    threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
    Ready.port = server.server_port
    yield Ready
    server.shutdown()
    server.server_close()


@pytest.fixture()
def rotate(tmp_path, ready):
    """Run the real script. `new_log` is what the restarted cloudflared writes."""
    (tmp_path / "bin").mkdir()
    (tmp_path / "logs").mkdir()
    log = tmp_path / "logs/cloudflared.log"
    log.write_text(OLD_LOG.format(port=ready.port))      # the old one may still be shutting down
    (tmp_path / "env").write_text(f"DATA_DIR={tmp_path}/data\nCF_TUNNEL_TOKEN=old-value\nADMIN_PASSWORD=open-sesame\n")
    pd = tmp_path / "bin/proot-distro"

    def run(new_log):
        (tmp_path / "new.log").write_text(new_log)
        pd.write_text(f'#!/bin/bash\ncase "$*" in *"bash -lc"*) cat >/dev/null; exit 0 ;;\n'
                      f'  *pocket-cloudflared*) cat "{tmp_path}/new.log" ;; esac\nexec sleep 300\n')
        pd.chmod(0o755)
        env = {**{k: v for k, v in os.environ.items() if not k.startswith("POCKET_")},
               "HOME": str(tmp_path), "PATH": f"{tmp_path}/bin:{os.environ['PATH']}", "TUNNEL_WAIT_SECS": "3",
               "POCKET_ENV": str(tmp_path / "env"), "POCKET_STATE_DIR": str(tmp_path / "state"),
               "POCKET_LOG_DIR": str(tmp_path / "logs")}
        r = subprocess.run(["bash", str(REPO_ROOT / "scripts/ops/rotate-tunnel-token.sh")], env=env,
                           input="new-value\n", capture_output=True, text=True, timeout=60)
        subprocess.run(["bash", "-c", f'. "{REPO_ROOT}/scripts/lib/common.sh"; load_env; '
                        'for f in "$POCKET_STATE_DIR"/*.pid; do unsupervise "$(basename "$f" .pid)"; done'],
                       env=env, capture_output=True, timeout=30)
        r.copies = [f for f in tmp_path.rglob("*") if f.is_file() and f != tmp_path / "env" and "PASSWORD=open-sesame" in f.read_text(errors="replace")]
        assert "CF_TUNNEL_TOKEN=new-value" in (tmp_path / "env").read_text()
        assert "new-value" not in r.stdout + r.stderr
        return r
    return run


def test_an_old_line_in_the_log_is_not_the_new_tunnel(rotate):
    r = rotate("2026-12-22T07:52:45Z ERR Register tunnel error from server side\n")
    assert r.returncode != 0
    assert "not connected" in r.stderr and "rotated" not in r.stderr


def test_a_connected_tunnel_is_confirmed(rotate, ready):
    r = rotate(OLD_LOG.format(port=ready.port))
    assert r.returncode == 0, r.stderr
    assert "Cloudflare: 4" in r.stderr and "tunnel token rotated" in r.stderr
    assert r.copies == [], "a readable copy of every password"


def test_the_last_env_that_worked_is_kept_until_one_does(rotate, tmp_path):
    """A copy went to the backup folder on the card, readable, also with a backup key, and stayed."""
    for _ in range(2):
        r = rotate("2026-12-22T07:52:45Z ERR Register tunnel error from server side\n")
        assert r.copies == [tmp_path / "env.bak-tunnel"] and str(r.copies[0]) in r.stderr
        assert r.copies[0].stat().st_mode & 0o777 == 0o600 and "CF_TUNNEL_TOKEN=old-value" in r.copies[0].read_text()
        (tmp_path / "env").write_text((tmp_path / "env").read_text().replace("new-value", "wrong-value"))


def test_a_tunnel_without_connections_is_not_confirmed(rotate, ready):
    ready.n = 0
    assert rotate(OLD_LOG.format(port=ready.port)).returncode != 0
