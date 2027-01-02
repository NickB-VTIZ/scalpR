"""server-start.sh met nep-docker en nep-curl."""
import os
import shutil
import subprocess

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..")


@pytest.fixture
def vps(tmp_path):
    app, bin_ = tmp_path / "scalpR", tmp_path / "bin"
    app.mkdir(); bin_.mkdir()
    shutil.copy(os.path.join(ROOT, "server-start.sh"), app)
    (app / ".env").write_text("MODE=live\nUI_PASSWORD='a$b'\nAPP_BIND=0.0.0.0\nAPP_VERSION=5.1.0")
    for name, body in (("docker", 'echo "$*" >> "$LOG"'), ("curl", 'case "$*" in *deribit*) printf "$CODE";; *) printf 1.2.3.4;; esac'),
                       ("sleep", ":"), ("id", "echo 0")):
        (bin_ / name).write_text("#!/bin/sh\n" + body + "\n"); (bin_ / name).chmod(0o755)

    def run(answers, code="200"):
        env = {**os.environ, "PATH": f"{bin_}:{os.environ['PATH']}", "LOG": str(tmp_path / "log"), "CODE": code}
        r = subprocess.run(["sh", str(app / "server-start.sh")], input=answers, env=env, capture_output=True, text=True, timeout=30)
        log = (tmp_path / "log").read_text() if (tmp_path / "log").exists() else ""
        return r, (app / ".env").read_text(), log, app
    return run


def test_start(vps):
    r, env, log, app = vps("geheim123\nja\n")
    assert r.returncode == 0, r.stdout + r.stderr
    lines = env.split("\n")
    for want in ("MODE=live", "UI_PASSWORD='a$b'", "APP_VERSION=5.1.0", "APP_BIND=127.0.0.1", "COMPOSE_PROFILES=tunnel",
                 "TUNNEL_TOKEN=geheim123", f"SCALPR_DIR={app}"):
        assert lines.count(want) == 1, want
    assert "APP_BIND=0.0.0.0" not in env and "compose up -d" in log and "geheim123" not in r.stdout
    assert oct((app / ".env").stat().st_mode)[-3:] == "600"
    r, env2, _, _ = vps("ja\n")                      # tweede keer: geen nieuwe token nodig, niets dubbel
    assert r.returncode == 0 and sorted(env2.split()) == sorted(env.split())


def test_refuses(vps):
    r, _, log, _ = vps("x\nnee\n")
    assert r.returncode == 1 and "up -d" not in log
    r, _, log, _ = vps("x\nja\n", code="403")
    assert r.returncode == 1 and "Deribit" in r.stdout and "up -d" not in log
