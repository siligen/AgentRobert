"""Headless GUI Verification Skill - Utilities.

Provides:
    - ``verify_trace_integrity``: golden-master comparison of interaction traces
      (returns a result object exposing ``.is_match``).
    - ``check_virtual_environment``: robust detection of whether the current
      process runs inside a Python virtual environment (venv / virtualenv / conda).
    - ``enforce_virtual_environment``: startup guard that alerts the user (via
      tkinter.messagebox when a display is available, stderr otherwise) and exits
      the application unless running inside a virtual environment. Bypass with
      ``HEADLESS_GUI_SKIP_VENV_CHECK=1`` (for CI / smoke tests).

All third-party GUI/automation imports (pyautogui, selenium, tkinter) are lazy
and optional so this module never crashes when they are absent.
"""

from __future__ import annotations

import json
import os
import sys
import threading
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

__all__ = [
    "TraceVerificationResult",
    "verify_trace_integrity",
    "check_virtual_environment",
    "enforce_virtual_environment",
]

VENV_BYPASS_ENV_VAR = "HEADLESS_GUI_SKIP_VENV_CHECK"

# Wall-clock watchdog for the (blocking-modal) tkinter warning dialog: if the
# dialog has not been dismissed within this many seconds, treat it as a Tk
# failure and fall through to the stderr fallback so headless/CI runs always
# terminate instead of hanging.
VENV_ALERT_TIMEOUT_SEC = 10


# ---------------------------------------------------------------------------
# Golden-master trace verification
# ---------------------------------------------------------------------------


@dataclass
class TraceVerificationResult:
    """Result of comparing a runtime trace against a golden-master trace.

    Attributes:
        is_match: True when the runtime trace matches the golden master.
        mismatches: Human-readable descriptions of every difference found.
        total_events: Number of events in the runtime trace.
        golden_total_events: Number of events in the golden trace (0 if unreadable).
        error: Optional fatal error message (e.g., missing golden file).
    """

    is_match: bool
    mismatches: List[str] = field(default_factory=list)
    total_events: int = 0
    golden_total_events: int = 0
    error: Optional[str] = None


def _load_trace(path: str) -> List[Dict[str, Any]]:
    """Load a trace JSON file, normalizing 'coords' entries to lists.

    JSON cannot represent Python tuples, so coordinates serialized from a
    session trace arrive as lists. Normalizing both sides here keeps the
    comparison stable regardless of whether events came from memory or disk.
    """
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    if isinstance(data, dict) and "events" in data:
        data = data["events"]
    if not isinstance(data, list):
        raise ValueError(f"Trace file {path!r} does not contain a list of events")
    normalized: List[Dict[str, Any]] = []
    for event in data:
        if not isinstance(event, dict):
            raise ValueError(f"Trace file {path!r} contains a non-object event")
        event = dict(event)
        if "coords" in event and event["coords"] is not None:
            event["coords"] = list(event["coords"])
        normalized.append(event)
    return normalized


def verify_trace_integrity(
    current_trace: str,
    golden_trace: str,
    ignore_timestamps: bool = True,
) -> TraceVerificationResult:
    """Compare a runtime interaction trace against a golden-master trace.

    Args:
        current_trace: Path to the newly recorded ``session_trace.json``.
        golden_trace: Path to the known-good reference trace.
        ignore_timestamps: When True (default), per-event timestamps are not
            compared so traces remain stable across runs.

    Returns:
        A :class:`TraceVerificationResult`. ``result.is_match`` is True only
        when both traces load and every event matches. Missing/unreadable
        files never raise; they yield ``is_match=False`` with ``error`` set.
    """
    try:
        current = _load_trace(current_trace)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        return TraceVerificationResult(
            is_match=False,
            error=f"Failed to load current trace {current_trace!r}: {exc}",
        )

    try:
        golden = _load_trace(golden_trace)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        return TraceVerificationResult(
            is_match=False,
            total_events=len(current),
            error=f"Failed to load golden trace {golden_trace!r}: {exc}",
        )

    mismatches: List[str] = []
    max_len = max(len(current), len(golden))
    for index in range(max_len):
        if index >= len(golden):
            mismatches.append(
                f"event[{index}]: extra event in current trace: {_brief(current[index])}"
            )
            continue
        if index >= len(current):
            mismatches.append(
                f"event[{index}]: missing from current trace "
                f"(golden: {_brief(golden[index])})"
            )
            continue
        cur, gold = current[index], golden[index]
        if not ignore_timestamps:
            if cur.get("timestamp") != gold.get("timestamp"):
                mismatches.append(
                    f"event[{index}]: timestamp differs "
                    f"({cur.get('timestamp')!r} != {gold.get('timestamp')!r})"
                )
        if cur.get("type") != gold.get("type"):
            mismatches.append(
                f"event[{index}]: type differs "
                f"({cur.get('type')!r} != {gold.get('type')!r})"
            )
        for key in ("coords", "key", "text", "button", "path"):
            if key in gold or key in cur:
                if cur.get(key) != gold.get(key):
                    mismatches.append(
                        f"event[{index}]: {key} differs "
                        f"({cur.get(key)!r} != {gold.get(key)!r})"
                    )

    return TraceVerificationResult(
        is_match=not mismatches,
        mismatches=mismatches,
        total_events=len(current),
        golden_total_events=len(golden),
    )


def _brief(event: Dict[str, Any]) -> str:
    """Short single-line representation of an event for mismatch reports."""
    parts = [str(event.get("type", "?"))]
    for key in ("coords", "key", "text", "button", "path"):
        if key in event:
            parts.append(f"{key}={event[key]!r}")
    return " ".join(parts)


# ---------------------------------------------------------------------------
# Virtual environment guard
# ---------------------------------------------------------------------------


def check_virtual_environment() -> bool:
    """Return True when the process runs inside a Python virtual environment.

    Detection is deliberately robust:
        1. ``sys.prefix != sys.base_prefix`` (standard venv/virtualenv signal), OR
        2. the ``VIRTUAL_ENV`` environment variable is set, OR
        3. the ``CONDA_PREFIX`` environment variable is set (conda envs).
    """
    if sys.prefix != sys.base_prefix:
        return True
    if os.environ.get("VIRTUAL_ENV"):
        return True
    if os.environ.get("CONDA_PREFIX"):
        return True
    return False


def enforce_virtual_environment(exit_func=sys.exit) -> None:
    """Startup guard: refuse to run outside a virtual environment.

    Behavior:
        - If ``HEADLESS_GUI_SKIP_VENV_CHECK=1`` is set, returns immediately
          (CI / smoke-test bypass).
        - If already inside a virtual environment, returns immediately.
        - Otherwise shows a standard warning alert dialog
          (``tkinter.messagebox.showwarning`` with an "OK" button) stating the
          application should only be run from a Python virtual environment;
          dismissing the dialog (clicking "OK") exits the application via
          ``sys.exit(1)``.
        - The dialog runs on a background thread guarded by a wall-clock
          watchdog (:data:`VENV_ALERT_TIMEOUT_SEC`). If it has not been
          dismissed in time (e.g. an unreachable blocking-modal dialog on
          macOS Aqua in a headless environment), it is treated as a Tk
          failure and the stderr fallback fires.
        - If no display is available / Tk cannot initialize, falls back to
          printing the alert to stderr and exiting with a non-zero code so
          headless smoke tests never hang.

    Args:
        exit_func: Injectable exit callable (defaults to :func:`sys.exit`),
            kept for testability.
    """
    if os.environ.get(VENV_BYPASS_ENV_VAR) == "1":
        return
    if check_virtual_environment():
        return

    message = (
        "This application should only be run from a Python virtual environment.\n"
        "Please activate a virtual environment and try again."
    )

    # Try the graphical alert first (stdlib tkinter; works on macOS/Windows and
    # on Linux when X is reachable). ``showwarning`` is blocking-modal, so run
    # it on a background thread with a wall-clock watchdog: if the dialog has
    # not been dismissed within ``VENV_ALERT_TIMEOUT_SEC`` (e.g. an unreachable
    # modal on macOS Aqua even without a DISPLAY), treat it as a Tk failure and
    # fall through to the stderr fallback instead of hanging forever.
    try:
        import tkinter
        from tkinter import messagebox

        root = tkinter.Tk()
        root.withdraw()  # No visible main window needed for the alert.

        dialog_dismissed = threading.Event()

        def _show_dialog() -> None:
            try:
                messagebox.showwarning(
                    "Virtual Environment Required",
                    message,
                    type=messagebox.OK,
                )
            except Exception:
                pass  # Swallow: treated as a dialog/Tk failure by the caller.
            finally:
                dialog_dismissed.set()

        dialog_thread = threading.Thread(
            target=_show_dialog,
            name="venv-alert-dialog",
            daemon=True,
        )
        dialog_thread.start()
        dismissed = dialog_dismissed.wait(timeout=VENV_ALERT_TIMEOUT_SEC)

        if dismissed:
            # Dialog dismissed within the timeout -> exit the application.
            # ``destroy()`` must run on the main (Tk-owning) thread.
            try:
                root.destroy()
            except Exception:  # pragma: no cover - best-effort cleanup
                pass
            exit_func(1)
            return
        # Watchdog expired: the dialog is still up (undismissed modal).
        # Degrade gracefully instead of hanging the process.
    except Exception:
        # No DISPLAY / Tk unavailable: degrade gracefully so headless tests
        # fail fast instead of hanging.
        pass

    sys.stderr.write(f"[ALERT] {message}\n")
    sys.stderr.write("[ALERT] No display available for the alert dialog; exiting.\n")
    exit_func(1)