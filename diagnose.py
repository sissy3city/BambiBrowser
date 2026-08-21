#!/usr/bin/env python3
"""
Standalone diagnostics for BambiBrowser's Linux setup.

Run this to check that mpv, python-evdev, python-uinput, xdotool/wmctrl,
pactl, and 'input' group permissions are all correctly installed and
working - including a real empirical test that each connected monitor
actually receives its own mpv window (this is what catches the
Wayland-vs-XWayland placement bug class, not just "is mpv installed").

Usage:
    python3 diagnose.py             # full check, including monitor test
    python3 diagnose.py --no-monitor-test   # skip the mpv window test
"""

import sys

from core.diagnostics import run_all, worst_status, format_results


def main() -> int:
    include_monitor_test = "--no-monitor-test" not in sys.argv

    print("BambiBrowser Linux setup diagnostics")
    print("=" * 40)

    results = run_all(include_monitor_test=include_monitor_test)
    print(format_results(results))
    print("=" * 40)

    worst = worst_status(results)
    if worst == "pass":
        print("All checks passed.")
        return 0
    elif worst in ("warn", "skip"):
        print("Completed with warnings - see above.")
        return 0
    else:
        print("One or more checks FAILED - see above.")
        return 1


if __name__ == "__main__":
    sys.exit(main())
