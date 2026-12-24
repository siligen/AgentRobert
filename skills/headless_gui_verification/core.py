"""Headless GUI Verification Skill - Core context manager.

Implements ``HeadlessGUIContext`` exactly as documented in SKILL.md:

    with HeadlessGUIContext() as context:
        pyautogui.click(100, 150)
        trace = context.get_trace()
        assert any(e['type'] == 'click' and e['coords'] == (100, 150) for e in trace)

Features:
    - Virtual display management via ``pyvirtualdisplay`` (Xvfb, display :99).
      If Xvfb cannot start, the context automatically degrades to
      **Pure Mocking Mode** (no display; inputs still intercepted and logged).
    - Monkey-patching of PyAutoGUI / Selenium when they are importable;
      both are imported lazily with try/except ImportError so nothing crashes
      when they are absent.
    - Interaction tracing into ``session_trace.json`` (timestamped event log).
    - Visual snapshotting via a Pillow screenshot when a display exists.
    - Startup virtual-environment guard (``check_virtual_environment`` /
      ``enforce_virtual_environment`` in ``utils.py``); bypass with
      ``HEADLESS_GUI_SKIP_VENV_CHECK=1``.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

try:  # allow both "python -m" and package-style imports
    from skills.headless_gui_verification.utils import enforce_virtual_environment
except ImportError:  # direct import when loaded as a standalone module
    from utils import enforce_virtual_environment  # type: ignore

__all__ = ["HeadlessGUIContext"]


class HeadlessGUIContext:
    """Context manager providing a headless GUI verification environment.

    Args:
        trace_path: Where to write ``session_trace.json``. Defaults to
            ``./session_trace.json`` in the current working directory.
        use_display: Whether to attempt starting an Xvfb virtual display
            (``display :99``). Defaults to True; falls back to Pure Mocking
            Mode automatically when Xvfb/pyvirtualdisplay is unavailable.
        enforce_venv: Whether to run the virtual-environment startup guard.
            Defaults to True. Set to False for embedded/library use.
    """

    def __init__(
        self,
        trace_path: str = "session_trace.json",
        use_display: bool = True,
        enforce_venv: bool = True,
    ) -> None:
        self.trace_path = Path(trace_path)
        self._use_display = use_display
        self._enforce_venv = enforce_venv

        # Runtime state (populated in __enter__).
        self._events: List[Dict[str, Any]] = []
        self._display = None
        self._virtual_display = None
        self._patch_targets: List[tuple] = []  # (module, attr, original)
        self.mocking_mode: bool = False
        self._started_at: float = 0.0
        self._entered = False

    # ------------------------------------------------------------------
    # Context manager protocol
    # ------------------------------------------------------------------

    def __enter__(self) -> "HeadlessGUIContext":
        if self._entered:
            raise RuntimeError("HeadlessGUIContext has already been entered")

        # NEW: virtual-environment guard, wired into startup.
        if self._enforce_venv:
            enforce_virtual_environment()

        self._entered = True
        self._events = []
        self._started_at = time.time()

        # 1. Virtual display management (graceful Pure Mocking Mode fallback).
        self.mocking_mode = not self._try_start_virtual_display()

        # 2. Interaction interception via monkey-patching (lazy/optional).
        self._install_patches()

        # 3. Fresh trace file so stale data never leaks into a session.
        self.save_trace()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        try:
            # 4. Persist the trace on exit (even if the body raised).
            self.save_trace()
        finally:
            self._remove_patches()
            self._stop_virtual_display()
            self._entered = False
        return None  # never suppress exceptions

    # ------------------------------------------------------------------
    # Public API (documented in SKILL.md)
    # ------------------------------------------------------------------

    def get_trace(self) -> List[Dict[str, Any]]:
        """Return the timestamped list of intercepted interaction events."""
        return list(self._events)

    def save_trace(self, path: Optional[str] = None) -> str:
        """Write the session trace to ``session_trace.json`` (or ``path``)."""
        target = Path(path) if path else self.trace_path
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "session_start": self._started_at or time.time(),
            "mocking_mode": self.mocking_mode,
            "events": self._events,
        }
        with open(target, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, default=str)
        return str(target)

    def capture_screenshot(self, path: str = "screenshot.png") -> Optional[str]:
        """Capture the virtual framebuffer with Pillow.

        Returns the file path on success, or None in Pure Mocking Mode /
        when no display or PIL is available (visual-dependent tests fail
        gracefully, as documented in SKILL.md).
        """
        try:
            from PIL import ImageGrab
        except ImportError:
            return None
        if self.mocking_mode or self._display is None:
            return None
        try:
            image = ImageGrab.grab()
            image.save(path)
            return str(path)
        except Exception:
            return None

    # ------------------------------------------------------------------
    # Virtual display management
    # ------------------------------------------------------------------

    def _try_start_virtual_display(self) -> bool:
        """Attempt to start Xvfb via pyvirtualdisplay. True on success.

        Both pyvirtualdisplay and the Xvfb binary are optional; any failure
        (ImportError, OSError, non-zero return) degrades to Pure Mocking Mode.
        """
        if not self._use_display:
            return False
        try:
            from pyvirtualdisplay import Display
        except ImportError:
            return False

        display_number = os.environ.get("HEADLESS_GUI_DISPLAY", "99")
        try:
            self._virtual_display = Display(visible=False, size=(1024, 768), display=display_number)
            self._virtual_display.start()
            # Publish DISPLAY for the rest of the process (tkinter, etc.).
            os.environ["DISPLAY"] = self._virtual_display.display
            self._display = display_number
            return True
        except Exception:
            self._stop_virtual_display()
            return False

    def _stop_virtual_display(self) -> None:
        if self._virtual_display is not None:
            try:
                self._virtual_display.stop()
            except Exception:
                pass
            self._virtual_display = None
            self._display = None

    # ------------------------------------------------------------------
    # Interaction interception (monkey-patching, all imports lazy)
    # ------------------------------------------------------------------

    def _record(self, event: Dict[str, Any]) -> None:
        event = {"timestamp": round(time.time(), 6), **event}
        self._events.append(event)
        # Persist eagerly so traces survive hard crashes mid-session.
        try:
            self.save_trace()
        except OSError:
            pass

    def _install_patches(self) -> None:
        self._patch_pyautogui()
        self._patch_selenium()

    def _patch_pyautogui(self) -> None:
        """Intercept PyAutoGUI mouse/keyboard calls. Skipped when absent."""
        try:
            import pyautogui
        except ImportError:
            return

        def make_click(kind: str):
            def click(x=None, y=None, button=pyautogui.LEFT if hasattr(pyautogui, "LEFT") else "left", *args, **kwargs):
                self._record(
                    {
                        "type": kind,
                        "coords": (int(x), int(y)) if x is not None and y is not None else None,
                        "button": str(button),
                    }
                )
            return click

        def write(text="", *args, **kwargs):
            self._record({"type": "write", "text": str(text)})

        def typewrite(text="", *args, **kwargs):
            self._record({"type": "write", "text": str(text)})

        def press(keys="", *args, **kwargs):
            self._record({"type": "press", "key": str(keys)})

        def move_to(x=None, y=None, *args, **kwargs):
            self._record(
                {"type": "move", "coords": (int(x), int(y)) if x is not None and y is not None else None}
            )

        def drag_to(x=None, y=None, *args, **kwargs):
            self._record(
                {"type": "drag", "coords": (int(x), int(y)) if x is not None and y is not None else None}
            )

        pairs = [
            ("click", make_click("click")),
            ("rightClick", make_click("rightClick")),
            ("middleClick", make_click("middleClick")),
            ("doubleClick", make_click("doubleClick")),
            ("moveTo", move_to),
            ("dragTo", drag_to),
            ("write", write),
            ("typewrite", typewrite),
            ("press", press),
        ]
        for attr, replacement in pairs:
            if hasattr(pyautogui, attr):
                self._patch_targets.append((pyautogui, attr, getattr(pyautogui, attr)))
                setattr(pyautogui, attr, replacement)

    def _patch_selenium(self) -> None:
        """Wrap selenium WebElement interaction methods. Skipped when absent."""
        try:
            from selenium import webdriver  # noqa: F401
            from selenium.webdriver.remote import webelement
        except ImportError:
            return

        element_class = webelement.WebElement

        def wrap_click(original):
            def click(self, *args, **kwargs):
                try:
                    location = self.location
                    coords = (location.get("x"), location.get("y"))
                except Exception:
                    coords = None
                self._hgv_context._record({"type": "click", "coords": coords, "button": "left", "target": "selenium"})
                return original(self, *args, **kwargs)
            return click

        def wrap_send_keys(original):
            def send_keys(self, *args, **kwargs):
                text = " ".join(str(a) for a in args)
                self._hgv_context._record({"type": "write", "text": text, "target": "selenium"})
                return original(self, *args, **kwargs)
            return send_keys

        for attr, wrapper in (("click", wrap_click), ("send_keys", wrap_send_keys)):
            original = getattr(element_class, attr, None)
            if original is not None:
                self._patch_targets.append((element_class, attr, original))
                wrapped = wrapper(original)
                wrapped._hgv_context = self
                setattr(element_class, attr, wrapped)

    def _remove_patches(self) -> None:
        """Restore every monkey-patched attribute (LIFO order)."""
        while self._patch_targets:
            module, attr, original = self._patch_targets.pop()
            try:
                setattr(module, attr, original)
            except Exception:
                pass