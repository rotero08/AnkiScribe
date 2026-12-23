"""AnkiScribe for Anki: AI-filled fields in the editor and the browser.

The AI work happens in the AnkiScribe app running on your computer (it uses
your claude / agy / opencode sign-ins, which Anki's sandbox can't reach); this
add-on sends notes there and writes back what comes out.
"""

from __future__ import annotations

from typing import Any, Dict, List

from aqt import gui_hooks, mw
from aqt.qt import QAction, QDialogButtonBox, QMenu, QPushButton, qconnect
from aqt.utils import openLink
from aqt.webview import AnkiWebViewKind

from . import core, fill, ui, window


def cfg() -> Dict[str, Any]:
    return mw.addonManager.getConfig(__name__) or {}


def server() -> str:
    return core.server_url(cfg())


# ------------------------------------------------------------------ editor button

def add_editor_button(buttons: List[str], editor) -> None:
    key = core.shortcut_key(cfg())
    buttons.append(
        editor.addButton(
            icon=None,
            cmd="ankiscribe_fill",
            func=lambda e: fill.fill_from_editor(e, server()),
            tip="Fill empty fields with AI (AnkiScribe)" + (f" — {key}" if key else ""),
            label="✨",
            keys=key or None,
            disables=False,  # it fills the whole note: no field has to be focused first
        )
    )


# ------------------------------------------------------------------ browser batch

def fill_selected(browser) -> None:
    def go() -> None:
        fill.fill_note_ids(browser, list(browser.selected_notes()), server())

    if browser.editor is not None:
        browser.editor.call_after_note_saved(go)  # what is being typed counts
    else:
        go()


def add_browser_action(browser) -> None:
    action = QAction("AnkiScribe: fill empty fields with AI", browser)
    qconnect(action.triggered, lambda *_: fill_selected(browser))
    browser.form.menu_Notes.addSeparator()
    browser.form.menu_Notes.addAction(action)  # Anki copies this menu into the right-click menu


# ------------------------------------------------------------------ fill on add

def on_note_added(note) -> None:
    if note.note_type()["name"] in core.fill_on_add_types(cfg()):
        fill.fill_added(note, server())


# ------------------------------------------------------------------ send to AnkiScribe

def send_to_ankiscribe(text: str, parent: Any = None) -> None:
    """Append selected text to the list in the AnkiScribe editor."""
    url = server()

    def done(reply, error) -> None:
        if isinstance(error, core.ServerError) and error.status == 404:
            ui.warn("Restart AnkiScribe to finish updating it, then send the text again.", parent)
        elif error:
            ui.failed(error, url, parent, retry=lambda: send_to_ankiscribe(text, parent))
        else:
            lines = [line.strip() for line in text.splitlines() if line.strip()]
            more = f" (+{core.plural(len(lines) - 1, 'line')})" if len(lines) > 1 else ""
            ui.say(f"Sent to AnkiScribe: {lines[0][:60]}{more}", parent)

    ui.off_main(lambda: core.request(url + "/api/draft", {"append": text, "source": "anki"}, timeout=15), done)


def add_send_action(menu: QMenu, webview) -> None:
    text = webview.selectedText().replace("\xa0", " ").strip()
    if text:
        action = menu.addAction("Send to AnkiScribe")
        qconnect(action.triggered, lambda *_: send_to_ankiscribe(text, webview.window()))


def on_editor_menu(webview, menu: QMenu) -> None:
    add_send_action(menu, webview)


def on_webview_menu(webview, menu: QMenu) -> None:
    # the card being reviewed, and the fields of Anki's new editor
    reviewing = webview is mw.web and mw.state == "review"
    if reviewing or getattr(webview, "kind", None) == AnkiWebViewKind.EDITOR:
        add_send_action(menu, webview)


def on_reviewer_menu(reviewer, menu: QMenu) -> None:
    add_send_action(menu, reviewer.web)


# ------------------------------------------------------------------ the editor window

def open_editor(deck: str = "", model: str = "", mined: bool = False) -> None:
    current = "" if deck or mw.col is None else mw.col.decks.current().get("name", "")
    window.open_window(server(), deck, model, mined, "" if current == "Default" else current)


def on_add_cards(addcards) -> None:
    """A "Bulk add…" button in the Add window, opening the editor on the same deck and note type."""
    btn = QPushButton("✨ Bulk add…")
    btn.setToolTip("Open the AnkiScribe editor for this deck and note type")

    def go() -> None:
        try:
            deck = addcards.deck_chooser.selected_deck_name()
            model = addcards.notetype_chooser.selected_notetype_name()
        except AttributeError:  # Anki's new Add window keeps them in the page
            deck = model = ""
        open_editor(deck, model)

    qconnect(btn.clicked, lambda *_: go())
    addcards.form.buttonBox.addButton(btn, QDialogButtonBox.ButtonRole.ActionRole)


def on_toolbar(links: List[str], toolbar) -> None:
    links.append(toolbar.create_link("ankiscribe", "Scribe", lambda: open_editor(),
                                     tip="AnkiScribe: bulk add with AI", id="ankiscribe"))


def setup_menu() -> None:
    menu = QMenu("AnkiScribe", mw)
    for label, run in (("Bulk add editor…", lambda: open_editor()),
                       ("Fill today's mined cards…", lambda: open_editor(mined=True)),
                       ("Open in web browser", lambda: openLink(server() + "/"))):
        action = QAction(label, mw)
        qconnect(action.triggered, lambda *_, run=run: run())
        menu.addAction(action)
    mw.form.menuTools.addMenu(menu)


def on_profile_close() -> None:
    ui.forget_pending()
    fill.cancel_all()
    window.close_window()


gui_hooks.editor_did_init_buttons.append(add_editor_button)
gui_hooks.editor_did_init.append(fill.remember_editor)
gui_hooks.editor_will_show_context_menu.append(on_editor_menu)
gui_hooks.webview_will_show_context_menu.append(on_webview_menu)
gui_hooks.reviewer_will_show_context_menu.append(on_reviewer_menu)
gui_hooks.browser_menus_did_init.append(add_browser_action)
gui_hooks.add_cards_did_add_note.append(on_note_added)
gui_hooks.add_cards_did_init.append(on_add_cards)
gui_hooks.top_toolbar_did_init_links.append(on_toolbar)
gui_hooks.profile_will_close.append(on_profile_close)
setup_menu()
