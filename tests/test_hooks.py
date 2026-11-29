import io
import json
import os
import runpy
import subprocess
import sys
import time
from contextlib import nullcontext
from pathlib import Path

import httpx
import pytest
from pydantic import SecretStr

from mc_manager.config import Settings
from mc_manager.services.hooks import run_game_started_hook

EXAMPLE = Path(__file__).resolve().parents[1] / "deploy/hooks/game_started.py.example"


def test_missing_hook_makes_no_subprocess(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unexpected_run(*args, **kwargs):
        pytest.fail("A missing hook must not start a subprocess")

    monkeypatch.setattr("mc_manager.services.hooks.subprocess.run", unexpected_run)
    run_game_started_hook(settings, game_name="Arena", port=31002, mc_version="1.20.4")


@pytest.mark.parametrize("token", [None, SecretStr("test-token")])
def test_hook_receives_json_and_resolved_token(
    settings: Settings,
    game_started_hook: Path,
    monkeypatch: pytest.MonkeyPatch,
    token: SecretStr | None,
) -> None:
    game_started_hook.parent.mkdir(parents=True)
    game_started_hook.write_text(
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "event = json.load(sys.stdin)\n"
        "event['token'] = os.environ.get('MC_API_TOKEN')\n"
        "event['python'] = sys.executable\n"
        "Path(__file__).with_suffix('.json').write_text(json.dumps(event))\n",
        encoding="utf-8",
    )
    settings.api_token = token
    monkeypatch.setenv("MC_API_TOKEN", "stale-token")
    name = '测试 "Arena"; $HOME'

    run_game_started_hook(settings, game_name=name, port=31002, mc_version="26.3")

    assert json.loads(game_started_hook.with_suffix(".json").read_text()) == {
        "game_name": name,
        "port": 31002,
        "mc_version": "26.3",
        "token": token.get_secret_value() if token is not None else None,
        "python": sys.executable,
    }


@pytest.mark.parametrize(
    ("action", "error"),
    [("sys.exit(3)", "exit 3"), ("time.sleep(30)", "TimeoutExpired")],
)
def test_hook_failure_is_logged_without_private_output(
    settings: Settings,
    game_started_hook: Path,
    caplog: pytest.LogCaptureFixture,
    action: str,
    error: str,
) -> None:
    game_started_hook.parent.mkdir(parents=True)
    game_started_hook.write_text(
        "import sys, time\n"
        "from pathlib import Path\n"
        "print('private-output')\n"
        "print('private-token', file=sys.stderr)\n"
        f"{action}\n"
        "Path(__file__).with_suffix('.finished').touch()\n",
        encoding="utf-8",
    )
    started = time.monotonic()

    run_game_started_hook(settings, game_name="Arena", port=31002, mc_version="1.20.4")

    assert time.monotonic() - started < 15
    assert error in caplog.text
    assert "private-output" not in caplog.text
    assert "private-token" not in caplog.text
    assert not game_started_hook.with_suffix(".finished").exists()


def test_hook_permission_error_is_logged(
    settings: Settings,
    game_started_hook: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    game_started_hook.parent.mkdir(parents=True)
    game_started_hook.touch()

    def failed_run(command, **kwargs):
        assert kwargs["timeout"] == 10
        assert kwargs["stdout"] == kwargs["stderr"] == subprocess.DEVNULL
        assert kwargs["check"] is True
        raise PermissionError("private-path")

    monkeypatch.setattr("mc_manager.services.hooks.subprocess.run", failed_run)
    run_game_started_hook(settings, game_name="Arena", port=31002, mc_version="1.20.4")

    assert "PermissionError" in caplog.text
    assert "private-path" not in caplog.text


def test_non_file_hook_is_logged(
    settings: Settings, game_started_hook: Path, caplog: pytest.LogCaptureFixture
) -> None:
    game_started_hook.mkdir(parents=True)
    run_game_started_hook(settings, game_name="Arena", port=31002, mc_version="1.20.4")
    assert "regular Python file" in caplog.text


@pytest.mark.parametrize("status_code", [200, 204, 500])
def test_public_example_uses_hook_contract(
    monkeypatch: pytest.MonkeyPatch,
    status_code: int,
) -> None:
    monkeypatch.delenv("MC_API_TOKEN", raising=False)
    monkeypatch.setattr(
        sys,
        "stdin",
        io.StringIO(json.dumps({"game_name": "Arena", "port": 31002, "mc_version": "26.3"})),
    )
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert request.method == "POST"
        assert str(request.url) == "https://boardcast.com/api"
        assert "Authorization" not in request.headers
        assert json.loads(request.content) == {
            "game_name": "Arena",
            "port": 31002,
            "mc_version": "26.3",
        }
        return httpx.Response(status_code)

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        monkeypatch.setattr(httpx, "post", client.post)
        with pytest.raises(httpx.HTTPStatusError) if status_code == 500 else nullcontext():
            runpy.run_path(str(EXAMPLE), run_name="__main__")
    assert len(requests) == 1


def deploy_hook(source: Path, destination: Path) -> subprocess.CompletedProcess[str]:
    installer = EXAMPLE.parents[2] / "scripts/install-wsl.sh"
    body = installer.read_text().split("deploy_game_started_hook() {", 1)[1].split("\n}\n", 1)[0]
    # Test the real installer without requiring root or service accounts.
    body = body.replace("-o mcmanager-worker -g mcmanager ", "")
    shell = "deploy_game_started_hook() {" + body + "\n}\ndeploy_game_started_hook"
    return subprocess.run(
        ["bash", "-euc", shell],
        env={
            **os.environ,
            "LOCAL_CONFIG_DIR": str(source),
            "DEPLOYED_CONFIG_DIR": str(destination),
        },
        capture_output=True,
        text=True,
        check=False,
    )


def test_installer_copies_restricts_and_removes_private_hook(tmp_path: Path) -> None:
    source = tmp_path / "source/config"
    destination = tmp_path / "deployed/config"
    script = source / "hooks/game_started.py"
    script.parent.mkdir(parents=True)
    script.write_text("private script", encoding="utf-8")
    deployed_script = destination / "hooks/game_started.py"

    result = deploy_hook(source, destination)

    assert result.returncode == 0, result.stderr
    assert deployed_script.read_text() == "private script"
    assert deployed_script.stat().st_mode & 0o777 == 0o600
    assert deployed_script.parent.stat().st_mode & 0o777 == 0o700
    script.write_text("updated script", encoding="utf-8")
    assert deploy_hook(source, destination).returncode == 0
    assert deployed_script.read_text() == "updated script"
    script.unlink()
    assert deploy_hook(source, destination).returncode == 0
    assert not deployed_script.exists()


@pytest.mark.parametrize("side", ["source", "destination"])
@pytest.mark.parametrize("name", ["hooks", "hooks/game_started.py"])
def test_installer_rejects_hook_symlinks(tmp_path: Path, side: str, name: str) -> None:
    source = tmp_path / "source/config"
    destination = tmp_path / "deployed/config"
    path = (source if side == "source" else destination) / name
    path.parent.mkdir(parents=True)
    path.symlink_to(tmp_path / "outside")

    result = deploy_hook(source, destination)

    assert result.returncode != 0
    assert "hook" in result.stderr
    assert not (tmp_path / "outside").exists()
