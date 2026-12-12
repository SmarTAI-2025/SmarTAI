"""Exercise both Mac entry points without any real network, DB or service actions."""

from pathlib import Path
import subprocess

import pytest


AWS = Path(__file__).resolve().parents[2] / "scripts/ops/aws"


@pytest.fixture
def console(tmp_path):
    # Explicit allowlist: no fallback to a real ssh, sudo, browser or systemctl.
    tools = tmp_path / "bin"
    tools.mkdir()
    for name in ("bash", "cat"):
        (tools / name).symlink_to(Path("/bin") / name)

    def stub(name, code):
        path = tools / name
        with path.open("x") as stream:
            stream.write("#!/bin/bash\nset -eu\n" + code + "\n")
        path.chmod(0o700)

    stub("ssh", r"""
echo "$*" >> ssh-log
case " $* " in
    *" -O check "*) [[ -f tunnel && $(cat tunnel) != closed ]] || exit 1 ;;
    *" -O exit "*) echo exit >> events; echo closed > tunnel ;;
    *" -L 127.0.0.1:18001:127.0.0.1:8001 smartai-aws "*)
        [[ $SCENARIO != occupied ]] || exit 1
        echo tunnel >> events
        echo up > tunnel ;;
    *" smartai-aws sudo -n /usr/bin/flock -n -E 75 /run/lock/smartai-deploy.lock /bin/bash -s "*)
        if [[ $SCENARIO == busy ]]; then exit 75; fi
        exec bash -s ;;
    *) exit 90 ;;
esac
""")
    stub("systemctl", r"""
case "$*" in
    "show smartai-admin.service -p LoadState --value") echo loaded ;;
    "show smartai-admin.service -p ActiveState --value") cat state ;;
    "start smartai-admin.service") echo start >> events; echo active > state ;;
    "stop smartai-admin.service") echo stop >> events; echo inactive > state ;;
    *) exit 91 ;;
esac
""")
    stub("curl", r"""
case "${!#}" in
    http://127.0.0.1:8000/ready) [[ $SCENARIO != public_down ]] || exit 1 ;;
    http://127.0.0.1:8001/ready) [[ $(cat state) == active && $SCENARIO != not_ready ]] || exit 1 ;;
    http://127.0.0.1:18001/login) [[ $SCENARIO != bad_login ]] || exit 1 ;;
    *) exit 92 ;;
esac
echo 200
""")
    stub("ss", 'if [[ $SCENARIO == connected ]]; then echo connection; fi')
    stub("sleep", ":")
    stub("awk", "echo 1024")
    stub("open", 'echo "open $1" >> events')
    stub("grep", r"""
[[ $SCENARIO != old_tool && $3 == /usr/local/sbin/smartai-deploy ]] || exit 1
exec /usr/bin/grep "$1" "$2" "$DEPLOY"
""")
    stub("runuser", r"""
[[ "$*" == "-u postgres -- psql -X -Atq -v ON_ERROR_STOP=1 -d smartai" ]] || exit 1
sql=$(cat)
[[ $sql == *"BEGIN READ ONLY;"* && $sql == *"mode IS DISTINCT FROM 'frontier_demo'"* ]]
case "$SCENARIO:$(cat state)" in
    pending:*|race:inactive) echo 1 ;;
    db_down:*) exit 1 ;;
    *) echo 0 ;;
esac
""")

    def run(action, scenario="normal", ok=True):
        result = subprocess.run(
            ["bash", AWS / "mac" / f"{action}管理端.command"],
            cwd=tmp_path,
            env={"PATH": str(tools), "HOME": str(tmp_path), "SCENARIO": scenario,
                 "DEPLOY": str(AWS / "smartai-deploy"), "LC_ALL": "C"},
            capture_output=True, text=True, timeout=25,
        )
        assert (result.returncode == 0) == ok, result.stdout + result.stderr
        return result

    return run


def test_open_reuse_and_close(console, tmp_path):
    (tmp_path / "state").write_text("inactive")
    console("开启")
    console("开启")
    console("关闭")
    console("关闭")
    login = "open http://127.0.0.1:18001/login"
    assert (tmp_path / "events").read_text().splitlines() == ["tunnel", "start", login, login, "stop", "exit"]
    assert (tmp_path / "state").read_text().strip() == "inactive"
    for call in (tmp_path / "ssh-log").read_text().splitlines():
        assert "StrictHostKeyChecking=yes" in call
        if " -O " in call:
            assert f"-S {tmp_path}/.ssh/smartai-admin-18001.sock" in call


@pytest.mark.parametrize("scenario", ["old_tool", "pending", "busy", "public_down", "connected", "db_down"])
def test_close_refuses_when_unsafe(console, tmp_path, scenario):
    (tmp_path / "state").write_text("active")
    (tmp_path / "tunnel").touch()
    console("关闭", scenario, ok=False)
    assert not (tmp_path / "events").exists()


def test_cleanup_queued_during_stop_restores_admin(console, tmp_path):
    (tmp_path / "state").write_text("active")
    console("关闭", "race", ok=False)
    assert (tmp_path / "events").read_text().splitlines() == ["stop", "start"]


@pytest.mark.parametrize("scenario", ["busy", "public_down", "occupied", "connected", "not_ready", "bad_login"])
def test_open_fails_closed(console, tmp_path, scenario):
    (tmp_path / "state").write_text("inactive")
    console("开启", scenario, ok=False)
    if scenario == "occupied":
        assert not (tmp_path / "events").exists()
    else:
        expected = ["tunnel", "start", "exit"] if scenario in {"not_ready", "bad_login"} else ["tunnel", "exit"]
        assert (tmp_path / "events").read_text().splitlines() == expected
