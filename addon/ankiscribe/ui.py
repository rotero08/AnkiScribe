"""Small Qt helpers: calls that leave Anki free, messages, and the "isn't running" dialog."""

from __future__ import annotations

import html
import threading
from typing import Any, Callable, Optional

from aqt import mw
from aqt.qt import QMessageBox, Qt, qconnect, sip
from aqt.utils import showWarning, tooltip

from . import core

_generation = 0  # bumped when the profile closes: replies that arrive later are dropped


def off_main(task: Callable[[], Any], done: Callable[[Any, Optional[Exception]], None]) -> None:
    """Run task() on a thread of its own, then done(result, error) on the main thread.

    Deliberately not a QueryOp: any running QueryOp stops the Browser from loading rows, and
    Anki waits at exit for its worker threads, so quitting would wait for the AI."""
    generation = _generation

    def deliver(result: Any, error: Optional[Exception]) -> None:
        if generation == _generation and mw.col is not None:
            done(result, error)

    def run() -> None:
        result, error = None, None
        try:
            result = task()
        except Exception as e:
            error = e
        try:
            mw.taskman.run_on_main(lambda: deliver(result, error))
        except RuntimeError:  # Anki is closing
            pass

    threading.Thread(target=run, daemon=True, name="ankiscribe").start()


def forget_pending() -> None:
    global _generation
    _generation += 1


def generation() -> int:
    """Changes when the profile is closed; a late reply must not touch the next one."""
    return _generation


def alive(widget: Any) -> Any:
    """The widget, or the main window when it has been closed meanwhile."""
    return widget if widget is not None and not sip.isdeleted(widget) else mw


def say(text: str, parent: Any = None, period: int = 3000) -> None:
    """A tooltip with plain text."""
    tooltip(html.escape(text, quote=False).replace("\n", "<br>"), period=period,
            parent=alive(parent) if parent is not None else None)


def warn(text: str, parent: Any = None) -> None:
    showWarning(text, parent=alive(parent), title="AnkiScribe", textFormat="plain")


def failed(error: Exception, url: str, parent: Any = None, retry: Optional[Callable[[], None]] = None) -> None:
    if isinstance(error, core.ServerDown):
        server_down(url, parent, retry)
    else:
        warn(f"AnkiScribe: {error}", parent)


def server_down(url: str, parent: Any = None, retry: Optional[Callable[[], None]] = None,
                note: str = "") -> None:
    startable = core.can_start_service()
    text = f"AnkiScribe isn't running (nothing answers at {url}).\n\n"
    text += ("Press “Start AnkiScribe”, or run ./run.sh in its folder." if startable else
             "Start it on your computer (./run.sh in its folder, or `ankiscribe open` if you installed it), "
             "then try again.")
    box = QMessageBox(alive(parent))
    box.setWindowTitle("AnkiScribe")
    box.setIcon(QMessageBox.Icon.Warning)
    box.setTextFormat(Qt.TextFormat.PlainText)
    box.setText(f"{note}\n\n{text}" if note else text)
    box.addButton(QMessageBox.StandardButton.Close)
    if startable:
        start = box.addButton("Start AnkiScribe", QMessageBox.ButtonRole.AcceptRole)
        qconnect(start.clicked, lambda *_: start_then(url, parent, retry))
    box.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
    box.open()


def start_then(url: str, parent: Any, retry: Optional[Callable[[], None]]) -> None:
    say("Starting AnkiScribe…", parent)

    def done(problem: Optional[str], error: Optional[Exception]) -> None:
        if problem or error:
            warn(problem or str(error), parent)
        elif retry:
            retry()
        else:
            say("AnkiScribe is running.", parent)

    off_main(lambda: core.start_and_wait(url), done)
