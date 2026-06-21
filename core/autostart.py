"""Windows Task Scheduler autostart with highest privileges."""

import subprocess
import sys
import os
import logging
from pathlib import Path

logger = logging.getLogger("BambiBrowser.Autostart")

TASK_NAME = "BambiBrowser"


def _get_launch_command() -> str:
    """Return the command string the task will run."""
    if getattr(sys, "frozen", False):
        # Compiled exe — run it directly
        return f'"{sys.executable}"'
    else:
        base_dir = Path(__file__).parent.parent
        script = base_dir / "bambi_browser.pyw"
        # Use pythonw so no console window appears
        python = Path(sys.executable)
        pythonw = python.parent / "pythonw.exe"
        exe = str(pythonw) if pythonw.exists() else str(python)
        return f'"{exe}" "{script}"'


def is_enabled() -> bool:
    """Return True if the autostart task exists."""
    try:
        result = subprocess.run(
            ["schtasks", "/Query", "/TN", TASK_NAME],
            capture_output=True,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        return result.returncode == 0
    except Exception as e:
        logger.warning(f"Could not query autostart task: {e}")
        return False


def enable() -> tuple[bool, str]:
    """Create (or replace) the logon task with highest privileges. Returns (success, message)."""
    try:
        command = _get_launch_command()
        result = subprocess.run(
            [
                "schtasks", "/Create",
                "/TN", TASK_NAME,
                "/TR", command,
                "/SC", "ONLOGON",
                "/RL", "HIGHEST",
                "/F",
            ],
            capture_output=True,
            text=True,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        if result.returncode == 0:
            logger.info(f"Autostart task created: {command}")
            return True, "Autostart enabled."
        else:
            msg = result.stderr.strip() or result.stdout.strip()
            logger.error(f"Failed to create autostart task: {msg}")
            return False, msg
    except Exception as e:
        logger.error(f"Exception creating autostart task: {e}")
        return False, str(e)


def disable() -> tuple[bool, str]:
    """Remove the autostart task. Returns (success, message)."""
    try:
        result = subprocess.run(
            ["schtasks", "/Delete", "/TN", TASK_NAME, "/F"],
            capture_output=True,
            text=True,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        if result.returncode == 0:
            logger.info("Autostart task removed.")
            return True, "Autostart disabled."
        else:
            msg = result.stderr.strip() or result.stdout.strip()
            logger.error(f"Failed to remove autostart task: {msg}")
            return False, msg
    except Exception as e:
        logger.error(f"Exception removing autostart task: {e}")
        return False, str(e)
