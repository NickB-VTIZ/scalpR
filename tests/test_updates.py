"""Update vanuit de app: verzoek, controles en updater.sh met een nep-docker en echte git-repo."""
import json
import os
import shutil
import subprocess
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(__file__))
import test_app as T  # noqa: E402
import updates as U  # noqa: E402

ROOT = os.path.join(os.path.dirname(__file__), "..")


def test_request_flow(monkeypatch):
    cl, csrf = T.login(); h = {"X-CSRF": csrf}
    for f in (U.REQUEST, U.STATUS, U.ALIVE):
        if os.path.exists(f):
            os.remove(f)
    monkeypatch.setattr(U, "latest", lambda *a: U.current())
    assert "nieuwste" in cl.post("/api/update", json={}, headers=h).get_json()["error"]
    monkeypatch.setattr(U, "latest", lambda *a: "99.0.0")
    assert cl.get("/api/update").get_json()["available"]
    assert "helper" in cl.post("/api/update", json={}, headers=h).get_json()["error"]
    open(U.ALIVE, "w").close()
    assert cl.post("/api/update", json={}).status_code == 403
    assert cl.post("/api/update", json={}, headers=h).get_json()["version"] == "99.0.0"
    assert open(U.REQUEST).read() == "99.0.0" and cl.post("/api/update", json={}, headers=h).status_code == 409
    os.remove(U.REQUEST)


@pytest.fixture
def nas(tmp_path):
    git = lambda *a, d: subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=d, check=True, capture_output=True)
    src, app, bin_ = tmp_path / "src", tmp_path / "app", tmp_path / "bin"
    src.mkdir(); bin_.mkdir()
    git("init", "-q", "-b", "main", d=src)
    for v in ("1.0.0", "1.1.0"):
        (src / "v.txt").write_text(v); shutil.copy(os.path.join(ROOT, "updater.sh"), src)
        (src / ".gitignore").write_text(".env\ndata/\n")
        git("add", "-A", d=src); git("commit", "-qm", v, d=src); git("tag", "v" + v, d=src)
    git("clone", "-q", str(src), str(app), d=tmp_path); git("checkout", "-q", "v1.0.0", d=app)
    (app / "data").mkdir(); (app / ".env").write_text("SECRET=a\nAPP_VERSION=1.0.0")
    fake = bin_ / "docker"
    fake.write_text("""#!/bin/sh
echo "$* [$APP_VERSION]" >> "$LOG"
case "$*" in
  *pull*) [ -z "$NOPULL" ] ;;
  *"build app"*) [ -z "$NOBUILD" ] ;;
  inspect*) if [ -n "$CRASH" ] && grep -q 1.1.0 .env; then echo "true true x"; else echo "true false x"; fi ;;
esac""")
    fake.chmod(0o755)

    def run(version, **env):
        (app / "data" / "update-request").write_text(version)
        e = {**os.environ, "PATH": f"{bin_}:{os.environ['PATH']}", "LOG": str(tmp_path / "log"), "ONCE": "1", "STEP": "0",
             "HOME": str(tmp_path), **env}
        subprocess.run(["sh", "updater.sh"], cwd=app, env=e, check=True, timeout=60, capture_output=True)
        return (json.loads((app / "data" / "update-status.json").read_text()), (app / "v.txt").read_text(),
                (app / ".env").read_text(), (tmp_path / "log").read_text() if (tmp_path / "log").exists() else "")
    return run


def test_updater_success(nas):
    st, v, env, log = nas("1.1.0")
    assert st["state"] == "klaar" and v == "1.1.0" and env.split() == ["SECRET=a", "APP_VERSION=1.1.0"]
    assert "compose up -d app" in log and "build" not in log and abs(st["t"] - time.time()) < 60


def test_updater_builds_when_pull_fails(nas):
    st, v, _, log = nas("1.1.0", NOPULL="1")
    assert st["state"] == "klaar" and "compose build app [1.1.0]" in log


def test_updater_rolls_back(nas):
    st, v, env, _ = nas("1.1.0", CRASH="1")
    assert st["state"] == "fout" and "teruggezet" in st["text"] and v == "1.0.0" and "APP_VERSION=1.0.0" in env
    st, v, env, log = nas("1.1.0", NOPULL="1", NOBUILD="1")
    assert st["state"] == "fout" and v == "1.0.0" and "APP_VERSION=1.0.0" in env


@pytest.mark.parametrize("bad", ["9.9.9", "1.1.0;reboot", "$(id)", "main"])
def test_updater_refuses_unknown(nas, bad):
    st, v, env, log = nas(bad)
    assert st["state"] == "fout" and v == "1.0.0" and "up -d" not in log


def test_hostinger_updater(tmp_path):
    """Het ingebouwde script uit compose.hostinger.yml: bijwerken, weigeren en terugzetten."""
    import yaml
    d = yaml.safe_load(open(os.path.join(ROOT, "compose.hostinger.yml")))
    assert len(open(os.path.join(ROOT, "compose.hostinger.yml")).read()) < 8192 and "ports" not in d["services"]["app"]
    script = d["services"]["updater"]["entrypoint"][2].replace("$$", "$")
    app, bin_ = tmp_path / "app", tmp_path / "bin"
    (app / "data").mkdir(parents=True); bin_.mkdir()
    (bin_ / "docker").write_text("""#!/bin/sh
echo "$* [$APP_VERSION]" >> "$LOG"
case "$*" in
  *pull*) [ -z "$NOPULL" ] ;;
  inspect*) if [ -n "$CRASH" ] && grep -q 2.0.0 .env; then echo "true true x"; else echo "true false x"; fi ;;
esac""")
    (bin_ / "docker").chmod(0o755)

    def run(version, **env):
        (app / ".env").write_text("MODE=dry\nAPP_VERSION=1.0.0\nX='a$b'\n"); (app / "data" / "update-request").write_text(version)
        e = {**os.environ, "PATH": f"{bin_}:{os.environ['PATH']}", "LOG": str(tmp_path / "log"), "ONCE": "1", "STEP": "0", **env}
        subprocess.run(["sh", "-c", script], cwd=app, env=e, check=True, timeout=60, capture_output=True)
        return json.loads((app / "data" / "update-status.json").read_text())["state"], (app / ".env").read_text()
    assert run("2.0.0") == ("klaar", "MODE=dry\nAPP_VERSION=2.0.0\nX='a$b'\n")
    assert "compose pull app [2.0.0]" in (tmp_path / "log").read_text()
    for args in ({"version": "2.0.0", "CRASH": "1"}, {"version": "2.0.0", "NOPULL": "1"}, {"version": "1;reboot"}):
        state, env = run(**args)
        assert state == "fout" and "APP_VERSION=1.0.0" in env
