"""tests/fake_userland.py — run the installer and ops scripts without a phone.

A copy of the repo with its own .env and versions.env, and a `proot-distro` stub
that runs one-off commands for real, with /opt, /etc and /var mapped into a
temporary directory. Supervised services become FAKE_SERVICE (default: sleep),
which finds the real command in FAKE_CMD.
The stub logs its arguments, so a test can check that no secret is among them.
"""
import os
import shutil
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

PROOT = r"""#!/bin/bash
printf '%s\n' "$*" >> "$FAKE_ARGV"
shift 2                                   # login debian
hosts=() guests=()
while [ $# -gt 0 ] && [ "$1" != "--" ]; do
  if [ "$1" = "--bind" ]; then hosts+=("${2%%:*}"); guests+=("${2#*:}"); shift; fi
  shift
done
shift
for d in /opt /etc/caddy /etc/conduwuit /etc/searxng /var/lib /var/www /usr/local/bin; do hosts+=("$FAKE_ROOT$d"); guests+=("$d"); done
longest_first="$(for i in "${!guests[@]}"; do echo "${#guests[$i]} $i"; done | sort -rn | cut -d' ' -f2)"
map() {                                   # guest paths -> real ones
  local s="$1" i
  for i in $longest_first; do s="${s//"${guests[$i]}"/@@$i@@}"; done
  for i in "${!guests[@]}"; do s="${s//@@$i@@/${hosts[$i]}}"; done
  printf '%s' "$s"
}
args=(); for a in "$@"; do args+=("$(map "$a")"); done
case "$1 $2" in
  "bash -lc") exec bash -c "${args[@]:2}" ;;
  "env "*)    case " $* " in *" bash -lc "*) while [ "${args[0]}" != bash ]; do [ "${args[0]}" = env ] || export "${args[0]}"; args=("${args[@]:1}"); done
                exec bash -c "${args[@]:2}" ;; esac ;;
esac
FAKE_CMD="$*" exec bash -c "$FAKE_SERVICE"
"""


class Userland:
    def __init__(self, tmp, pins="", env=""):
        self.tmp, self.repo, self.prefix = tmp, tmp / "repo", tmp / "prefix"
        self.root = self.prefix / "var/lib/proot-distro/installed-rootfs/debian"
        self.state, self.logs, self.data, self.home = (tmp / n for n in ("state", "logs", "data", "home"))
        self.bin = tmp / "bin"
        for d in (self.root, self.state, self.logs, self.data, self.home, self.bin, self.repo / "config",
                  self.root / "usr/local/bin", self.root / "etc/caddy"):
            d.mkdir(parents=True, exist_ok=True)
        shutil.copytree(REPO_ROOT / "scripts", self.repo / "scripts", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copy(REPO_ROOT / "config/conduwuit.toml.tmpl", self.repo / "config")
        shutil.copy(REPO_ROOT / "config/Caddyfile.tmpl", self.repo / "config")
        self.pins(pins)
        self.dotenv(env)
        self.argv = tmp / "argv.log"
        self.argv.touch()
        self.stub("proot-distro", PROOT)
        for name in ("caddy", "apt-get"):
            self.stub(name, "#!/bin/sh\nexit 0\n")
        keep = {k: v for k, v in os.environ.items() if not k.startswith(("POCKET_", "BACKUP_", "ENABLE_"))}
        self.env = {**keep, "HOME": str(self.home), "PREFIX": str(self.prefix), "PATH": f"{self.bin}:{os.environ['PATH']}",
                    "FAKE_ROOT": str(self.root), "FAKE_ARGV": str(self.argv), "FAKE_SERVICE": "exec sleep 300",
                    "POCKET_STATE_DIR": str(self.state), "POCKET_LOG_DIR": str(self.logs)}

    def pins(self, text):
        (self.repo / "config/versions.env").write_text(text)

    def dotenv(self, text):
        (self.repo / ".env").write_text(f"DOMAIN=example.org\nDATA_DIR='{self.data}'\nCF_TUNNEL_TOKEN=x\n" + text)

    def stub(self, name, text):
        (self.bin / name).write_text(text)
        (self.bin / name).chmod(0o755)

    def log_argv_of(self, *names):
        """Add these programs' arguments to the log too."""
        for name in names:
            self.stub(name, f'#!/bin/bash\nprintf "%s\\n" "{name} $*" >> "$FAKE_ARGV"\nexec {shutil.which(name)} "$@"\n')

    def run(self, script, *args, stdin="", timeout=60, **env):
        return subprocess.run(["bash", str(self.repo / "scripts" / script), *args], env={**self.env, **env}, input=stdin,
                              capture_output=True, text=True, timeout=timeout)

    def lib(self, code, **env):
        return subprocess.run(["bash", "-c", f'. "{self.repo}/scripts/lib/common.sh"; load_env; {code}'],
                              env={**self.env, **env}, capture_output=True, text=True, timeout=30)

    def running(self, name):
        return self.lib(f'_supervisor_alive "$POCKET_STATE_DIR/{name}.pid" {name}').returncode == 0

    def stop_all(self):
        for pidfile in self.state.glob("*.pid"):
            self.lib(f"unsupervise {pidfile.stem}")
        # A service that was only just started may not have written its pidfile yet.
        subprocess.run(["pkill", "-KILL", "-f", str(self.tmp)])
