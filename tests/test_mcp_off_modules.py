"""tests/test_mcp_off_modules.py — a module that is switched off is not DOWN.

The MCP server listed every service that had ever been installed.
"""
import json

import pytest

pytest.importorskip("mcp")
from test_mcp import mcpmod, supervisor  # noqa: E402


@pytest.fixture()
def mcp(tmp_path, monkeypatch):
    state, envfile = tmp_path / "state", tmp_path / "env"
    state.mkdir()
    for k, v in {"POCKET_ENV": envfile, "POCKET_STATE_DIR": state, "ENABLE_MEMOS": "false"}.items():
        monkeypatch.setenv(k, str(v))                    # ENABLE_MEMOS: an old copy in the launcher
    monkeypatch.setattr(mcpmod, "STATE", str(state))
    monkeypatch.setattr(mcpmod, "_probe", lambda p: {"name": p["name"], "code": 200, "latency_ms": 1,
                                                     "ok": True, "error": ""})
    for name in ("vaultwarden", "gatus", "memos", "my-own-thing"):
        (state / f"{name}.cmd").write_text("sleep\n300\n")
    envfile.write_text(f"DATA_DIR={tmp_path}/data\nENABLE_VAULTWARDEN=true\nENABLE_GATUS=false\n")
    return mcpmod, state


def test_mcp_does_not_report_a_module_that_is_off(mcp):
    mod, state = mcp
    assert json.loads(mod.pocket_problems())["down"] == ["memos", "my-own-thing", "vaultwarden"]
    assert "gatus" not in mod.pocket_health() and "0/3 supervised" in mod.pocket_health()
    assert "gatus" not in mod.pocket_list_services()


def test_mcp_still_shows_a_module_that_is_off_but_running(mcp):
    mod, state = mcp
    (state / "gatus.pid").write_text(str(supervisor("gatus")))
    assert "gatus" in mod.pocket_list_services()


def test_mcp_lists_everything_if_env_cannot_be_read(mcp, monkeypatch, tmp_path):
    mod, _ = mcp
    monkeypatch.setenv("POCKET_ENV", str(tmp_path / "missing"))
    assert "gatus" in mod.pocket_list_services()
