"""An update must not write into a server binary that may be running: that either fails or breaks the running process."""
import pathlib
import re
import subprocess

import pytest

STEPS = pathlib.Path(__file__).resolve().parents[1] / "scripts/steps"
VARS = {"TAILSCALED_BIN": "/opt/tailscale/tailscaled", "TAILSCALE_BIN": "/opt/tailscale/tailscale"}
BINARIES = {
    "20-install-cloudflared.sh": ["/usr/local/bin/cloudflared"],
    "40-install-matrix.sh": ["/opt/conduwuit/conduwuit"],
    "89-install-syncthing.sh": ["/usr/local/bin/syncthing"],
    "90-install-tailscale.sh": list(VARS.values()),
}


@pytest.mark.parametrize("step, binary", [(s, b) for s, bs in BINARIES.items() for b in bs])
def test_the_old_file_stays_intact_while_the_new_one_arrives(tmp_path, step, binary):
    text = re.sub(r"\$\{(TAILSCALED?_BIN)\}", lambda m: VARS[m[1]], (STEPS / step).read_text())
    commands = [c for _, c in re.findall(r"""bash -lc (['"])(cat > [^'"\n]*)\1""", text) if re.search(re.escape(binary) + r"(\.new)? &&", c)]
    assert len(commands) == 1
    target = tmp_path / binary.lstrip("/")
    target.parent.mkdir(parents=True)
    target.write_text("old")
    with target.open() as running:
        command = re.sub(r"(?<![\w.])/(?=opt/|usr/)", f"{tmp_path}/", commands[0])
        subprocess.run(["bash", "-c", command], input="new", text=True, check=True)
        assert running.read() == "old"
    assert target.read_text() == "new"
    assert target.stat().st_mode & 0o111
    assert [p.name for p in target.parent.iterdir()] == [target.name]
