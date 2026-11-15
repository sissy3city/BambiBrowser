"""Bambi Gag – platform-neutral manager.

The actual engines live in core.windows.windows_gag_engine (AutoHotkey) and
core.linux.linux_gag_engine (evdev/uinput).
"""

import sys
import logging
from pathlib import Path

from PyQt6.QtCore import QObject, pyqtSignal

logger = logging.getLogger("BambiBrowser.GagManager")

GAG_PROGRAMS = {
    "discord": ("Discord", "Discord.exe"),
    "discord_ptb": ("Discord PTB", "DiscordPTB.exe"),
    "discord_canary": ("Discord Canary", "DiscordCanary.exe"),
    "chrome": ("Google Chrome", "chrome.exe"),
    "edge": ("Microsoft Edge", "msedge.exe"),
    "whatsapp": ("WhatsApp", "WhatsApp.exe"),
    "messenger": ("Messenger", "Messenger.exe"),
}


class GagManager(QObject):
    status_changed = pyqtSignal(bool)
    error_occurred = pyqtSignal(str)

    def __init__(self, base_dir: Path, settings_manager):
        super().__init__()
        self.base_dir = base_dir
        self.settings_manager = settings_manager
        self._enabled = False
        self._current_state = False
        self._linux_engine = None

        if sys.platform == "win32":
            from core.windows.windows_gag_engine import WindowsGagEngine
            self._engine = WindowsGagEngine()
        else:
            from core.linux.linux_gag_engine import LinuxGagEngine
            self._engine = LinuxGagEngine()
        self._engine.status_changed.connect(self._on_engine_state_changed)
        self._engine.error_occurred.connect(self.error_occurred.emit)

        self._load_settings()
        if self.settings_manager:
            # Only listen to gag-specific changes, not all_settings_changed
            self.settings_manager.gag_settings_changed.connect(self._on_settings_changed)

    @property
    def is_available(self) -> bool:
        return self._engine.is_available

    @property
    def is_running(self) -> bool:
        return self._engine.is_running

    @property
    def is_enabled(self) -> bool:
        return self._enabled

    @property
    def current_state(self) -> bool:
        return self._current_state

    def start(self) -> bool:
        if self._enabled:
            return True
        if not self.is_available:
            self.error_occurred.emit("Bambi Gag engine not available")
            return False

        if self.settings_manager:
            settings = self.settings_manager.get_gag_settings()
        else:
            settings = self._default_settings()

        if not settings.enabled:
            return False

        self._engine.stop()
        if not self._engine.start(settings):
            return False

        self._enabled = True
        self._current_state = self._engine.current_state
        logger.info("Bambi Gag started")
        return True

    def stop(self) -> None:
        self._engine.stop()
        self._enabled = False
        if was_running:
            logger.info("Bambi Gag stopped")

    def reload(self) -> bool:
        if not self._enabled:
            return False
        self.stop()
        return self.start()

    def cleanup(self):
        self.stop()

    def _load_settings(self):
        if not self.settings_manager:
            return
        settings = self.settings_manager.get_gag_settings()
        if settings.enabled:
            self.start()

    def _on_settings_changed(self, settings):
        """Called only when gag-specific settings change."""
        if settings.enabled and not self._enabled:
            self.start()
        elif not settings.enabled and self._enabled:
            self.stop()
        else:
            self.reload()

    def _on_engine_state_changed(self, active: bool):
        self._current_state = active
        self.status_changed.emit(active)

    def _default_settings(self):
        class Dummy:
            enabled = False
            remote_url = ""
            local_toggle = False
            target_programs = ["discord", "discord_ptb", "discord_canary", "chrome"]
            force_everywhere = False
        return Dummy()
