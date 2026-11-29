import json
import logging
import os
import stat
import subprocess
import sys
from pathlib import Path

from mc_manager.config import Settings

logger = logging.getLogger(__name__)
GAME_STARTED_HOOK = Path("config/hooks/game_started.py")


def run_game_started_hook(
    settings: Settings, *, game_name: str, port: int, mc_version: str
) -> None:
    try:
        mode = GAME_STARTED_HOOK.stat().st_mode
    except FileNotFoundError:
        return
    except OSError as error:
        logger.warning("Game started hook could not be inspected (%s)", type(error).__name__)
        return
    if not stat.S_ISREG(mode):
        logger.warning("Game started hook must be a regular Python file")
        return

    environment = os.environ.copy()
    if settings.api_token is None:
        environment.pop("MC_API_TOKEN", None)
    else:
        environment["MC_API_TOKEN"] = settings.api_token.get_secret_value()
    payload = {"game_name": game_name, "port": port, "mc_version": mc_version}
    try:
        subprocess.run(
            [sys.executable, str(GAME_STARTED_HOOK)],
            input=json.dumps(payload, ensure_ascii=False),
            encoding="utf-8",
            env=environment,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
            check=True,
        )
    except subprocess.CalledProcessError as error:
        logger.warning("Game started hook failed (exit %s)", error.returncode)
    except (OSError, subprocess.TimeoutExpired) as error:
        logger.warning("Game started hook failed (%s)", type(error).__name__)
