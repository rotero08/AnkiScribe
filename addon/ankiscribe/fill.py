"""Filling notes: one set of rules for the ✨ button, the Browser and fill-on-add.

Notes are read from the collection, sent to AnkiScribe from a thread of its own (Anki stays
usable meanwhile), and written back only into fields that are still empty and unchanged.
"""

from __future__ import annotations

import base64
import weakref
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Set, Tuple

from anki.collection import OpChanges
from anki.errors import NotFoundError
from aqt import mw
from aqt.operations import CollectionOp, QueryOp
from aqt.qt import QDialog, QDialogButtonBox, QLabel, QProgressBar, QTimer, QVBoxLayout, qconnect, sip
from aqt.utils import askUser, closeTooltip

from . import core, ui

REQUEST_TIMEOUT = 900


class Target(NamedTuple):
    nid: int  # 0 while the note is not added yet
    model: str
    mid: int
    deck: str
    sent: Dict[str, Any]  # {"id", "fields"} exactly as they were sent


# ------------------------------------------------------------------ reading and asking

def deck_of(col, note) -> str:
    cards = note.cards() if note.id else []
    return col.decks.name(cards[0].odid or cards[0].did) if cards else ""


def target_of(col, note, deck: str = "") -> Target:
    payload = {"id": note.id, "fields": dict(note.items())}
    return Target(note.id, note.note_type()["name"], note.mid, deck or deck_of(col, note), payload)


def samples_for(col, mid: int, exclude: Set[int]) -> List[Dict[str, str]]:
    """Up to three well-filled recent notes of the type, so the AI copies their style."""
    ids = col.db.list("select id from notes where mid = ? order by id desc limit ?", mid, 30 + len(exclude))
    recent = [dict(col.get_note(nid).items()) for nid in [i for i in ids if i not in exclude][:30]]
    filled = lambda fields: sum(map(core.has_content, fields.values()))
    recent.sort(key=lambda fields: -filled(fields))  # stable: the newest first among equals
    return [fields for fields in recent if filled(fields) > 1][:3]


def request_fill(url: str, targets: List[Target], samples: list) -> Tuple[List[dict], str]:
    """One /api/fill request (not on the main thread). Returns (result per note, fatal message)."""
    reply = core.request(url + "/api/fill", {
        "model": targets[0].model, "notes": [t.sent for t in targets],
        "options": {"deck": targets[0].deck}, "samples": samples,
    }, timeout=REQUEST_TIMEOUT)
    results = reply.get("results") if isinstance(reply, dict) else None
    if not isinstance(results, list) or len(results) != len(targets):
        raise core.ServerError("AnkiScribe sent an unexpected reply (restart it after updating?)")
    return results, str(reply.get("fatal") or "")


# ------------------------------------------------------------------ writing

def store_media(col, result: dict, fields: Dict[str, str]) -> Dict[str, str]:
    """Save the audio and pictures the fields being written use; return them with the final names."""
    for item in result.get("media") or []:
        name = str(item.get("filename", ""))
        if not core.MEDIA_NAME.fullmatch(name) or not any(name in value for value in fields.values()):
            continue
        real = col.media.write_data(name, base64.b64decode(item["data"]))
        if real != name:
            fields = {k: v.replace(name, real) for k, v in fields.items()}
    return fields


def merge(col, note, target: Target, result: dict) -> Tuple[int, str]:
    """Put the AI's values into a note, leaving alone whatever was touched meanwhile.
    Returns (number of fields written, a problem to report or "")."""
    if note.mid != target.mid:
        return 0, "the note type was changed while the AI was working, so nothing was written"
    first = note.keys()[0]
    before = core.plain(target.sent["fields"].get(first, ""))
    if core.plain(note[first]) != before:
        word = before or core.plain(note[first])
        return 0, f"“{word[:30]}” was edited while the AI was working, so nothing was written to it"
    fields = core.writable(dict(note.items()), target.sent["fields"], result.get("fields") or {})
    if not fields:
        return 0, ""
    for name, value in store_media(col, result, fields).items():
        note[name] = value
    for tag in result.get("tags") or []:
        for part in str(tag).split():
            note.add_tag(part)
    return len(fields), ""


class Written:
    """What a write did (CollectionOp wants the .changes)."""

    def __init__(self) -> None:
        self.changes = OpChanges()
        self.notes = 0
        self.fields = 0
        self.problems: List[str] = []


def write_stored(pairs: List[Tuple[Target, dict]], parent: Any, done: Callable[[Written], None],
                 broke: Callable[[Exception], None]) -> None:
    """Write results into notes that are in the collection, after saving what is being typed."""
    editors = editors_showing({target.nid for target, _ in pairs})
    generation = ui.generation()

    def op(col) -> Written:
        out, changed = Written(), []
        for target, result in pairs:
            try:
                note = col.get_note(target.nid)
            except NotFoundError:
                out.problems.append("a note was deleted while the AI was working")
                continue
            count, problem = merge(col, note, target, result)
            if problem:
                out.problems.append(problem)
            if count:
                changed.append(note)
                out.fields += count
        if changed:
            entry = col.add_custom_undo_entry("AnkiScribe fill")
            col.update_notes(changed)
            out.changes = col.merge_undo_entries(entry)
            out.notes = len(changed)
        return out

    def success(out: Written) -> None:
        reload_editors(editors)
        done(out)

    def write() -> None:
        if generation != ui.generation() or mw.col is None:
            return  # the profile was closed meanwhile
        CollectionOp(parent=ui.alive(parent), op=op).success(success).failure(broke).run_in_background(
            initiator=editors[0] if len(editors) == 1 else None)

    flush(editors, write)


def report(fields: int, errors: List[str], parent: Any) -> None:
    message = core.note_summary(fields, errors)
    if errors and not fields:
        ui.warn(message, parent)
    else:
        ui.say(message, parent, period=6000 if errors else 3000)


# ------------------------------------------------------------------ open editors

_editors: "weakref.WeakSet[Any]" = weakref.WeakSet()


def remember_editor(editor) -> None:
    _editors.add(editor)


def _alive(editor) -> bool:
    web = getattr(editor, "web", None)
    return web is not None and not sip.isdeleted(web) and not sip.isdeleted(editor.widget)


def editors_showing(nids: Set[int]) -> list:
    found = []
    for editor in list(_editors):
        if not _alive(editor):
            continue
        if hasattr(editor, "note"):
            nid = editor.note.id if editor.note is not None else 0
        else:  # Anki's new editor
            nid = 0 if editor.widget.isHidden() else editor.nid
        if nid and nid in nids:
            found.append(editor)
    return found


def flush(editors: list, then: Callable[[], None]) -> None:
    """Have each editor save what is being typed, then call then()."""
    if not editors:
        then()
        return
    fired: List[bool] = []

    def next_one() -> None:
        if not fired:
            fired.append(True)
            flush(editors[1:], then)

    QTimer.singleShot(2000, next_one)  # a web view that never answers must not block the write
    editors[0].call_after_note_saved(next_one, keepFocus=True)


def reload_editors(editors: list) -> None:
    for editor in editors:
        if not _alive(editor):
            continue
        if not hasattr(editor, "note"):
            editor.reload_note()
        elif editor.note is not None:
            try:
                editor.note.load()
            except NotFoundError:
                continue
            editor.loadNoteKeepingFocus()


# ------------------------------------------------------------------ the ✨ button

_busy: "weakref.WeakKeyDictionary[Any, Any]" = weakref.WeakKeyDictionary()  # editor -> its note


def fill_from_editor(editor, url: str) -> None:
    """The ✨ button (and its shortcut)."""
    if not hasattr(editor, "note"):
        _fill_new_editor(editor, url)
        return
    note = editor.note
    if note is None:
        return
    parent = editor.parentWindow
    if editor in _busy:
        ui.say("AnkiScribe is already filling this note…", parent)
        return
    state = core.classify(dict(note.items()))
    if state != "todo":
        ui.say("AnkiScribe: type a word first" if state == "empty"
               else "AnkiScribe: nothing to fill (no empty field)", parent)
        return
    chooser = getattr(parent, "deck_chooser", None)
    deck = mw.col.decks.name(chooser.selected_deck_id) if editor.addMode and chooser else ""
    target = target_of(mw.col, note, deck)
    samples = samples_for(mw.col, note.mid, {note.id})
    _busy[editor] = note
    ui.say("AnkiScribe is filling this note…", parent, period=6000)

    def again() -> None:
        if _alive(editor) and editor.note is note:
            editor.call_after_note_saved(lambda: fill_from_editor(editor, url), keepFocus=True)

    def done(reply, error) -> None:
        _busy.pop(editor, None)
        closeTooltip()
        if error:
            ui.failed(error, url, parent, retry=again)
            return
        (result,), fatal = reply
        errors = list(result.get("errors") or []) + ([fatal] if fatal else [])
        if result.get("fields"):
            _apply_to_editor(editor, note, target, result, errors)
        else:
            report(0, errors, parent)

    ui.off_main(lambda: request_fill(url, [target], samples), done)


def _apply_to_editor(editor, note, target: Target, result: dict, errors: List[str]) -> None:
    parent = editor.parentWindow

    def into_collection() -> None:
        write_stored([(target._replace(nid=note.id), result)], parent,
                     lambda out: report(out.fields, errors + out.problems, parent),
                     lambda e: ui.warn(f"AnkiScribe: {e}", parent))

    def into_new_note() -> None:
        if note.id:  # added while the editor was saving
            into_collection()
        elif not _alive(editor) or editor.note is not note:
            ui.say("AnkiScribe: that note was discarded before the AI finished", parent)
        else:
            count, problem = merge(mw.col, note, target, result)
            if count:
                editor.loadNoteKeepingFocus()
            report(count, errors + ([problem] if problem else []), parent)

    if note.id:  # in the Browser or Edit Current, or added from the Add window meanwhile
        into_collection()
    elif _alive(editor) and editor.note is note:
        editor.call_after_note_saved(into_new_note, keepFocus=True)
    else:
        into_new_note()


def _fill_new_editor(editor, url: str) -> None:
    """Anki's new editor has no note object: fill the stored note it shows."""
    parent = editor.parentWindow
    if editor.addMode:
        ui.say("AnkiScribe can't fill a note in the new editor's Add window yet: "
               "add it first, then fill it in the Browser.", parent, period=6000)
    elif editor.nid and not editor.widget.isHidden():
        fill_note_ids(parent, [editor.nid], url)
    else:
        ui.say("AnkiScribe: select one note first", parent)


# ------------------------------------------------------------------ fill on add

def fill_added(note, url: str) -> None:
    """Fill a note right after it was added (the fill_on_add setting)."""
    if any(other is note for other in _busy.values()):
        return  # the ✨ button is already on it
    if core.classify(dict(note.items())) != "todo":
        return
    target = target_of(mw.col, note)
    samples = samples_for(mw.col, note.mid, {note.id})

    def done(reply, error) -> None:
        if error:  # no dialog: it must not interrupt adding
            reason = "AnkiScribe isn't running" if isinstance(error, core.ServerDown) else str(error)
            ui.say(f"AnkiScribe: the new note wasn't filled ({reason})", period=6000)
            return
        (result,), fatal = reply
        errors = list(result.get("errors") or []) + ([fatal] if fatal else [])

        def written(out: Written) -> None:
            problems = errors + out.problems
            ui.say(core.note_summary(out.fields, problems), period=6000 if problems else 3000)

        if result.get("fields"):
            write_stored([(target, result)], mw, written, lambda e: ui.say(f"AnkiScribe: {e}", period=6000))
        elif errors:
            ui.say(core.note_summary(0, errors), period=6000)

    ui.off_main(lambda: request_fill(url, [target], samples), done)


# ------------------------------------------------------------------ Browser batch

class FillDialog(QDialog):
    """Progress with a Cancel button that leaves the rest of Anki usable."""

    silentlyClose = True

    def __init__(self, parent, total: int, cancel: Callable[[], None]):
        super().__init__(parent)
        self.setWindowTitle("AnkiScribe")
        self._cancel = cancel
        self.label = QLabel("AnkiScribe is filling notes…", self)
        self.label.setMinimumWidth(340)
        self.bar = QProgressBar(self)
        self.bar.setRange(0, total)
        self.bar.setTextVisible(False)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel, self)
        qconnect(buttons.rejected, self.reject)
        layout = QVBoxLayout(self)
        for widget in (self.label, self.bar, buttons):
            layout.addWidget(widget)

    def show_progress(self, done: int, total: int) -> None:
        self.bar.setValue(done)
        self.label.setText(f"AnkiScribe is filling notes: {done} of {total} done…")

    def reject(self) -> None:  # Cancel, Escape or the close button
        super().reject()
        self._cancel()

    def dismiss(self) -> None:
        self._cancel = lambda: None
        self.hide()
        self.deleteLater()


class Batch:
    """The Browser's selected notes: one request at a time, written as the replies arrive."""

    def __init__(self, parent, nids: List[int], url: str):
        self.parent, self.nids, self.url = parent, list(nids), url
        self.pending: List[List[Target]] = []
        self.samples: Dict[int, list] = {}
        self.todo = self.complete = self.empty = 0
        self.done = self.notes = self.fields = self.failures = 0
        self.errors: List[str] = []
        self.dialog: Optional[FillDialog] = None
        self.writing = self.cancelled = self.over = False

    def start(self) -> None:
        QueryOp(parent=ui.alive(self.parent), op=self._read, success=self._begin).failure(
            self._broke).run_in_background()

    def _read(self, col):
        targets, complete, empty = [], 0, 0
        for nid in self.nids:
            try:
                note = col.get_note(nid)
            except NotFoundError:
                continue
            state = core.classify(dict(note.items()))
            if state == "todo":
                targets.append(target_of(col, note))
            elif state == "complete":
                complete += 1
            else:
                empty += 1
        ids = {t.nid for t in targets}
        samples = {mid: samples_for(col, mid, ids) for mid in {t.mid for t in targets}}
        return targets, samples, complete, empty

    def _begin(self, read) -> None:
        if self.over:
            return
        targets, self.samples, self.complete, self.empty = read
        self.pending, self.todo = core.chunks(targets), len(targets)
        if self.todo > core.CONFIRM_ABOVE and not askUser(
                f"Fill the empty fields of {self.todo} notes with AI?\n\n"
                f"That's about {len(self.pending)} AI calls.", parent=ui.alive(self.parent), title="AnkiScribe"):
            self._close()
            return
        if self.todo > 1:
            self.show_again()
        elif self.todo:
            ui.say("AnkiScribe is filling this note…", self.parent, period=6000)
        self._next()

    def show_again(self) -> None:
        """Show the progress window (again, if it went away with the Browser)."""
        if self.todo <= 1:
            return
        if self.dialog is None or sip.isdeleted(self.dialog):
            self.dialog = FillDialog(ui.alive(self.parent), self.todo, self.cancel)
            self.dialog.show_progress(self.done, self.todo)
        self.dialog.show()
        self.dialog.raise_()

    def _next(self) -> None:
        if self.over:
            return
        if self.cancelled:
            self.finish("cancelled")
            return
        if not self.pending:
            self.finish()
            return
        chunk = self.pending.pop(0)
        if self.dialog is not None and not sip.isdeleted(self.dialog):
            self.dialog.show_progress(self.done, self.todo)
        samples = self.samples.get(chunk[0].mid, [])
        ui.off_main(lambda: request_fill(self.url, chunk, samples),
                    lambda reply, error: self._replied(chunk, reply, error))

    def _replied(self, chunk: List[Target], reply, error) -> None:
        if self.over:
            return  # cancelled: what arrives now is dropped
        if error:
            self.done += len(chunk)
            self.failures += 1
            if isinstance(error, core.ServerDown):
                self.finish("AnkiScribe isn't running", down=True)
                return
            self.errors.append(str(error))
            if self.failures >= 2:
                self.finish(str(error))
            else:
                self._next()
            return
        results, fatal = reply
        errors = [e for result in results for e in result.get("errors") or []]
        pairs = [(target, result) for target, result in zip(chunk, results) if result.get("fields")]
        self.errors += errors
        self.failures = self.failures + 1 if errors and not pairs else 0

        def written(out: Written) -> None:
            self.writing = False
            self.done += len(chunk)
            self.notes += out.notes
            self.fields += out.fields
            self.errors += out.problems
            if fatal:
                self.finish(fatal)
            elif self.failures >= 2:
                self.finish(errors[-1])
            else:
                self._next()

        self.writing = True
        if pairs:
            write_stored(pairs, self.parent, written, self._broke)
        else:
            written(Written())

    def cancel(self) -> None:
        if self.over:
            return
        self.cancelled = True
        if not self.writing:  # a write in progress finishes first, then reports
            self.finish("cancelled")

    def _broke(self, error: Exception) -> None:
        self.writing = False
        if not self.over:
            self.finish(str(error))

    def _close(self) -> None:
        global _batch
        self.over = True
        if self.dialog is not None and not sip.isdeleted(self.dialog):
            self.dialog.dismiss()
        self.dialog = None
        if _batch is self:
            _batch = None

    def finish(self, stopped: str = "", down: bool = False) -> None:
        self._close()
        closeTooltip()
        if len(self.nids) == 1 and not stopped:  # one note: say what happened to it
            if self.todo:
                report(self.fields, self.errors, self.parent)
            else:
                ui.say("AnkiScribe: type a word first" if self.empty
                       else "AnkiScribe: nothing to fill (no empty field)", self.parent)
            return
        message = core.batch_summary(self.notes, self.todo, "" if down else stopped, self.errors,
                                     self.complete, self.empty)
        if down:  # that dialog says why it stopped
            ui.server_down(self.url, self.parent, note=message,
                           retry=lambda: fill_note_ids(self.parent, self.nids, self.url))
        elif stopped == "cancelled" or (not stopped and (self.notes or not (self.todo or self.empty))):
            ui.say(message, self.parent, period=8000)
        else:  # nothing was filled, or it stopped on an error
            ui.warn(message, self.parent)


_batch: Optional[Batch] = None


def fill_note_ids(parent, nids: List[int], url: str) -> None:
    global _batch
    if not nids:
        ui.say("AnkiScribe: select the notes to fill first", parent)
        return
    if _batch is not None:
        _batch.show_again()
        ui.say("AnkiScribe is still filling notes: wait, or cancel that first", parent, period=5000)
        return
    _batch = Batch(parent, nids, url)
    _batch.start()


def cancel_all() -> None:
    """The profile is closing."""
    _busy.clear()
    if _batch is not None:
        _batch._close()
