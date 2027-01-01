"""
Linux system audio muting via pactl (PipeWire's PulseAudio-compatible layer,
Fedora KDE's default audio stack) - mute all other applications' audio
streams except our own process.
"""

import logging
import os
import re
import shutil
import subprocess
from typing import Iterable, List, Optional

logger = logging.getLogger("BambiBrowser.AudioMuter")

_PACTL_AVAILABLE = shutil.which("pactl") is not None
if not _PACTL_AVAILABLE:
    logger.warning("pactl not found - system audio muting disabled (install pipewire-pulseaudio or pulseaudio-utils)")


_NEVER_MUTE_ROLES = {"notification", "alert", "event"}


def _list_sink_inputs() -> List[dict]:
    """Parse `pactl list sink-inputs` into a list of {index, pid, muted} dicts."""
    try:
        out = subprocess.run(
            ["pactl", "list", "sink-inputs"],
            capture_output=True, text=True, timeout=3,
        ).stdout
    except Exception as e:
        logger.error(f"pactl list sink-inputs failed: {e}")
        return []

    inputs = []
    current: Optional[dict] = None
    for line in out.splitlines():
        m = re.match(r"Sink Input #(\d+)", line)
        if m:
            if current:
                inputs.append(current)
            current = {"index": int(m.group(1)), "pid": None, "muted": False, "app": "", "role": ""}
            continue
        if current is None:
            continue
        stripped = line.strip()
        role_match = re.match(r'media\.role\s*=\s*"([^"]*)"', stripped)
        if role_match:
            current["role"] = role_match.group(1).lower()
        name_match = re.match(r'application\.(?:name|process\.binary)\s*=\s*"([^"]*)"', stripped)
        if name_match:
            current["app"] += " " + name_match.group(1).lower()
        pid_match = re.match(r'application\.process\.id\s*=\s*"(\d+)"', stripped)
        if pid_match:
            current["pid"] = int(pid_match.group(1))
        elif stripped.startswith("Mute:"):
            current["muted"] = "yes" in stripped
    if current:
        inputs.append(current)
    return inputs


def _descendant_pids(pids: Iterable[int]) -> set:
    """All child/grandchild PIDs of the given PIDs (via /proc)."""
    parent_of = {}
    try:
        for entry in os.listdir("/proc"):
            if not entry.isdigit():
                continue
            try:
                with open(f"/proc/{entry}/stat") as f:
                    parent_of[int(entry)] = int(f.read().rsplit(")", 1)[1].split()[1])
            except (OSError, ValueError, IndexError):
                continue
    except OSError:
        return set()
    found = set()
    frontier = set(pids)
    while frontier:
        children = {p for p, pp in parent_of.items() if pp in frontier and p not in found}
        found |= children
        frontier = children
    return found


def mute_other_applications(keep_pids: Optional[Iterable[int]] = None) -> bool:
    """Mute all playback streams except the specified PID(s).

    Defaults to just the current process's PID - but the current process is
    almost never the one making noise here: mpv runs as a separate child
    subprocess (or one per screen, in multi-monitor mode), each with its own
    PID and its own sink input. Callers that want mpv's own audio to survive
    this sweep must pass its PID(s) explicitly, or this mutes the video
    that's supposed to be playing along with everything else.
    """
    if not _PACTL_AVAILABLE:
        logger.warning("pactl not available - cannot mute other applications")
        return False

    keep_pid_set = {os.getpid()} if keep_pids is None else set(keep_pids)
    keep_pid_set |= _descendant_pids(keep_pid_set)

    muted_count = 0
    for stream in _list_sink_inputs():
        # Notification sounds are short-lived: muting one gets saved by
        # WirePlumber per media.role and then restored on the next
        # notification, after the stream is gone and nothing can unmute it.
        if stream["role"] in _NEVER_MUTE_ROLES:
            if stream["muted"]:
                subprocess.run(
                    ["pactl", "set-sink-input-mute", str(stream["index"]), "0"],
                    capture_output=True, timeout=2, check=False,
                )
            continue
        # mpv's stream may carry a different/missing PID, so also match by name.
        if stream["pid"] in keep_pid_set or "mpv" in stream["app"]:
            if stream["muted"]:
                # A previously saved mute state may have been restored for it.
                subprocess.run(
                    ["pactl", "set-sink-input-mute", str(stream["index"]), "0"],
                    capture_output=True, timeout=2, check=False,
                )
                logger.info(f"Unmuted own sink input #{stream['index']}")
            continue
        try:
            subprocess.run(
                ["pactl", "set-sink-input-mute", str(stream["index"]), "1"],
                capture_output=True, timeout=2, check=False,
            )
            muted_count += 1
            logger.info(f"Muted sink input #{stream['index']} (pid {stream['pid']})")
        except Exception as e:
            logger.debug(f"Could not mute sink input #{stream['index']}: {e}")

    logger.info(f"Muted {muted_count} audio stream(s) (kept PID(s) {sorted(keep_pid_set)})")
    return True


def unmute_all_applications() -> bool:
    """Unmute all currently-muted playback streams."""
    if not _PACTL_AVAILABLE:
        return False

    unmuted_count = 0
    for stream in _list_sink_inputs():
        if not stream["muted"]:
            continue
        try:
            subprocess.run(
                ["pactl", "set-sink-input-mute", str(stream["index"]), "0"],
                capture_output=True, timeout=2, check=False,
            )
            unmuted_count += 1
            logger.info(f"Unmuted sink input #{stream['index']}")
        except Exception as e:
            logger.debug(f"Could not unmute sink input #{stream['index']}: {e}")

    logger.info(f"Unmuted {unmuted_count} audio stream(s)")
    return True


def is_audio_muting_available() -> bool:
    return _PACTL_AVAILABLE
