"""The AnkiScribe editor inside Anki: the same page as the website, in its own window."""

from __future__ import annotations

import html
import os
import urllib.parse
from typing import Optional

from aqt import mw
from aqt.qt import (
    QDialog,
    QPushButton,
    QTimer,
    QUrl,
    QVBoxLayout,
    QWebEnginePage,
    QWebEngineProfile,
    QWebEngineSettings,
    QWebEngineView,
    Qt,
    qconnect,
    sip,
)
from aqt.theme import theme_manager
from aqt.utils import openLink, restoreGeom, saveGeom

from . import core, ui

_profile: Optional[QWebEngineProfile] = None
_window: Optional["ScribeWindow"] = None


def _web_profile() -> QWebEngineProfile:
    """One persistent profile, so the page remembers your draft between sessions."""
    global _profile
    if _profile is None:
        _profile = QWebEngineProfile("ankiscribe", mw)
        path = os.path.join(os.path.dirname(__file__), "user_files", "webdata")
        os.makedirs(path, exist_ok=True)
        _profile.setPersistentStoragePath(path)
        _profile.setCachePath(os.path.join(path, "cache"))
    return _profile


OFFLINE = """<!doctype html><meta charset="utf-8"><title>AnkiScribe</title>
<style>
 html,body{{margin:0;height:100%;background:{bg};color:{fg};font:15px/1.6 system-ui,sans-serif}}
 main{{max-width:520px;margin:14vh auto;padding:0 24px}}
 code{{border:1px solid {line};border-radius:6px;padding:2px 6px}}
 p.muted{{color:{muted}}}
</style>
<main><h2>{title}</h2><p>{text}</p><p class="muted">{hint}</p></main>"""


def offline_page(state: str, server: str, night: bool, startable: bool) -> str:
    colors = (("#0d0f13", "#e5e8ef", "#333a49", "#8c94a5") if night
              else ("#f6f7f9", "#1c2030", "#c3c9d4", "#4a5263"))
    if state == "other":
        title = "Something else is using that address"
        text = f"<code>{html.escape(server)}</code> answers, but it isn't AnkiScribe."
        hint = "Check server_url in Tools → Add-ons → AnkiScribe → Config."
    else:
        title = "AnkiScribe isn't running yet"
        start = "Press <b>Start AnkiScribe</b> below, or start" if startable else "Start"
        text = f"It runs on your computer, outside Anki. {start} it with <code>./run.sh</code> in its folder."
        hint = ("Install it as a background service (<code>scripts/install_services.sh</code>) and it is always "
                "there. This window opens the editor as soon as it answers.")
    return OFFLINE.format(bg=colors[0], fg=colors[1], line=colors[2], muted=colors[3],
                          title=title, text=text, hint=hint)


def _open_outside(request) -> None:
    """A link in the page (a picture's source, a help page) opens in your browser."""
    url = request.requestedUrl()
    if url.scheme() in ("http", "https", "mailto"):
        openLink(url.toString())


class ScribeWindow(QDialog):
    silentlyClose = True  # Anki closes it at exit or on a profile switch

    def __init__(self, server: str, deck: str = "", model: str = "", mined: bool = False,
                 current_deck: str = "") -> None:
        super().__init__(None)
        self.server = server.rstrip("/")
        self.current_deck = current_deck  # for a first use: the page keeps your own choice once you make one
        self.target = ""
        self.loaded = self.pinging = self.closed = False
        self.shown = ""  # which offline page is up
        self.setWindowTitle("AnkiScribe")
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setWindowFlag(Qt.WindowType.WindowMinMaxButtonsHint, True)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.page = QWebEnginePage(_web_profile(), self)
        for attribute in (QWebEngineSettings.WebAttribute.JavascriptCanAccessClipboard,
                          QWebEngineSettings.WebAttribute.JavascriptCanPaste):  # the page's Paste button
            self.page.settings().setAttribute(attribute, True)
        if hasattr(self.page, "newWindowRequested"):
            qconnect(self.page.newWindowRequested, _open_outside)
        self.view = QWebEngineView(self)
        self.view.setPage(self.page)
        layout.addWidget(self.view)
        self.start_button = QPushButton("Start AnkiScribe", self)
        self.start_button.setAutoDefault(False)  # Enter must not press it
        self.start_button.hide()
        qconnect(self.start_button.clicked, lambda *_: self.start_app())
        layout.addWidget(self.start_button, 0, Qt.AlignmentFlag.AlignHCenter)
        self.retry = QTimer(self)
        self.retry.setInterval(2000)
        qconnect(self.retry.timeout, self.ping)
        qconnect(self.finished, lambda *_: self._cleanup())  # Escape and the close button alike
        self.resize(1180, 820)
        restoreGeom(self, "ankiscribe_window")
        self.open_editor(deck, model, mined)

    def open_editor(self, deck: str = "", model: str = "", mined: bool = False) -> None:
        query = {"embed": "1", "theme": "dark" if theme_manager.night_mode else "light"}
        if deck:
            query["deck"] = deck
        if model:
            query["model"] = model
        if mined:
            query["mined"] = "1"
        if self.current_deck and not deck:
            query["default_deck"] = self.current_deck
        self.target = f"{self.server}/?{urllib.parse.urlencode(query)}"
        self.loaded = False  # (re)load as soon as the app answers
        self.ping()

    def ping(self) -> None:
        if not self.pinging:
            self.pinging = True
            ui.off_main(lambda: core.ping(self.server), self._answered)

    def _answered(self, state: Optional[str], error: Optional[Exception]) -> None:
        if sip.isdeleted(self) or self.closed:
            return
        self.pinging = False
        if state == "ours":
            self.retry.stop()
            self.start_button.hide()
            self.shown = ""
            if not self.loaded:
                self.loaded = True
                self.view.setUrl(QUrl(self.target))
            return
        state = state or "down"
        startable = state == "down" and core.can_start_service()
        if state != self.shown:
            self.shown = state
            self.view.setHtml(offline_page(state, self.server, theme_manager.night_mode, startable))
        self.start_button.setVisible(startable)
        if not self.retry.isActive():
            self.retry.start()

    def start_app(self) -> None:
        self.start_button.setEnabled(False)
        self.start_button.setText("Starting AnkiScribe…")

        def done(problem: Optional[str], error: Optional[Exception]) -> None:
            if sip.isdeleted(self) or self.closed:
                return
            self.start_button.setEnabled(True)
            self.start_button.setText("Start AnkiScribe")
            if problem or error:
                ui.warn(problem or str(error), self)
            self.ping()

        ui.off_main(core.start_service, done)

    def _cleanup(self) -> None:
        global _window
        self.closed = True
        self.retry.stop()
        saveGeom(self, "ankiscribe_window")
        if _window is self:
            _window = None
        if mw.col is not None:
            mw.reset()  # deck counts change after adding notes


def open_window(server: str, deck: str = "", model: str = "", mined: bool = False,
                current_deck: str = "") -> None:
    global _window
    if _window is not None and not sip.isdeleted(_window):
        if deck or model or mined:
            _window.open_editor(deck, model, mined)
        _window.show()
        _window.raise_()
        _window.activateWindow()
        return
    _window = ScribeWindow(server, deck, model, mined, current_deck)
    _window.show()


def close_window() -> None:
    if _window is not None and not sip.isdeleted(_window):
        _window.close()
