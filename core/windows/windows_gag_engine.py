"""Windows Bambi Gag engine – runs the bambi_gag.ahk AutoHotkey template.

Mirrors the interface of core.linux.linux_gag_engine.LinuxGagEngine so that
GagManager can treat both platforms the same way.
"""

import logging
import tempfile
from pathlib import Path
from typing import Optional

from PyQt6.QtCore import QObject, QTimer, pyqtSignal

from core.gag_manager import GAG_PROGRAMS
from core.windows.ahk_manager import AHKManager

logger = logging.getLogger("BambiBrowser.WindowsGagEngine")

SCRIPT_TEMPLATE_PATH = Path(__file__).parent / "bambi_gag.ahk"


class WindowsGagEngine(QObject):
    status_changed = pyqtSignal(bool)
    error_occurred = pyqtSignal(str)

    def __init__(self):
        super().__init__()
        self._ahk = AHKManager()
        self._current_state = False
        self._state_file: Optional[Path] = None

        self._state_timer = QTimer()
        self._state_timer.timeout.connect(self._read_state_file)
        self._state_timer.setInterval(1000)

    @property
    def is_available(self) -> bool:
        return self._ahk.is_available

    @property
    def is_running(self) -> bool:
        return self._ahk.is_running

    @property
    def current_state(self) -> bool:
        return self._current_state

    def start(self, settings) -> bool:
        temp_dir = Path(tempfile.gettempdir()) / "BambiBrowser"
        temp_dir.mkdir(exist_ok=True)
        self._state_file = temp_dir / "gag_state.txt"

        try:
            script_content = self.generate_script(settings)
        except OSError as e:
            logger.error(f"Failed to read gag script template: {e}")
            self.error_occurred.emit("Failed to start Bambi Gag")
            return False

        if not self._ahk.run_script(script_content, "bambi_gag.ahk"):
            self.error_occurred.emit("Failed to start Bambi Gag")
            return False

        self._state_timer.start()
        logger.info("Bambi Gag started")
        return True

    def stop(self) -> None:
        was_running = self._ahk.is_running
        self._ahk.stop()
        self._state_timer.stop()
        if was_running:
            logger.info("Bambi Gag stopped")

    def reload(self, settings) -> bool:
        self.stop()
        return self.start(settings)

    def generate_script(self, settings) -> str:
        """Fill the bambi_gag.ahk template with the given gag settings."""
        remote_url = settings.remote_url.strip() if getattr(settings, "remote_url", "") else ""
        local_toggle = bool(getattr(settings, "local_toggle", False))
        target_programs = getattr(settings, "target_programs", ["discord"])
        force_everywhere = bool(getattr(settings, "force_everywhere", False))
        target_list = ",".join(
            GAG_PROGRAMS[key][1] for key in target_programs if key in GAG_PROGRAMS
        )

        script = SCRIPT_TEMPLATE_PATH.read_text(encoding="utf-8")
        replacements = {
            "__USE_REMOTE__": str(bool(remote_url)).lower(),
            "__REMOTE_URL__": remote_url,
            "__TARGET_PROGRAMS__": target_list,
            "__FORCE_EVERYWHERE__": str(force_everywhere).lower(),
            "__LOCAL_TOGGLE__": str(local_toggle).lower(),
        }
        for placeholder, value in replacements.items():
            script = script.replace(placeholder, value)
        return script

    def _read_state_file(self):
        if not self._state_file or not self._state_file.exists():
            return
        try:
            state = self._state_file.read_text(encoding="utf-8").strip()
            new_state = state.upper() == "ON"
            if new_state != self._current_state:
                self._current_state = new_state
                self.status_changed.emit(new_state)
        except Exception as e:
            logger.debug(f"Failed to read gag state: {e}")
