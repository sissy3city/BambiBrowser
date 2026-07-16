<<<<<<< HEAD
"""Video player using VLC with dynamic input handling."""

import os
import sys
import subprocess
import time
import logging
import tempfile
import ctypes
import json
import urllib.request
from urllib.parse import urlparse as _urlparse
from typing import Optional, List, Dict, Any
from dataclasses import dataclass
from pathlib import Path

from PyQt6.QtCore import QObject, pyqtSignal, QTimer, QMutex, QMutexLocker, QThread
from PyQt6.QtGui import QGuiApplication

from core.hard_lock import HardLock
from .lock_client import LockClient

logger = logging.getLogger("BambiBrowser.Player")


# ---------------------------------------------------------------------------
# Windows API for audio session control
# ---------------------------------------------------------------------------

try:
    from ctypes import wintypes
    from ctypes import POINTER, byref

    AUDCLNT_SESSIONFLAGS_DISPLAY_HIDE        = 0x00000001
    AUDCLNT_SESSIONFLAGS_EXPIRE_WHEN_UNOWNED = 0x00000010

    class GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", wintypes.DWORD),
            ("Data2", wintypes.WORD),
            ("Data3", wintypes.WORD),
            ("Data4", wintypes.BYTE * 8),
        ]

    audio_api_available = True
except Exception:
    audio_api_available = False
    logger.warning("Audio session API not available")


# ---------------------------------------------------------------------------
# Module-level helpers
# ---------------------------------------------------------------------------

def find_vlc() -> Optional[str]:
    """Find VLC executable, caching the result after the first lookup."""
    if hasattr(find_vlc, '_cached_path'):
        return find_vlc._cached_path

    base_dir = Path(__file__).parent.parent
    vlc_path = base_dir / "vlc" / "vlc.exe"
    if vlc_path.exists():
        find_vlc._cached_path = str(vlc_path)
        return find_vlc._cached_path

    candidates = [
        r"C:\Program Files\VideoLAN\VLC\vlc.exe",
        r"C:\Program Files (x86)\VideoLAN\VLC\vlc.exe",
    ]
    for path in candidates:
        if Path(path).exists():
            find_vlc._cached_path = path
            return path

    find_vlc._cached_path = None
    return None


def get_vlc_plugin_path(vlc_path: str) -> Optional[str]:
    """Return the VLC plugins directory, or None if not found."""
    vlc_dir = Path(vlc_path).parent
    for candidate in [
        vlc_dir / "plugins",
        vlc_dir / "vlc" / "plugins",
        vlc_dir.parent / "plugins",
    ]:
        if candidate.exists():
            return str(candidate)
    return None


def is_network_stream(url: str) -> bool:
    """Return True when the URL requires network buffering before playback."""
    return url.lower().startswith(("http://", "https://", "rtmp://", "rtsp://", "mms://"))


def startup_wait_ms(url: str) -> int:
    """
    How long VLCProcessStarter should wait before checking process liveness.
    Network streams need more time to buffer than local files.
    """
    return 5000 if is_network_stream(url) else 1000


# ---------------------------------------------------------------------------
# AudioManager
# ---------------------------------------------------------------------------

class AudioManager:
    """Manages audio muting for other applications."""

    def __init__(self):
        self.muted = False

    def mute_other_apps(self):
        if self.muted or not audio_api_available:
            return
        try:
            import pythoncom
            from win32com.client import Dispatch

            pythoncom.CoInitialize()
            try:
                mmdevice = Dispatch("MMDeviceEnumerator.MMDeviceEnumerator")
                mmdevice.EnumerateAudioEndPoints(0, 1)
                logger.info("Audio muting requested")
            finally:
                pythoncom.CoUninitialize()

            self.muted = True
            logger.info("Other applications muted")
        except Exception as e:
            logger.error(f"Failed to mute other apps: {e}")

    def unmute_other_apps(self):
        if not self.muted:
            return
        try:
            self.muted = False
            logger.info("Audio restored for other applications")
        except Exception as e:
            logger.error(f"Failed to unmute apps: {e}")


# ---------------------------------------------------------------------------
# VLCProcessMonitor
# ---------------------------------------------------------------------------

class VLCProcessMonitor(QThread):
    """Background thread that watches a running VLC process and signals when it ends."""

    process_ended = pyqtSignal(int)

    def __init__(self, screen_index: int, process: subprocess.Popen):
        super().__init__()
        self.screen_index = screen_index
        self.process      = process
        self._running     = True

    def run(self):
        if not self.process:
            return
        while self._running:
            try:
                if self.process.poll() is not None:
                    logger.info(
                        f"VLC process on screen {self.screen_index} ended "
                        f"with code {self.process.poll()}"
                    )
                    break
                self.msleep(2000)
            except Exception as e:
                logger.error(f"Error monitoring VLC process: {e}")
                break
        self.process_ended.emit(self.screen_index)

    def stop(self):
        self._running = False


# ---------------------------------------------------------------------------
# VLCProcessStarter
# ---------------------------------------------------------------------------

class VLCProcessStarter(QThread):
    """
    Launches a VLC process off the main thread and waits `wait_ms` milliseconds
    before checking whether it is still alive.

    Keeping time.sleep() out of the Qt main thread allows the event loop to
    stay responsive so VLC windows can finish initialising their fullscreen
    state — especially important when launching multiple instances at once.

    For network streams pass wait_ms=5000 so the initial buffer has time to
    fill before the liveness check runs.

    Signals:
        started_ok(screen_index, process)  – process still running after wait.
        failed(screen_index, error_text)   – process exited within the wait window.
    """

    started_ok = pyqtSignal(int, object)   # (screen_index, Popen)
    failed     = pyqtSignal(int, str)      # (screen_index, error message)

    def __init__(self, screen_index: int, args: list, env: dict,
                 vlc_dir: Path, wait_ms: int = 1000):
        super().__init__()
        self.screen_index = screen_index
        self.args         = args
        self.env          = env
        self.vlc_dir      = vlc_dir
        self.wait_ms      = wait_ms

    def run(self):
        try:
            creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
            process = subprocess.Popen(
                self.args,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                creationflags=creationflags,
                env=self.env,
                cwd=str(self.vlc_dir),
            )

            self.msleep(self.wait_ms)   # wait off the main thread

            if process.poll() is not None:
                _, stderr = process.communicate(timeout=2)
                self.failed.emit(
                    self.screen_index,
                    stderr.decode("utf-8", errors="ignore")[:200],
                )
            else:
                self.started_ok.emit(self.screen_index, process)

        except Exception as e:
            self.failed.emit(self.screen_index, str(e))


# ---------------------------------------------------------------------------
# VideoDownloader
# ---------------------------------------------------------------------------

class VideoDownloader(QThread):
    """Downloads a network video to a local temp file before VLC playback starts."""

    download_complete = pyqtSignal(str, str)  # (original_url, local_path)
    download_failed   = pyqtSignal(str, str)  # (original_url, error_message)

    def __init__(self, url: str):
        super().__init__()
        self.url        = url
        self._cancelled = False
        self._temp_path: Optional[Path] = None

    def run(self):
        try:
            ext = Path(_urlparse(self.url).path).suffix
            if not ext or len(ext) > 5:
                ext = ".mp4"

            fd, raw_path = tempfile.mkstemp(suffix=ext, prefix="bambi_video_")
            os.close(fd)
            self._temp_path = Path(raw_path)

            req = urllib.request.Request(self.url, headers={"User-Agent": "Mozilla/5.0"})
            CHUNK = 1 << 18  # 256 KB

            with urllib.request.urlopen(req, timeout=60) as resp:
                with open(raw_path, "wb") as fh:
                    while not self._cancelled:
                        chunk = resp.read(CHUNK)
                        if not chunk:
                            break
                        fh.write(chunk)

            if self._cancelled:
                self._cleanup_temp()
                return

            logger.info(f"Video downloaded to {raw_path}")
            self.download_complete.emit(self.url, raw_path)

        except Exception as e:
            self._cleanup_temp()
            if not self._cancelled:
                logger.error(f"Video download failed: {e}")
                self.download_failed.emit(self.url, str(e))

    def cancel(self):
        self._cancelled = True

    def _cleanup_temp(self):
        if self._temp_path and self._temp_path.exists():
            try:
                self._temp_path.unlink()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# VLCController
# ---------------------------------------------------------------------------

class VLCController(QObject):
    """Controls a single VLC instance with an internal playback queue."""

    process_ended      = pyqtSignal(int)
    error_occurred     = pyqtSignal(str)
    queue_empty        = pyqtSignal(int)
    next_video_started = pyqtSignal(int, str)

    def __init__(self, screen_index: int, settings: Dict[str, Any] = None):
        super().__init__()
        self.screen_index   = screen_index
        self.settings       = settings or {}
        self.volume         = self.settings.get("volume", 256)
        self.no_audio       = (screen_index > 0)

        self._process: Optional[subprocess.Popen]          = None
        self._playlist_file: Optional[Path]                = None
        self._queue: List[str]                             = []
        self._is_playing                                   = False
        self._mutex                                        = QMutex()
        self._monitor_thread: Optional[VLCProcessMonitor]  = None
        self._starter_thread: Optional[VLCProcessStarter]  = None
        self._current_url: Optional[str]                   = None
        self._fallback_attempted                           = False
        self._lock_client                                  = LockClient()

    # ------------------------------------------------------------------
    # Public interface
    # ------------------------------------------------------------------

    def start(self, initial_url: str = None) -> bool:
        with QMutexLocker(self._mutex):
            if initial_url:
                self._queue.append(initial_url)
            if not self._queue:
                logger.warning(f"Screen {self.screen_index}: No URL to play")
                return False
            return self._start_playback(self._queue[0])

    def add_to_queue(self, url: str):
        with QMutexLocker(self._mutex):
            self._queue.append(url)
            logger.info(
                f"Screen {self.screen_index}: Added to queue ({len(self._queue)} total)"
            )
            if not self._is_playing:
                self._start_playback(self._queue[0])

    def skip(self):
        with QMutexLocker(self._mutex):
            if self._process and self._process.poll() is None:
                logger.info(f"Screen {self.screen_index}: Skipping current video")
                self._process.kill()
                time.sleep(0.2)

    def clear_queue(self):
        with QMutexLocker(self._mutex):
            self._queue.clear()
            logger.info(f"Screen {self.screen_index}: Queue cleared")

    def stop(self):
        with QMutexLocker(self._mutex):
            if self._monitor_thread and self._monitor_thread.isRunning():
                self._monitor_thread.stop()
                self._monitor_thread.wait(500)
            if self._process and self._process.poll() is None:
                self._process.terminate()
                time.sleep(0.3)
                if self._process.poll() is None:
                    self._process.kill()
            self._is_playing  = False
            self._current_url = None
            self._queue.clear()
            logger.info(f"Screen {self.screen_index}: Stopped")

    @property
    def is_playing(self) -> bool:
        return self._is_playing

    @property
    def queue_size(self) -> int:
        return len(self._queue)

    @property
    def current_url(self) -> Optional[str]:
        return self._current_url

    # ------------------------------------------------------------------
    # Internal launch helpers
    # ------------------------------------------------------------------

    def _build_env(self, vlc_dir: Path, plugin_path: Optional[str]) -> dict:
        env = os.environ.copy()
        if plugin_path:
            env["VLC_PLUGIN_PATH"] = plugin_path
        env["PATH"] = str(vlc_dir) + ";" + env.get("PATH", "")
        return env

    def _start_playback(self, url: str) -> bool:
        """
        Launch VLC asynchronously. Returns True optimistically; the real
        outcome arrives via _on_starter_ok / _on_starter_failed once the
        background VLCProcessStarter thread finishes its liveness wait.
        """
        vlc_path = find_vlc()
        if not vlc_path:
            self.error_occurred.emit("VLC not found")
            return False

        vlc_dir     = Path(vlc_path).parent
        plugin_path = get_vlc_plugin_path(vlc_path)

        self._current_url        = url
        self._fallback_attempted = False

        args = [
            vlc_path,
            "--play-and-exit",
            "--fullscreen",
            "--video-on-top",
            "--no-video-title-show",
            "--no-keyboard-events",
            "--no-mouse-events",
            "--key-toggle-fullscreen", "0",
            "--key-leave-fullscreen",  "0",
            "--key-quit",              "0",
            "--key-play-pause",        "0",
            "--key-stop",              "0",
            "--global-key-quit",       "0",
            "--no-one-instance",
            "--qt-fullscreen-screennumber", str(self.screen_index),
            f"--volume={self.volume}",
            "--no-qt-privacy-ask",
            "--no-qt-error-dialogs",
            "--ignore-config",
        ]

        # Extra buffering for network streams so VLC doesn't stall on startup
        if is_network_stream(url):
            args += ["--network-caching", "5000", "--live-caching", "5000"]

        if plugin_path:
            args.extend(["--plugin-path", plugin_path])
            logger.info(f"Using plugin path: {plugin_path}")
        if self.no_audio:
            args.append("--no-audio")
        args.append(url)

        logger.info(f"Screen {self.screen_index}: Launching VLC for {url[:80]}…")

        self._starter_thread = VLCProcessStarter(
            self.screen_index, args,
            self._build_env(vlc_dir, plugin_path),
            vlc_dir,
            wait_ms=startup_wait_ms(url),
        )
        self._starter_thread.started_ok.connect(self._on_starter_ok)
        self._starter_thread.failed.connect(self._on_starter_failed)
        self._starter_thread.start()
        return True

    def _start_with_playlist_single(self, url: str) -> bool:
        """Fallback: write an M3U and re-launch VLC asynchronously."""
        vlc_path = find_vlc()
        if not vlc_path:
            return False

        vlc_dir     = Path(vlc_path).parent
        plugin_path = get_vlc_plugin_path(vlc_path)

        playlist = Path(tempfile.gettempdir()) / f"bambi_playlist_{self.screen_index}.m3u"
        self._playlist_file = playlist
        with open(playlist, "w", encoding="utf-8") as f:
            f.write("#EXTM3U\n")
            f.write(f"{url}\n")

        args = [
            vlc_path, str(playlist),
            "--play-and-exit", "--fullscreen", "--video-on-top",
            "--no-video-title-show",
            f"--volume={self.volume}",
            "--ignore-config",
        ]

        if is_network_stream(url):
            args += ["--network-caching", "5000", "--live-caching", "5000"]

        if plugin_path:
            args.extend(["--plugin-path", plugin_path])
        if self.no_audio:
            args.append("--no-audio")

        logger.info(
            f"Screen {self.screen_index}: Trying playlist fallback for {url[:80]}…"
        )

        self._starter_thread = VLCProcessStarter(
            self.screen_index, args,
            self._build_env(vlc_dir, plugin_path),
            vlc_dir,
            wait_ms=startup_wait_ms(url),
        )
        self._starter_thread.started_ok.connect(self._on_playlist_starter_ok)
        self._starter_thread.failed.connect(self._on_starter_failed)
        self._starter_thread.start()
        return True

    # ------------------------------------------------------------------
    # Starter signal handlers  (delivered to the Qt main thread)
    # ------------------------------------------------------------------

    def _on_starter_ok(self, screen_index: int, process):
        """Primary launch confirmed – VLC is alive."""
        self._process    = process
        self._is_playing = True

        if self.settings.get("click_through", False) or self.settings.get("opacity", 100) < 100:
            QTimer.singleShot(1000, self._apply_window_properties)

        self._monitor_thread = VLCProcessMonitor(screen_index, process)
        self._monitor_thread.process_ended.connect(self._on_process_ended)
        self._monitor_thread.start()

        duration = VLCController.get_media_duration(self._current_url)
        self._lock_client.lock((duration + 60) / 60 if duration is not None else 100)
        logger.info(f"Screen {screen_index}: VLC playback confirmed")

    def _on_playlist_starter_ok(self, screen_index: int, process):
        """Playlist-fallback launch confirmed – VLC is alive."""
        self._process    = process
        self._is_playing = True

        self._monitor_thread = VLCProcessMonitor(screen_index, process)
        self._monitor_thread.process_ended.connect(self._on_process_ended)
        self._monitor_thread.start()

        duration = VLCController.get_media_duration(self._current_url)
        self._lock_client.lock((duration + 60) / 60 if duration is not None else 100)
        logger.info(f"Screen {screen_index}: VLC confirmed (playlist fallback)")

    def _on_starter_failed(self, screen_index: int, error_msg: str):
        """VLC exited immediately after launch."""
        logger.error(f"Screen {screen_index}: VLC exited quickly: {error_msg}")

        url = self._current_url
        if url and not self._fallback_attempted:
            self._fallback_attempted = True
            self._start_with_playlist_single(url)
        else:
            logger.error(f"Screen {screen_index}: Playlist fallback also failed")
            self.error_occurred.emit(
                f"VLC failed to start on screen {screen_index}: {error_msg}"
            )

    # ------------------------------------------------------------------
    # Process-ended handler
    # ------------------------------------------------------------------

    def _on_process_ended(self, screen_index: int):
        """Handle VLC process end – auto-play next queued item if available."""
        logger.info(f"VLC process ended for screen {screen_index}")
        self._lock_client.unlock();
        with QMutexLocker(self._mutex):
            self._is_playing  = False
            self._current_url = None

            if self._playlist_file and self._playlist_file.exists():
                try:
                    self._playlist_file.unlink()
                except Exception:
                    pass

            if self._queue:
                self._queue.pop(0)
                logger.info(
                    f"Screen {screen_index}: Finished playing, "
                    f"{len(self._queue)} remaining in queue"
                )

            if self._queue:
                next_url = self._queue[0]
                logger.info(f"Screen {screen_index}: Auto-playing next in queue")
                success = self._start_playback(next_url)
                if success:
                    self.next_video_started.emit(screen_index, next_url)
                else:
                    logger.error(f"Screen {screen_index}: Failed to start next video")
                    self._queue.clear()
                    self.process_ended.emit(screen_index)
                    self.queue_empty.emit(screen_index)
            else:
                logger.info(f"Screen {screen_index}: Queue empty, playback finished")
                self.process_ended.emit(screen_index)
                self.queue_empty.emit(screen_index)

    # ------------------------------------------------------------------
    # Utility
    # ------------------------------------------------------------------

    @staticmethod
    def get_media_duration(url: str) -> Optional[float]:
        """Return media duration in seconds via ffprobe, or None on error."""
        try:
            result = subprocess.run(
                ["ffprobe", "-v", "quiet", "-print_format", "json", "-show_format", url],
                capture_output=True, text=True, timeout=10,
            )
            data = json.loads(result.stdout)
            return float(data["format"]["duration"])
        except Exception as e:
            logger.warning(f"Could not get duration for {url}: {e}")
            return None

    def _apply_window_properties(self):
        """Apply window transparency and click-through (Windows only)."""
        try:
            import win32gui
            import win32con

            def find_vlc_window():
                def callback(hwnd, windows):
                    if win32gui.IsWindowVisible(hwnd):
                        if "VLC" in win32gui.GetWindowText(hwnd):
                            windows.append(hwnd)
                            return False
                    return True
                windows = []
                win32gui.EnumWindows(callback, windows)
                return windows[0] if windows else None

            hwnd = find_vlc_window()
            if hwnd:
                current_style = win32gui.GetWindowLong(hwnd, win32con.GWL_EXSTYLE)
                opacity = self.settings.get("opacity", 100)

                if opacity < 100:
                    alpha     = int(opacity * 255 / 100)
                    new_style = current_style | win32con.WS_EX_LAYERED
                    win32gui.SetWindowLong(hwnd, win32con.GWL_EXSTYLE, new_style)
                    win32gui.SetLayeredWindowAttributes(hwnd, 0, alpha, win32con.LWA_ALPHA)

                if self.settings.get("click_through", False):
                    new_style = (
                        current_style | win32con.WS_EX_TRANSPARENT | win32con.WS_EX_LAYERED
                    )
                    win32gui.SetWindowLong(hwnd, win32con.GWL_EXSTYLE, new_style)

                win32gui.SetWindowPos(
                    hwnd, win32con.HWND_TOPMOST, 0, 0, 0, 0,
                    win32con.SWP_NOMOVE | win32con.SWP_NOSIZE | win32con.SWP_NOACTIVATE,
                )
                logger.info(f"Window properties applied – opacity: {opacity}%")

        except Exception as e:
            logger.error(f"Failed to apply window properties: {e}")


# ---------------------------------------------------------------------------
# SeamlessPlaybackManager
# ---------------------------------------------------------------------------

class SeamlessPlaybackManager(QObject):
    """Manages VLC instances across multiple monitors with seamless queuing."""

    all_finished       = pyqtSignal()
    error_occurred     = pyqtSignal(str)
    queue_updated      = pyqtSignal(int, int)
    next_video_started = pyqtSignal(int, str)

    def __init__(self, hard_lock: HardLock, settings: Dict[str, Any] = None):
        super().__init__()
        self.hard_lock           = hard_lock
        self.settings            = settings or {}
        self._controllers: Dict[int, VLCController] = {}
        self._active_screens     = 0
        self._lock_applied       = False
        self._audio_manager      = AudioManager()
        self._input_lock_enabled = self.settings.get("input_lock", True)
        self._downloader: Optional[VideoDownloader] = None
        self._pending_monitors: List[int]           = []
        self._temp_video_file: Optional[Path]       = None

    def start_playback(self, url: str, monitors: List[int]) -> bool:
        """
        Start playback on all requested monitors.

        For network streams the video is downloaded to a local temp file first
        so all VLC instances start with a fully-present file rather than racing
        against a remote buffer.  Local file paths skip the download step.

        Each VLC instance is staggered by 500 ms so instances don't race
        over shared Qt interface lock/cache files on startup.

        HardLock polling is deferred until after the last launch has had
        time to complete its VLCProcessStarter liveness wait, so the lock
        never activates before all screens are confirmed running.
        """
        logger.info(f"Starting seamless playback on {len(monitors)} monitor(s)")

        if self.settings.get("mute_other_audio", False):
            self._audio_manager.mute_other_apps()

        if is_network_stream(url):
            logger.info(f"Downloading video before playback: {url[:80]}…")
            self._pending_monitors = monitors
            self._downloader = VideoDownloader(url)
            self._downloader.download_complete.connect(self._on_download_complete)
            self._downloader.download_failed.connect(self._on_download_failed)
            self._downloader.start()
            return True

        return self._launch_vlc(url, monitors)

    def _on_download_complete(self, original_url: str, local_path: str):
        """Video fully downloaded — now launch VLC with the local file."""
        self._temp_video_file = Path(local_path)
        logger.info(f"Download complete, launching VLC with local file: {local_path}")
        self._launch_vlc(local_path, self._pending_monitors)
        self._pending_monitors = []

    def _on_download_failed(self, _original_url: str, error: str):
        """Download failed — fall back to direct streaming so playback still works."""
        logger.warning(
            f"Video download failed ({error}), falling back to direct stream"
        )
        self._launch_vlc(_original_url, self._pending_monitors)
        self._pending_monitors = []

    def _launch_vlc(self, url: str, monitors: List[int]) -> bool:
        """Launch staggered VLC instances on every requested monitor."""
        last_start_ms = 0
        for launch_order, idx in enumerate(monitors):
            controller = VLCController(idx, self.settings)
            controller.process_ended.connect(self._on_process_ended)
            controller.error_occurred.connect(self._on_error)
            controller.queue_empty.connect(self._on_queue_empty)
            controller.next_video_started.connect(self._on_next_video_started)

            self._controllers[idx] = controller
            self._active_screens  += 1

            delay_ms      = launch_order * 500
            last_start_ms = delay_ms
            QTimer.singleShot(delay_ms, lambda u=url, c=controller: c.start(u))

        if self._input_lock_enabled:
            # Begin polling only after the last VLC starter has had time to
            # finish its liveness wait (stagger offset + starter wait + buffer).
            poll_start_delay = last_start_ms + startup_wait_ms(url) + 500
            QTimer.singleShot(poll_start_delay, self._begin_hardlock_polling)
            logger.info(
                f"HardLock polling will begin in {poll_start_delay} ms "
                f"(after all {len(monitors)} launches are in-flight)"
            )
        else:
            logger.info("HardLock disabled by user setting")

        return True

    def _begin_hardlock_polling(self):
        """Start the HardLock readiness poll after all VLC launches are in-flight."""
        self._video_check_attempts = 0
        self._video_check_timer    = QTimer()
        self._video_check_timer.timeout.connect(self._check_video_and_lock)
        self._video_check_timer.start(500)
        logger.info("HardLock polling started")

    def _check_video_and_lock(self):
        """
        Apply HardLock once every controller is settled (playing or failed).

        A controller counts as 'failed' when is_playing is False and
        _process is None — meaning the starter thread gave up entirely and
        the controller will never become playing on its own.
        """
        self._video_check_attempts += 1

        expected  = len(self._controllers)
        confirmed = 0
        failed    = 0

        for c in self._controllers.values():
            if c.is_playing and c._process and c._process.poll() is None:
                confirmed += 1
            elif not c.is_playing and c._process is None:
                failed += 1

        settled = confirmed + failed
        logger.info(
            f"HardLock check: {confirmed} playing, {failed} failed, "
            f"{settled}/{expected} settled (attempt {self._video_check_attempts})"
        )

        if settled >= expected:
            self._video_check_timer.stop()
            self._video_check_timer.deleteLater()
            if confirmed > 0:
                self._apply_hard_lock()
            else:
                logger.error("No screens started successfully – skipping HardLock")
            return

        # ~10 s last-resort timeout
        if self._video_check_attempts > 20:
            self._video_check_timer.stop()
            self._video_check_timer.deleteLater()
            logger.warning(
                f"HardLock polling timeout – {confirmed}/{expected} playing, "
                "applying anyway"
            )
            if confirmed > 0:
                self._apply_hard_lock()

    def _apply_hard_lock(self):
        if not self._lock_applied and self._input_lock_enabled:
            self.hard_lock.lock()
            self._lock_applied = True
            logger.info("HARDLOCK ACTIVE – system input completely blocked")

    def add_to_queue(self, url: str, monitors: List[int]):
        for idx in monitors:
            if idx in self._controllers:
                self._controllers[idx].add_to_queue(url)
                self.queue_updated.emit(idx, self._controllers[idx].queue_size)

    def _on_process_ended(self, screen_index: int):
        logger.info(f"Screen {screen_index}: VLC process ended")
        if screen_index in self._controllers:
            if self._controllers[screen_index].queue_size == 0:
                del self._controllers[screen_index]
                self._active_screens -= 1

        if self._active_screens <= 0:
            self._release_hard_lock()
            self._audio_manager.unmute_other_apps()
            self._cleanup_temp_video()
            self.all_finished.emit()

    def _on_queue_empty(self, screen_index: int):
        logger.info(f"Screen {screen_index}: Queue empty")

    def _on_next_video_started(self, screen_index: int, url: str):
        logger.info(f"Screen {screen_index}: Next video started: {url[:60]}…")
        self.next_video_started.emit(screen_index, url)

    def _release_hard_lock(self):
        if self._lock_applied:
            self.hard_lock.unlock()
            self._lock_applied = False
            logger.info("HardLock released – system input restored")

    def _on_error(self, msg: str):
        logger.error(f"VLC error: {msg}")
        self.error_occurred.emit(msg)

    def skip_all(self):
        for c in self._controllers.values():
            c.skip()

    def _cleanup_temp_video(self):
        if self._temp_video_file and self._temp_video_file.exists():
            try:
                self._temp_video_file.unlink()
                logger.info(f"Deleted temp video: {self._temp_video_file}")
            except Exception as e:
                logger.warning(f"Could not delete temp video: {e}")
            self._temp_video_file = None

    def stop_all(self):
        if self._downloader and self._downloader.isRunning():
            self._downloader.cancel()
            self._downloader.wait(3000)
        for c in self._controllers.values():
            c.stop()
        self._controllers.clear()
        self._active_screens = 0
        self._release_hard_lock()
        self._audio_manager.unmute_other_apps()
        self._cleanup_temp_video()

    def clear_queue(self):
        for c in self._controllers.values():
            c.clear_queue()

    @property
    def is_playing(self) -> bool:
        return self._active_screens > 0

    @property
    def total_queue_size(self) -> int:
        return sum(c.queue_size for c in self._controllers.values())


# ---------------------------------------------------------------------------
# QueuedVideo
# ---------------------------------------------------------------------------

@dataclass
class QueuedVideo:
    url: str
    settings: Dict[str, Any]


# ---------------------------------------------------------------------------
# VideoPlayer  (top-level public API)
# ---------------------------------------------------------------------------

class VideoPlayer(QObject):
    """Main video player with seamless multi-monitor queue."""

    status_changed = pyqtSignal(bool)
    queue_updated  = pyqtSignal(int)
    error_occurred = pyqtSignal(str)

    def __init__(self, hard_lock: HardLock):
        super().__init__()
        self.hard_lock = hard_lock

        self._manager: Optional[SeamlessPlaybackManager] = None
        self._is_playing                                 = False
        self._started_at: float                          = 0.0
        self._current_monitors: List[int]                = []
        self._length_timers: List[QTimer]                = []

        from PyQt6.QtCore import QSettings
        s = QSettings("BambiBrowser", "Settings")

        self._input_lock         = s.value("hardlock",      True,  type=bool)
        self._mute_other_audio   = False
        self._click_through      = s.value("click_through", False, type=bool)
        self._opacity            = s.value("opacity",       100,   type=int)
        self._multi_monitor      = s.value("multi_monitor", False, type=bool)
        self._selected_monitors: List[int] = []
        self._volume             = s.value("volume",        256,   type=int)

        # Safety limits
        self._max_video_length_enabled    = False
        self._max_video_length_minutes    = 10
        self._max_video_length_action     = "Block & Show Warning"
        self._max_queue_duration_enabled  = False
        self._max_queue_duration_minutes  = 60
        self._max_queue_duration_action   = "Reject New Videos"
        self._total_queue_duration_minutes = 0

        vlc = find_vlc()
        if vlc:
            logger.info(f"VideoPlayer initialized – VLC: {vlc}")
            plugin_path = get_vlc_plugin_path(vlc)
            logger.info(
                f"Plugin path: {plugin_path or 'not found'}  |  "
                f"input_lock={self._input_lock}  volume={self._volume}"
            )
        else:
            logger.error("VLC not found!")

    # ------------------------------------------------------------------
    # Properties
    # ------------------------------------------------------------------

    @property
    def is_playing(self) -> bool:
        return self._is_playing

    @property
    def vlc_available(self) -> bool:
        return find_vlc() is not None

    @property
    def queue_size(self) -> int:
        return self._manager.total_queue_size if self._manager else 0

    @property
    def settings(self) -> dict:
        return {
            "input_lock":                  self._input_lock,
            "mute_other_audio":            self._mute_other_audio,
            "click_through":               self._click_through,
            "opacity":                     self._opacity,
            "multi_monitor":               self._multi_monitor,
            "selected_monitors":           self._selected_monitors.copy(),
            "volume":                      self._volume,
            "max_video_length_enabled":    self._max_video_length_enabled,
            "max_video_length_minutes":    self._max_video_length_minutes,
            "max_video_length_action":     self._max_video_length_action,
            "max_queue_duration_enabled":  self._max_queue_duration_enabled,
            "max_queue_duration_minutes":  self._max_queue_duration_minutes,
            "max_queue_duration_action":   self._max_queue_duration_action,
        }

    # ------------------------------------------------------------------
    # Settings
    # ------------------------------------------------------------------

    def update_settings(self, **kwargs):
        if "input_lock"        in kwargs:
            self._input_lock = bool(kwargs["input_lock"])
        if "mute_other_audio"  in kwargs:
            self._mute_other_audio = bool(kwargs["mute_other_audio"])
        if "click_through"     in kwargs:
            self._click_through = bool(kwargs["click_through"])
            if self._click_through:
                self._input_lock = False
        if "opacity"           in kwargs:
            self._opacity = max(10, min(100, int(kwargs["opacity"])))
        if "multi_monitor"     in kwargs:
            self._multi_monitor = bool(kwargs["multi_monitor"])
        if "selected_monitors" in kwargs:
            self._selected_monitors = list(kwargs["selected_monitors"])
        if "volume"            in kwargs:
            self._volume = max(0, min(256, int(kwargs["volume"])))
        if "max_video_length_enabled"   in kwargs:
            self._max_video_length_enabled = bool(kwargs["max_video_length_enabled"])
        if "max_video_length_minutes"   in kwargs:
            self._max_video_length_minutes = max(5, int(kwargs["max_video_length_minutes"]))
        if "max_video_length_action"    in kwargs:
            self._max_video_length_action = str(kwargs["max_video_length_action"])
        if "max_queue_duration_enabled" in kwargs:
            self._max_queue_duration_enabled = bool(kwargs["max_queue_duration_enabled"])
        if "max_queue_duration_minutes" in kwargs:
            self._max_queue_duration_minutes = max(30, int(kwargs["max_queue_duration_minutes"]))
        if "max_queue_duration_action"  in kwargs:
            self._max_queue_duration_action = str(kwargs["max_queue_duration_action"])

    # ------------------------------------------------------------------
    # Playback control
    # ------------------------------------------------------------------

    def get_available_monitors(self) -> List[int]:
        return list(range(len(QGuiApplication.screens())))

    def play(self, url: str, **kwargs) -> bool:
        """Play a video or add it to the queue."""
        logger.info(f"play() called with url={url[:80]}…")
        self.update_settings(**kwargs)

        if not self.vlc_available:
            self.error_occurred.emit("VLC not found")
            return False

        monitors = (
            self._selected_monitors or self.get_available_monitors()
            if self._multi_monitor else [0]
        )
        logger.info(f"Using monitors: {monitors}")

        if not self._is_playing:
            self._manager = SeamlessPlaybackManager(self.hard_lock, self.settings)
            self._manager.all_finished.connect(self._on_playback_finished)
            self._manager.error_occurred.connect(self._on_error)
            self._manager.queue_updated.connect(self._on_queue_updated)
            self._manager.next_video_started.connect(self._on_next_video_started)

            if self._manager.start_playback(url, monitors):
                self._is_playing       = True
                self._current_monitors = monitors
                self._started_at       = time.time()
                if self._max_video_length_enabled:
                    self._start_video_length_monitor()
                self.status_changed.emit(True)
                return True
            else:
                self._manager = None
                return False
        else:
            queue_monitors = self._current_monitors or [0]
            logger.info(f"Adding to queue on monitors: {queue_monitors}")
            self._manager.add_to_queue(url, queue_monitors)
            self.queue_updated.emit(self.queue_size)
            return True

    def skip(self):
        if self._manager:
            self._manager.skip_all()

    def stop(self):
        if self._manager:
            self._manager.stop_all()
            self._manager = None
        self._is_playing       = False
        self._current_monitors = []
        for t in self._length_timers:
            t.stop()
        self._length_timers.clear()
        self.status_changed.emit(False)

    def cleanup(self):
        self.stop()

    def get_status(self) -> dict:
        return {
            "playing":       self._is_playing,
            "position_sec":  time.time() - self._started_at if self._is_playing else None,
            "queue_size":    self.queue_size,
            "settings":      self.settings,
            "vlc_available": self.vlc_available,
        }

    # ------------------------------------------------------------------
    # Video-length safety monitor
    # ------------------------------------------------------------------

    def _start_video_length_monitor(self):
        logger.info(
            f"Video length monitor started: {self._max_video_length_minutes}m (±2m)"
        )
        timer = QTimer()
        timer.timeout.connect(lambda: self._check_video_length(timer))
        timer.start(30_000)
        self._length_timers.append(timer)

    def _check_video_length(self, timer: QTimer):
        if not self._is_playing or not self._started_at:
            timer.stop()
            return

        elapsed   = int(time.time() - self._started_at)
        max_sec   = self._max_video_length_minutes * 60
        tolerance = 2 * 60

        if elapsed < 60:
            elapsed_display = f"{elapsed}s"
        else:
            elapsed_display = (
                f"{elapsed // 60}m {elapsed % 60}s"
                if elapsed % 60 else f"{elapsed // 60}m"
            )

        if elapsed > max_sec + tolerance:
            logger.warning(
                f"Video length limit exceeded: {elapsed_display} > "
                f"{self._max_video_length_minutes}m"
            )
            action = self._max_video_length_action
            if action == "Stop Playback":
                self.stop()
                logger.info("Playback stopped due to video length limit")
            elif action == "Auto-Skip Video":
                if self._manager:
                    self._manager.skip_all()
                logger.info("Video skipped due to length limit")
            elif action == "Block & Show Warning":
                self.stop()
                logger.warning("Video blocked: length limit exceeded")
            timer.stop()

    # ------------------------------------------------------------------
    # Internal signal handlers
    # ------------------------------------------------------------------

    def _on_queue_updated(self, screen_index: int, queue_size: int):
        self.queue_updated.emit(self.queue_size)

    def _on_next_video_started(self, screen_index: int, url: str):
        self._started_at = time.time()
        logger.info("Next video started – length monitor reset")

    def _on_playback_finished(self):
        self._is_playing       = False
        self._manager          = None
        self._current_monitors = []
        self.status_changed.emit(False)
        logger.info("Seamless playback finished")

    def _on_error(self, msg: str):
        self.error_occurred.emit(msg)
=======
"""Video player using mpv directly – multi‑screen, sync‑free, with queue support."""

import os
import sys
import time
import logging
import subprocess
import shutil
from pathlib import Path
from typing import Optional, List, Dict, Any
from dataclasses import dataclass
from collections import deque

from PyQt6.QtCore import QObject, pyqtSignal, QTimer
from PyQt6.QtGui import QGuiApplication

from core.hard_lock import HardLock
from core.audio_muter import mute_other_applications, unmute_all_applications, is_audio_muting_available

logger = logging.getLogger("BambiBrowser.Player")

# Windows API for window properties
try:
    import win32gui
    import win32con
    import win32process
    WINDOWS_API = True
except ImportError:
    WINDOWS_API = False
    logger.warning("pywin32 not available – opacity/click‑through disabled")


def get_mpv_path() -> Optional[Path]:
    """Locate mpv executable in bundled folder or system PATH."""
    base = Path(__file__).parent.parent
    candidates = [
        base / "mpv" / "mpv.exe",
        base / "mpv" / "mpv.com",
        base / "mpv.exe",
    ]
    for cand in candidates:
        if cand.exists():
            return cand
    which = shutil.which("mpv.exe")
    return Path(which) if which else None


class MPVProcess(QObject):
    """Manages a single mpv instance on one screen."""
    process_ended = pyqtSignal(int)   # screen_index
    error_occurred = pyqtSignal(str)

    def __init__(self, screen_index: int, settings: Dict[str, Any], mute_secondary_audio: bool = True):
        super().__init__()
        self.screen_index = screen_index
        self.settings = settings
        self.mute_secondary_audio = mute_secondary_audio
        self._process: Optional[subprocess.Popen] = None
        self._is_playing = False
        self._mpv_path = get_mpv_path()

        if not self._mpv_path:
            logger.error(f"mpv.exe not found for screen {screen_index}")

    def _build_command(self, url: str) -> List[str]:
        """Build the mpv command line."""
        cmd = [
            str(self._mpv_path),
            url,
            f"--screen={self.screen_index}",
            "--fullscreen",
            "--ontop",
            "--no-input-default-bindings",
            "--no-input-vo-keyboard",
            "--no-input-cursor",
            "--no-osc",
            "--really-quiet",
            "--user-agent=Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "--referrer=https://hypnotube.com/",
            "--hwdec=auto-safe",
            "--vo=gpu-next",
            "--video-sync=display-resample",
            "--profile=fast",
            "--cache=yes",
            "--cache-secs=2.0",
        ]

        if self.screen_index > 0 and self.mute_secondary_audio:
            cmd.append("--no-audio")
        else:
            volume = self.settings.get('volume', 100)
            percent = min(100, int(volume * 100 / 256))
            cmd.append(f"--volume={percent}")

        return cmd

    def start(self, url: str) -> bool:
        """Launch mpv."""
        if not self._mpv_path:
            self.error_occurred.emit("mpv.exe not found")
            return False

        cmd = self._build_command(url)
        try:
            creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
            self._process = subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=creationflags
            )
            self._is_playing = True
            logger.info(f"Screen {self.screen_index}: mpv started (PID {self._process.pid})")

            if WINDOWS_API and (self.settings.get('click_through') or self.settings.get('opacity', 100) < 100):
                QTimer.singleShot(800, self._apply_window_properties)

            QTimer.singleShot(500, self._check_process)
            return True
        except Exception as e:
            logger.error(f"Failed to start mpv: {e}")
            self.error_occurred.emit(str(e))
            return False

    def _check_process(self):
        if self._process is None:
            return
        if self._process.poll() is not None:
            self._is_playing = False
            self.process_ended.emit(self.screen_index)
        else:
            QTimer.singleShot(500, self._check_process)

    def _apply_window_properties(self):
        if not WINDOWS_API or not self._process:
            return
        try:
            def enum_callback(hwnd, windows):
                if win32gui.IsWindowVisible(hwnd) and win32gui.GetClassName(hwnd) == "mpv":
                    _, pid = win32process.GetWindowThreadProcessId(hwnd)
                    if pid == self._process.pid:
                        windows.append(hwnd)
                return True

            windows = []
            win32gui.EnumWindows(enum_callback, windows)
            if windows:
                hwnd = windows[0]
                style = win32gui.GetWindowLong(hwnd, win32con.GWL_EXSTYLE)
                opacity = self.settings.get('opacity', 100)
                if opacity < 100:
                    alpha = int(opacity * 255 / 100)
                    win32gui.SetWindowLong(hwnd, win32con.GWL_EXSTYLE, style | win32con.WS_EX_LAYERED)
                    win32gui.SetLayeredWindowAttributes(hwnd, 0, alpha, win32con.LWA_ALPHA)
                if self.settings.get('click_through'):
                    win32gui.SetWindowLong(hwnd, win32con.GWL_EXSTYLE,
                                           style | win32con.WS_EX_TRANSPARENT | win32con.WS_EX_LAYERED)
                win32gui.SetWindowPos(hwnd, win32con.HWND_TOPMOST, 0, 0, 0, 0,
                                      win32con.SWP_NOMOVE | win32con.SWP_NOSIZE | win32con.SWP_NOACTIVATE)
            else:
                QTimer.singleShot(500, self._apply_window_properties)
        except Exception as e:
            logger.debug(f"Window properties error: {e}")

    def stop(self):
        if self._process and self._process.poll() is None:
            self._process.terminate()
            try:
                self._process.wait(2)
            except:
                self._process.kill()
        self._process = None
        self._is_playing = False

    @property
    def is_playing(self) -> bool:
        return self._process is not None and self._process.poll() is None

    def cleanup(self):
        self.stop()


class SeamlessPlaybackManager(QObject):
    """Manages multiple mpv instances across screens for a single video."""
    all_finished = pyqtSignal()
    error_occurred = pyqtSignal(str)

    def __init__(self, hard_lock: HardLock, settings: Dict[str, Any]):
        super().__init__()
        self.hard_lock = hard_lock
        self.settings = settings
        self._players: Dict[int, MPVProcess] = {}
        self._active_screens = 0
        self._lock_applied = False
        self._input_lock_enabled = settings.get("input_lock", True)
        self._mute_other_audio = settings.get("mute_other_audio", False)
        self._audio_muted = False

    def start_playback(self, url: str, monitors: List[int]) -> bool:
        if not monitors:
            return False

        self._players.clear()
        self._active_screens = len(monitors)

        for screen in monitors:
            mute_secondary = screen > 0
            player = MPVProcess(
                screen,
                self.settings,
                mute_secondary_audio=mute_secondary
            )
            player.process_ended.connect(self._on_process_ended)
            player.error_occurred.connect(self._on_error)
            if not player.start(url):
                self.stop_all()
                return False
            self._players[screen] = player

        if self._input_lock_enabled:
            QTimer.singleShot(1000, self._apply_hard_lock)

        if self._mute_other_audio and is_audio_muting_available():
            if mute_other_applications():
                self._audio_muted = True
                logger.info("System audio muted for other applications")
            else:
                logger.warning("Failed to mute other applications")

        return True

    def _apply_hard_lock(self):
        if not self._lock_applied and self._input_lock_enabled:
            for player in self._players.values():
                if player.is_playing:
                    self.hard_lock.lock()
                    self._lock_applied = True
                    logger.info("🔒 HARDLOCK ACTIVE")
                    return
            QTimer.singleShot(500, self._apply_hard_lock)

    def _on_process_ended(self, screen_index: int):
        logger.info(f"Screen {screen_index} finished")
        self._active_screens -= 1
        if self._active_screens <= 0:
            self._release_hard_lock()
            self._restore_audio()
            self.all_finished.emit()

    def _release_hard_lock(self):
        if self._lock_applied:
            self.hard_lock.unlock()
            self._lock_applied = False

    def _restore_audio(self):
        if self._audio_muted:
            if unmute_all_applications():
                self._audio_muted = False
                logger.info("System audio restored")
            else:
                logger.warning("Failed to restore audio")

    def _on_error(self, msg: str):
        logger.error(f"MPV error: {msg}")
        self.error_occurred.emit(msg)

    def skip_all(self):
        for player in self._players.values():
            player.stop()
        self._players.clear()
        self._active_screens = 0
        self._release_hard_lock()
        self._restore_audio()

    def stop_all(self):
        self.skip_all()

    @property
    def is_playing(self) -> bool:
        return self._active_screens > 0


# ----- VideoPlayer with queue -----

@dataclass
class QueuedVideo:
    url: str
    settings: Dict[str, Any]
    duration_seconds: Optional[int] = None  # estimated duration, if known


class VideoPlayer(QObject):
    status_changed = pyqtSignal(bool)
    queue_updated = pyqtSignal(int)
    error_occurred = pyqtSignal(str)

    def __init__(self, hard_lock: HardLock):
        super().__init__()
        self.hard_lock = hard_lock
        self._manager: Optional[SeamlessPlaybackManager] = None
        self._is_playing = False
        self._started_at = 0.0
        self._current_monitors: List[int] = []

        # Queue
        self._queue: deque[QueuedVideo] = deque()
        self._current_video: Optional[QueuedVideo] = None
        self._queue_duration_total = 0  # total duration of queued videos (excluding current)

        # Load settings
        from PyQt6.QtCore import QSettings
        settings = QSettings("BambiBrowser", "Settings")

        self._input_lock = settings.value("hardlock", True, type=bool)
        self._mute_other_audio = False
        self._click_through = settings.value("click_through", False, type=bool)
        self._opacity = settings.value("opacity", 100, type=int)
        self._multi_monitor = settings.value("multi_monitor", False, type=bool)
        self._selected_monitors: List[int] = []
        self._volume = settings.value("volume", 256, type=int)

        self._max_video_length_enabled = False
        self._max_video_length_minutes = 10
        self._max_video_length_action = "Block & Show Warning"
        self._max_queue_duration_enabled = False
        self._max_queue_duration_minutes = 60
        self._max_queue_duration_action = "Reject New Videos"

        if not get_mpv_path():
            logger.error("mpv.exe not found – playback unavailable")
        else:
            logger.info("VideoPlayer initialized (mpv direct with queue)")

    # ---------- Properties ----------
    @property
    def is_playing(self) -> bool:
        return self._is_playing

    @property
    def queue_size(self) -> int:
        return len(self._queue)

    @property
    def queue_duration(self) -> int:
        return self._queue_duration_total

    @property
    def vlc_available(self) -> bool:
        return get_mpv_path() is not None

    @property
    def settings(self) -> dict:
        return {
            "input_lock": self._input_lock,
            "mute_other_audio": self._mute_other_audio,
            "click_through": self._click_through,
            "opacity": self._opacity,
            "multi_monitor": self._multi_monitor,
            "selected_monitors": self._selected_monitors.copy(),
            "volume": self._volume,
            "max_video_length_enabled": self._max_video_length_enabled,
            "max_video_length_minutes": self._max_video_length_minutes,
            "max_video_length_action": self._max_video_length_action,
            "max_queue_duration_enabled": self._max_queue_duration_enabled,
            "max_queue_duration_minutes": self._max_queue_duration_minutes,
            "max_queue_duration_action": self._max_queue_duration_action,
        }

    def update_settings(self, **kwargs):
        if "input_lock" in kwargs:
            self._input_lock = bool(kwargs["input_lock"])
        if "mute_other_audio" in kwargs:
            self._mute_other_audio = bool(kwargs["mute_other_audio"])
        if "click_through" in kwargs:
            self._click_through = bool(kwargs["click_through"])
        if "opacity" in kwargs:
            self._opacity = max(10, min(100, int(kwargs["opacity"])))
        if "multi_monitor" in kwargs:
            self._multi_monitor = bool(kwargs["multi_monitor"])
        if "selected_monitors" in kwargs:
            self._selected_monitors = list(kwargs.get("selected_monitors", []))
        if "volume" in kwargs:
            self._volume = max(0, min(256, int(kwargs["volume"])))
        if "max_video_length_enabled" in kwargs:
            self._max_video_length_enabled = bool(kwargs["max_video_length_enabled"])
        if "max_video_length_minutes" in kwargs:
            self._max_video_length_minutes = max(5, int(kwargs["max_video_length_minutes"]))
        if "max_video_length_action" in kwargs:
            self._max_video_length_action = str(kwargs["max_video_length_action"])
        if "max_queue_duration_enabled" in kwargs:
            self._max_queue_duration_enabled = bool(kwargs["max_queue_duration_enabled"])
        if "max_queue_duration_minutes" in kwargs:
            self._max_queue_duration_minutes = max(30, int(kwargs["max_queue_duration_minutes"]))
        if "max_queue_duration_action" in kwargs:
            self._max_queue_duration_action = str(kwargs["max_queue_duration_action"])

    def get_available_monitors(self) -> List[int]:
        return list(range(len(QGuiApplication.screens())))

    # ---------- Playback control ----------
    def play(self, url: str, **kwargs) -> bool:
        """Play a video. If already playing, add to queue (unless queue full)."""
        self.update_settings(**kwargs)

        if not self.vlc_available:
            self.error_occurred.emit("mpv.exe not found")
            return False

        # Determine monitors
        if self._multi_monitor:
            monitors = self._selected_monitors or self.get_available_monitors()
        else:
            monitors = [0]

        # Get duration for queue management (optional)
        duration = None
        if self._max_video_length_enabled or self._max_queue_duration_enabled:
            from core.duration_helper import estimate_video_duration
            dur, _ = estimate_video_duration(url)
            duration = dur

        # Check video length limit (for current video only)
        if self._max_video_length_enabled and duration is not None:
            max_sec = self._max_video_length_minutes * 60
            if duration > max_sec:
                action = self._max_video_length_action
                if action == "Block & Show Warning":
                    self.error_occurred.emit(f"Video too long: {duration//60}m > {self._max_video_length_minutes}m")
                    return False
                elif action == "Auto-Skip Video":
                    logger.info(f"Skipping long video: {duration//60}m > {max_sec//60}m")
                    return True  # pretend success, but we skip
                elif action == "Stop Playback":
                    self.stop()
                    self.error_occurred.emit(f"Stopped playback: video exceeds {self._max_video_length_minutes}m")
                    return False
                # Warn & Allow: fall through

        # Queue duration check
        if self._max_queue_duration_enabled and self._is_playing:
            new_duration = duration or 60  # assume 1 min if unknown
            if self._queue_duration_total + new_duration > self._max_queue_duration_minutes * 60:
                action = self._max_queue_duration_action
                if action == "Reject New Videos":
                    self.error_occurred.emit("Queue duration limit reached")
                    return False
                elif action == "Stop Playback":
                    self.stop()
                    self.error_occurred.emit("Playback stopped: queue duration limit exceeded")
                    return False
                elif action == "Clear Queue":
                    self.clear_queue()
                # Warn Only: continue

        # Create QueuedVideo
        qv = QueuedVideo(url=url, settings=kwargs.copy(), duration_seconds=duration)

        if not self._is_playing:
            return self._start_playback(qv, monitors)
        else:
            # Add to queue
            self._queue.append(qv)
            if duration:
                self._queue_duration_total += duration
            logger.info(f"Added to queue: {url[:60]}... (queue size {self.queue_size}, total duration {self.queue_duration}s)")
            self.queue_updated.emit(self.queue_size)
            return True

    def _start_playback(self, qv: QueuedVideo, monitors: List[int]) -> bool:
        """Start playing a QueuedVideo with given monitors."""
        if self._manager is not None:
            self._manager.stop_all()
            self._manager = None

        self._current_video = qv
        self._current_monitors = monitors

        self._manager = SeamlessPlaybackManager(self.hard_lock, self.settings)
        self._manager.all_finished.connect(self._on_playback_finished)
        self._manager.error_occurred.connect(self._on_error)

        success = self._manager.start_playback(qv.url, monitors)
        if success:
            self._is_playing = True
            self._started_at = time.time()
            self.status_changed.emit(True)
            self.queue_updated.emit(self.queue_size)
            return True
        else:
            self._manager = None
            return False

    def _on_playback_finished(self):
        """Called when the current video finishes."""
        self._is_playing = False
        self._current_video = None

        if self._queue:
            next_qv = self._queue.popleft()
            if next_qv.duration_seconds:
                self._queue_duration_total -= next_qv.duration_seconds
            # Start it
            self._start_playback(next_qv, self._current_monitors)
        else:
            self._manager = None
            self._current_monitors = []
            self.status_changed.emit(False)
            self.queue_updated.emit(0)
            logger.info("Playback finished (queue empty)")

    def _on_error(self, msg: str):
        self.error_occurred.emit(msg)

    def skip(self):
        """Skip current video and move to next in queue."""
        if self._manager:
            self._manager.skip_all()  # triggers _on_playback_finished
        else:
            self.stop()

    def stop(self):
        """Stop all playback and clear queue."""
        if self._manager:
            self._manager.stop_all()
            self._manager = None
        self._is_playing = False
        self._current_video = None
        self._current_monitors = []
        self._queue.clear()
        self._queue_duration_total = 0
        self.status_changed.emit(False)
        self.queue_updated.emit(0)
        logger.info("Playback stopped, queue cleared")

    def clear_queue(self):
        """Clear the queue without stopping current video."""
        self._queue.clear()
        self._queue_duration_total = 0
        self.queue_updated.emit(0)
        logger.info("Queue cleared")

    def cleanup(self):
        self.stop()

    def get_status(self) -> dict:
        return {
            "playing": self._is_playing,
            "position_sec": time.time() - self._started_at if self._is_playing else None,
            "queue_size": self.queue_size,
            "queue_duration_sec": self.queue_duration,
            "settings": self.settings,
            "vlc_available": self.vlc_available,
        }
>>>>>>> main
