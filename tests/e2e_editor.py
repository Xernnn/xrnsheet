"""Drive the editor in a real browser, the way a person would.

Start the server, then run this with a Python that has Playwright:

    .venv/bin/python -m app.server --notes own --port 8011
    python tests/e2e_editor.py --port 8011 --shots /tmp/shots

Set XRNSHEET_BROWSER to use a Chromium that's already installed, or pass --browser firefox.
--no-reading skips the few checks that read a real sheet, for a server that can't (as in CI).
Every score it creates is listed at the end, and removed if you pass --clean, even when a step
crashes. It isn't collected by pytest, because it needs a browser and a running server.
"""

import argparse
import array
import json
import math
import os
import shutil
import socket
import struct
import subprocess
import tempfile
import time
import urllib.request
import wave
import xml.etree.ElementTree as ET
import zlib
from contextlib import contextmanager
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
FAILURES: list[str] = []
# The sheet the reading checks read: an original chart that bench/make_samples.py wrote. Its picture
# isn't in git, so it's drawn again from the chart's MusicXML in data/truth when it's missing.
JAZZ_CHART = ROOT / "data" / "images" / "jazz_chart__clean.png"


def check(name: str, passed: bool, detail: object = "") -> None:
    print(f"{'ok  ' if passed else 'FAIL'} {name} {detail if detail != '' else ''}", flush=True)
    if not passed:
        FAILURES.append(name)


def jazz_chart() -> str:
    if not JAZZ_CHART.exists():
        subprocess.run([str(ROOT / ".venv" / "bin" / "python"), str(ROOT / "bench" / "make_samples.py"), "--clean", "jazz_chart"], check=True, stdout=subprocess.DEVNULL)
    return str(JAZZ_CHART)


def fetch_text(base: str, path: str) -> str:
    with urllib.request.urlopen(f"{base}{path}") as response:
        return response.read().decode("utf-8")


def read_notes(base: str, score_id: str) -> list[tuple]:
    root = ET.fromstring(fetch_text(base, f"/api/scores/{score_id}/score.musicxml"))
    found = []
    for bar, measure in enumerate(root.find("part").findall("measure")):
        for note in measure.findall("note"):
            found.append((
                bar,
                note.findtext("pitch/step", "rest"),
                note.findtext("pitch/octave", ""),
                note.findtext("type", "bar"),
                note.findtext("accidental", ""),
                note.find("chord") is not None,
            ))
    return found


def pitched(notes: list[tuple]) -> list[str]:
    return [f"{step}{octave}" for _, step, octave, *_ in notes if step != "rest"]


def settle(page) -> None:
    """Wait until every queued edit has come back from the server."""
    page.evaluate("() => queue")


def click_on(page, locator) -> None:
    """Click where a mouse would. Staff lines are drawn over noteheads, which the app allows for."""
    locator.evaluate("element => element.scrollIntoView({ block: 'center' })")
    head = locator.locator(".notehead")
    box = (head.first if head.count() else locator).bounding_box()
    page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)


def more_instruments(page) -> None:
    """Open New score's full list of instruments, behind the cards of the usual ones."""
    if page.is_hidden("#newChooser"):
        page.click("#newMore")


def new_score(page, instrument: str = "treble", bars: int | None = None, time: str | None = None) -> None:
    """Start a score through the New score dialog: its instrument first, then the rest."""
    page.click("#blankOpen")
    more_instruments(page)
    page.fill("#newChooser input", instrument.split("-")[0])
    page.click(f'#newChooser [data-instrument="{instrument}"] button')
    page.click("#blankNext")
    if time:
        page.select_option("#blankTime", time)
    if bars:
        page.fill("#blankBars", str(bars))
    page.click("#blankDone")
    page.wait_for_selector("#pages svg")


def inspector_cell(page, cell: str):
    """The inspector's button for a cell, in the part of it that's showing."""
    return page.locator(f'#inspector section:not([hidden]) [data-cell="{cell}"]')


def choose(page, cell: str) -> None:
    """Click a cell in the inspector, opening its group first if need be, as a person would."""
    if not page.is_visible("#inspector"):
        page.click("#inspectorToggle")
    found = inspector_cell(page, cell)
    if not found.count() or not found.first.is_visible():
        group = page.evaluate("cell => catalogue().find(palette => palette.cells.some(item => item.key === cell)).id", cell)
        page.locator(f'#inspector section:not([hidden]) .group[data-group="{group}"] .groupHead').first.click()
    found.first.click()


def menu(page, *path: str) -> None:
    """Choose from the menu, such as menu(page, "Add", "Text", "Chord symbol")."""
    page.click("#mainMenu")
    for label in path:
        page.locator(".menu").last.locator(f'button:has(span:text-is("{label}"))').click()


def menu_offers(page, *path: str) -> bool:
    """Say whether a menu item can be chosen just now, then close the menu again."""
    page.click("#mainMenu")
    for label in path[:-1]:
        page.locator(".menu").last.locator(f'button:has(span:text-is("{label}"))').click()
    offered = page.locator(".menu").last.locator(f'button:has(span:text-is("{path[-1]}"))').is_enabled()
    page.keyboard.press("Escape")
    return offered


def menu_ticked(page, *path: str) -> str | None:
    """Say whether a menu item is ticked, then close the menu again."""
    page.click("#mainMenu")
    for label in path[:-1]:
        page.locator(".menu").last.locator(f'button:has(span:text-is("{label}"))').click()
    ticked = page.locator(".menu").last.locator(f'button[role="menuitemcheckbox"]:has(span:text-is("{path[-1]}"))').get_attribute("aria-checked")
    page.keyboard.press("Escape")
    return ticked


def command(page, typed: str) -> None:
    """Find a command in the command palette by typing, and run the first one found."""
    page.keyboard.press("Control+Shift+P")
    page.fill("#commandInput", typed)
    page.keyboard.press("Enter")


def score_pane(page) -> None:
    """Show the inspector's score settings: its title, instruments and pages."""
    if not page.is_visible("#inspector"):
        page.click("#inspectorToggle")
    page.click('#inspectorTabs [data-pane="score"]')


def show_instrument(page) -> None:
    """Put the instrument panel out below the score, if it isn't already."""
    if not page.is_visible('#dockTabs [data-dock="instrument"][aria-selected="true"]') or page.is_hidden("#dock"):
        page.keyboard.press("p")


def system_breaks(page, every: int) -> None:
    """Keep this many measures on each system, or fit them to the page if it's 0."""
    menu(page, "Format", "Measures per line…")
    if every:
        page.fill("#breaksCount", str(every))
    else:
        page.check('input[name="breaksMode"][value="fit"]')
    page.click("#breaksDialog button[type=submit]")


def transpose(page, key: int | None = None, interval: str = "", direction: str = "up") -> str:
    """Transpose as a person would, and return what the dialog said it would move."""
    menu(page, "Tools", "Transpose…")
    said = page.inner_text("#transposeWhat")
    if key is not None:
        page.select_option("#transposeKey", str(key))
    else:
        page.select_option("#transposeInterval", interval)
        page.select_option("#transposeDirection", direction)
    page.click("#transposeDialog button[type=submit]")
    return said


def test_writing(page, base: str, shots: Path | None, created: list[str]) -> None:
    page.goto(base)
    new_score(page, bars=8, time="4/4")
    score_id = page.evaluate("() => scoreId")
    created.append(score_id)
    check("blank score opens ready to type", page.get_attribute("#inputToggle", "aria-pressed") == "true")
    check("blank score hides the original panel", page.is_hidden("#original"))
    check("blank score hides mark as checked", page.is_hidden("#checked"))

    page.keyboard.press("5")
    page.keyboard.type("cdefgabc", delay=0)  # As fast as possible, to expose any race.
    settle(page)
    notes = read_notes(base, score_id)
    check("fast typing keeps every note, in order", pitched(notes) == ["C5", "D5", "E5", "F5", "G5", "A5", "B5", "C6"], pitched(notes))
    check("notes crossed into bar 2", [note[0] for note in notes if note[1] != "rest"] == [0, 0, 0, 0, 1, 1, 1, 1])

    page.keyboard.press("6")
    page.keyboard.press("e")
    settle(page)
    notes = read_notes(base, score_id)
    check("a chosen length is used", any(note[3] == "half" and note[1] == "E" for note in notes))
    page.keyboard.press("#")
    settle(page)
    check("sharp applies to the note just written", any(note[4] == "sharp" for note in read_notes(base, score_id)))
    page.keyboard.press("Shift+G")
    settle(page)
    check("shift stacks a chord", any(note[5] for note in read_notes(base, score_id)))

    page.keyboard.press("Control+z")
    page.keyboard.press("Control+z")
    settle(page)
    before = read_notes(base, score_id)
    cursor = lambda: page.evaluate("() => editor.cursor")
    start = cursor()
    page.keyboard.press("d")
    settle(page)
    after = cursor()
    page.keyboard.press("Control+z")
    settle(page)
    check("undo restores the score", read_notes(base, score_id) == before)
    check("undo puts the cursor back", cursor() == start)
    page.keyboard.press("Control+y")
    settle(page)
    check("redo brings it back", read_notes(base, score_id) != before)
    check("redo moves the cursor on", cursor() == after)
    page.keyboard.press("Control+z")
    settle(page)
    check("a second undo still lands in the right place", cursor() == start)

    box = page.locator("#caret").bounding_box()
    check("the entry cursor is visible", box is not None and box["height"] > 10, box)
    if shots:
        page.screenshot(path=str(shots / "entering.png"), full_page=True)

    page.keyboard.press("Escape")
    check("escape leaves entry mode", page.get_attribute("#inputToggle", "aria-pressed") == "false")

    first = page.locator("#pages g.note").first
    click_on(page, first)
    check("a note can be selected", page.locator("#pages g.selected").count() >= 1)
    page.keyboard.press("6")
    settle(page)
    notes = read_notes(base, score_id)
    check("a selected note changes length", notes[0][3] == "half", notes[:3])
    check("the note it covered has gone", notes[1][1] == "E", notes[:3])
    page.keyboard.press("Control+ArrowUp")
    settle(page)
    check("control up moves an octave", read_notes(base, score_id)[0][:3] == (0, "C", "6"))

    click_on(page, page.locator("#pages g.mRest").first)
    check("a whole-bar rest can be selected", page.locator("#pages g.selected").count() == 1)
    page.keyboard.press("Escape")

    bars = lambda: len({note[0] for note in read_notes(base, score_id)})
    menu(page, "Add", "Measures", "Insert one measure at end of score")
    settle(page)
    check("add bar adds one at the end", bars() == 9)
    click_on(page, page.locator("#pages g.note").first)
    menu(page, "Edit", "Delete selected measures")
    settle(page)
    check("delete bar removes it", bars() == 8)
    check("the deleted bar's signature moved on", ET.fromstring(fetch_text(base, f"/api/scores/{score_id}/score.musicxml")).find("part").find("measure").findtext("attributes/divisions") is not None)

    click_on(page, page.locator("#pages g.note").first)
    choose(page, "key:-2")
    settle(page)
    xml = fetch_text(base, f"/api/scores/{score_id}/score.musicxml")
    check("key change is saved", "<fifths>-2</fifths>" in xml)

    page.keyboard.press("Escape")
    choose(page, "time:3/4")
    settle(page)
    chips = page.locator("#barChecks .chip")
    check("bars that no longer fit are listed", chips.count() >= 1, chips.count() and chips.first.inner_text())
    chips.first.click()
    check("a bar check selects that bar", page.locator("#pages g.selected").count() >= 1)
    if shots:
        page.screenshot(path=str(shots / "bar_check.png"), full_page=True)
    page.keyboard.press("Control+z")
    settle(page)
    check("undo clears the bar check", page.locator("#barChecks .chip").count() == 0)
    page.keyboard.press("Escape")

    page.keyboard.press(" ")
    page.wait_for_function("() => document.querySelector('#play').getAttribute('aria-label') === 'Stop'")
    check("space starts playback", int(page.get_attribute("#play", "data-notes")) >= 5)
    page.wait_for_selector("#pages g.playing", timeout=4000)
    check("the playing note lights up", True)
    page.keyboard.press(" ")
    check("space stops playback", page.get_attribute("#play", "aria-label") == "Play" and page.locator("#pages g.playing").count() == 0)

    pdf = urllib.request.urlopen(f"{base}/api/scores/{score_id}/score.pdf").read()
    check("the PDF downloads", pdf[:4] == b"%PDF", len(pdf))

    kept = read_notes(base, score_id)
    page.reload()
    page.wait_for_selector("#pages svg")
    check("a reload keeps the score", read_notes(base, score_id) == kept)
    check("the library is folded away beside an open score", page.is_hidden("#library") and page.get_attribute("#libraryToggle", "aria-pressed") == "false")
    page.click("#libraryToggle")
    page.click(f'#historyList a[data-score="{score_id}"]')
    check("the library beside the score lists it as written here, and as the one open", "written here" in page.inner_text(f'#historyList a[data-score="{score_id}"]') and page.get_attribute(f'#historyList a[data-score="{score_id}"]', "aria-current") == "true")


def open_blank(page, base: str, created: list[str], bars: int = 4, staff: str = "treble") -> str:
    page.goto(base)
    new_score(page, staff, bars)
    created.append(page.evaluate("() => scoreId"))
    return created[-1]


def saved_score(base: str, score_id: str) -> ET.Element:
    return ET.fromstring(fetch_text(base, f"/api/scores/{score_id}/score.musicxml"))


def with_slow_server(page, slow: bool) -> None:
    """Hold every request back, so keys arrive faster than the answers."""
    page.evaluate("""slow => {
        window.realFetch ??= window.fetch;
        window.fetch = slow ? async (...request) => { await new Promise(done => setTimeout(done, 150)); return window.realFetch(...request); } : window.realFetch;
    }""", slow)


def click_staff(page, element_id: str, step: int, shift: bool = False) -> None:
    """Click over a note or rest at a chosen place: 0 is the top line, and each step is a line or space."""
    spot = page.evaluate("""([id, step]) => {
        const element = document.getElementById(id);
        element.scrollIntoView({ block: "center" });
        const lines = staffLines(element.closest("g.staff"));
        const box = element.getBoundingClientRect();
        return { x: box.left + box.width / 2, y: lines.top + step * lines.step };
    }""", [element_id, step])
    page.mouse.move(spot["x"], spot["y"])
    if shift:
        page.keyboard.down("Shift")
    page.mouse.click(spot["x"], spot["y"])
    if shift:
        page.keyboard.up("Shift")
    settle(page)


def stepped_over_chord(page) -> bool:
    start = page.evaluate("""() => {
        const chord = document.querySelector("#pages g.chord");
        editor.cursor = chord.querySelector("g.note").id;
        return editor.cursor;
    }""")
    page.keyboard.press("ArrowRight")
    settle(page)
    after = page.evaluate("() => document.getElementById(editor.cursor).closest('g.chord') === null")
    page.keyboard.press("ArrowLeft")
    settle(page)
    return after and page.evaluate("() => editor.cursor") == start


def test_clicking_notes(page, base: str, shots: Path | None, created: list[str]) -> None:
    score_id = open_blank(page, base, created, staff="piano")
    cursor = page.evaluate("() => editor.cursor")
    click_staff(page, cursor, 4)
    check("clicking the middle line writes B", pitched(read_notes(base, score_id)) == ["B4"], pitched(read_notes(base, score_id)))
    check("the ghost note shows while hovering", page.is_visible("#ghost"))
    written = page.evaluate("() => editor.last")
    click_staff(page, written, 8, shift=True)
    notes = read_notes(base, score_id)
    check("shift-click stacks a chord note", sorted(pitched(notes)) == ["B4", "E4"] and any(note[5] for note in notes), notes[:3])
    lower = page.evaluate("""() => {
        const staves = [...document.querySelectorAll("#pages g.staff")];
        return staves[1].querySelector("g.rest, g.mRest").id;
    }""")
    click_staff(page, lower, 0)
    bass = saved_score(base, score_id).find("part").find("measure")
    placed = [(note.findtext("staff"), note.findtext("pitch/step"), note.findtext("pitch/octave")) for note in bass.findall("note") if note.find("pitch") is not None]
    check("a click on the lower staff uses the bass clef", ("2", "A", "3") in placed, placed)
    check("the arrows step over a chord as one place", stepped_over_chord(page), page.evaluate("() => editor.cursor"))
    page.keyboard.press("Escape")
    settle(page)
    check("the ghost goes when entering stops", page.is_hidden("#ghost"))


def ghost_and_click(page) -> tuple[str | None, str | None]:
    """What the ghost says a click will write, and what a click there writes, the mouse not moved."""
    shown = " · ".join(page.inner_text("#ghost .tag").split(" · ")[:2]) if page.is_visible("#ghost") else None
    # Watched as it's sent, as a note written over the same note changes nothing to be seen.
    writes = []
    listener = lambda request: writes.append(request.url) if request.method == "POST" and "/notes/" in request.url else None
    page.on("request", listener)
    page.mouse.down()
    page.mouse.up()
    settle(page)
    page.remove_listener("request", listener)
    if not writes:
        return shown, None
    return shown, page.evaluate("() => { const note = document.getElementById(editor.last); return `${spelledName(note)} · ${whenOf(note)}`; }")


def test_the_ghost_keeps_up_with_the_page(page, base: str, created: list[str]) -> None:
    """The page moving under a pointer that stays put changes what a click there writes, and the ghost says so."""
    page.goto(base)
    page.click("#blankOpen")
    page.click('#quickStart [data-quick="piano"] .start')
    page.wait_for_selector("#pages svg")
    score_id = page.evaluate("() => scoreId")
    created.append(score_id)
    x, y = staff_point(page, page.evaluate("() => editor.cursor"), 6)
    page.mouse.move(x, y)
    check("the ghost shows where the pointer is", page.is_visible("#ghost") and page.inner_text("#ghost .tag") == "G4 · bar 1, beat 1", page.inner_text("#ghost .tag"))
    # Scrolled down by the room between the two staves, the pointer is over the left hand's.
    apart = page.evaluate("() => { const staves = document.querySelectorAll('#pages g.staff'); return staffLines(staves[1]).top - staffLines(staves[0]).top; }")
    page.mouse.wheel(0, apart)
    page.wait_for_function("apart => Math.abs($('desk').scrollTop - apart) < 2", arg=apart)
    page.wait_for_timeout(100)
    shown, written = ghost_and_click(page)
    check("after the wheel scrolls the page, a click writes what the ghost shows", shown is not None and shown == written, (shown, written))
    page.keyboard.press("Control+=")
    shown, written = ghost_and_click(page)
    check("and after a zoom", shown == written, (shown, written))
    # Fitted to the width, a narrower window draws the music smaller.
    page.select_option("#zoomChoice", "width")
    cursor = page.evaluate("() => { document.getElementById(editor.cursor).scrollIntoView({ block: 'center' }); return editor.cursor; }")
    x, y = staff_point(page, cursor, 6)
    page.mouse.move(x, y)
    size = page.viewport_size
    page.set_viewport_size({"width": 940, "height": size["height"]})
    page.wait_for_timeout(200)
    shown, written = ghost_and_click(page)
    check("and after the window is resized", shown == written, (shown, written))
    page.set_viewport_size(size)
    page.keyboard.press("Escape")
    settle(page)


def ghost_is_current(page) -> bool:
    """Say whether the ghost shows what it would if drawn afresh where the pointer is."""
    return page.evaluate("() => { const shown = [$('ghost').hidden, $('ghost').dataset.voice, $('ghost').innerHTML]; drawGhost(pointer.x, pointer.y, pointer.shift); return JSON.stringify(shown) === JSON.stringify([$('ghost').hidden, $('ghost').dataset.voice, $('ghost').innerHTML]); }")


def test_a_click_writes_what_the_ghost_shows(page, base: str, created: list[str]) -> None:
    """One rule: a click writes exactly the note the ghost shows, and where it shows none, nothing."""
    score_id = open_blank(page, base, created, staff="piano")
    page.keyboard.press("Escape")
    settle(page)
    x, y = staff_point(page, page.evaluate("() => document.querySelector('#pages g.staff g.mRest, #pages g.staff g.rest').id"), 6)
    page.mouse.move(x, y)
    page.keyboard.press("n")
    settle(page)
    check("starting note input with the pointer on the staff shows the ghost there at once", page.is_visible("#ghost") and page.inner_text("#ghost .tag").startswith("G4 · bar 1, beat 1"), page.is_visible("#ghost"))
    page.keyboard.press("6")
    settle(page)
    check("a new length shows on the ghost before the pointer moves", ghost_is_current(page))
    page.keyboard.press("Control+Alt+2")
    settle(page)
    check("and a new voice in its colour", page.get_attribute("#ghost", "data-voice") == "2" and ghost_is_current(page), page.get_attribute("#ghost", "data-voice"))
    shown, written = ghost_and_click(page)
    detail = page.evaluate("() => { const note = document.getElementById(editor.last); return [score.notes[note.id][3], layerNumber(note) + 1]; }") if written else None
    check("and a click writes that note, in that length and voice", shown is not None and shown == written and detail == ["half", 2], (shown, written, detail))
    # Well beyond five ledger lines above the top staff, where only the title is.
    lines = page.evaluate("() => { const lines = staffLines(document.querySelector('#pages g.staff')); return [lines.left + 40, lines.top, lines.step]; }")
    page.mouse.move(lines[0], lines[1] - lines[2] * 13)
    before = read_notes(base, score_id)
    shown, written = ghost_and_click(page)
    check("far from any staff no ghost shows, and a click writes nothing", shown is None and written is None and read_notes(base, score_id) == before, (shown, written))
    page.keyboard.press("Escape")
    settle(page)


def test_end_of_score(page, base: str, created: list[str]) -> None:
    score_id = open_blank(page, base, created, bars=1)
    page.keyboard.press("5")
    page.keyboard.type("cdef", delay=0)
    settle(page)
    bars = lambda: len(saved_score(base, score_id).find("part").findall("measure"))
    check("filling the last bar adds no empty bar", bars() == 1, bars())
    check("the cursor waits past the last note", page.evaluate("() => editor.cursor.startsWith('after:')"))
    check("the caret still shows at the end", page.is_visible("#caret"))
    box, note = page.evaluate("""() => {
        const last = document.getElementById(editor.cursor.slice(6)).getBoundingClientRect();
        return [$("caret").getBoundingClientRect().left, last.right];
    }""")
    check("the caret sits right of the last note", box > note, (box, note))
    page.keyboard.press("g")
    settle(page)
    check("the next note adds the bar", bars() == 2, bars())
    page.keyboard.press("Control+z")
    settle(page)
    check("undo at the end takes the bar away again", bars() == 1 and page.evaluate("() => editor.cursor.startsWith('after:')"), bars())
    page.keyboard.press("ArrowLeft")
    settle(page)
    last_note = page.evaluate("""() => [...document.querySelectorAll("#pages g.note")].at(-1).id""")
    check("left from the end lands on the last note", page.evaluate("() => editor.cursor") == last_note)
    page.keyboard.press("ArrowRight")
    settle(page)
    check("right from the last note goes back past it", page.evaluate("() => editor.cursor.startsWith('after:')"))
    page.keyboard.press("6")
    page.keyboard.press("ArrowLeft")
    page.keyboard.press("g")
    settle(page)
    root = saved_score(base, score_id)
    ties = len(root.findall(".//tie[@type='start']"))
    check("a note over the barline is split and tied", ties == 1 and bars() == 2, (ties, bars()))


def test_quick_keys(page, base: str, created: list[str]) -> None:
    """Keys that change what the next note will be must only reach the notes typed after them."""
    score_id = open_blank(page, base, created)
    with_slow_server(page, True)
    page.keyboard.press("5")
    page.keyboard.type("cd", delay=0)
    page.keyboard.press("6")
    page.keyboard.type("e", delay=0)
    page.keyboard.press("5")
    page.keyboard.press(".")
    page.keyboard.type("f", delay=0)
    page.keyboard.press(".")
    page.keyboard.type("g", delay=0)
    settle(page)
    with_slow_server(page, False)
    root = saved_score(base, score_id)
    written = [(note.findtext("pitch/step"), note.findtext("type"), len(note.findall("dot"))) for note in root.iter("note") if note.find("pitch") is not None]
    check("each length reaches only the notes after it", written == [("C", "quarter", 0), ("D", "quarter", 0), ("E", "half", 0), ("F", "quarter", 1), ("G", "quarter", 0)], written)
    with_slow_server(page, True)
    page.keyboard.press("ArrowLeft")
    page.keyboard.press("ArrowLeft")
    page.keyboard.press("a")
    settle(page)
    with_slow_server(page, False)
    steps = pitched(read_notes(base, score_id))
    check("arrows and the next note stay in order", steps == ["C5", "D5", "E5", "A5", "G5"], steps)
    with_slow_server(page, True)
    page.keyboard.type("bc", delay=0)
    page.keyboard.press("Escape")
    settle(page)
    with_slow_server(page, False)
    check("notes typed just before stopping are kept", pitched(read_notes(base, score_id)) == ["C5", "D5", "E5", "A5", "B5", "C6"], pitched(read_notes(base, score_id)))


def test_triplets(page, base: str, created: list[str]) -> None:
    score_id = open_blank(page, base, created)
    page.keyboard.press("5")
    page.keyboard.press("Control+3")
    settle(page)
    check("a triplet asks for eighths", page.evaluate("() => editor.type") == "eighth", page.evaluate("() => editor.type"))
    page.keyboard.type("cde", delay=0)
    settle(page)
    root = saved_score(base, score_id)
    members = [note for note in root.find("part").find("measure").findall("note") if note.find("time-modification") is not None]
    check("typing fills the triplet", [note.findtext("pitch/step") for note in members] == ["C", "D", "E"], len(members))
    check("the triplet is drawn with its number", page.locator("#pages g.tupletNum").count() == 1)
    check("the triplet is beamed", page.locator("#pages g.beam").count() >= 1)
    check("the bar still adds up", page.is_hidden("#barChecks"))
    page.keyboard.press("5")
    page.keyboard.press("g")
    settle(page)
    notes = read_notes(base, score_id)
    check("the note after a triplet is ordinary", notes[3][1] == "G" and notes[3][3] == "quarter", notes[3])
    page.keyboard.press("Escape")
    first = page.locator("#pages g.note").first
    click_on(page, first)
    page.keyboard.press("Control+3")
    settle(page)
    check("a triplet can be taken away again", not list(saved_score(base, score_id).iter("time-modification")))
    page.keyboard.press("Control+z")
    settle(page)
    check("undo brings the triplet back", len(list(saved_score(base, score_id).iter("time-modification"))) == 3)
    page.click("#tripletButton")
    settle(page)
    check("the triplet button does the same", not list(saved_score(base, score_id).iter("time-modification")))


def test_selection(page, base: str, shots: Path | None, created: list[str]) -> None:
    score_id = open_blank(page, base, created)
    page.keyboard.press("5")
    page.keyboard.type("cdefg", delay=0)
    settle(page)
    page.keyboard.press("Escape")
    notes = page.locator("#pages g.note")
    click_on(page, notes.nth(0))
    box = notes.nth(2).locator(".notehead").bounding_box()
    page.keyboard.down("Shift")
    page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    page.keyboard.up("Shift")
    settle(page)
    highlighted = lambda: page.locator("#pages g.selected").count()
    check("shift-click selects a stretch", highlighted() == 3, highlighted())
    page.keyboard.press("Shift+ArrowRight")
    settle(page)
    check("shift and an arrow grow it", highlighted() == 4, highlighted())
    page.keyboard.press("Shift+ArrowLeft")
    settle(page)
    check("shift and the other arrow shrink it", highlighted() == 3, highlighted())
    if shots:
        page.screenshot(path=str(shots / "selection.png"), full_page=True)
    version = page.evaluate("() => score.canUndo")
    page.keyboard.press("ArrowUp")
    settle(page)
    raised = [(step, sign) for _, step, _, _, sign, _ in read_notes(base, score_id)[:4]]
    check("up moves the whole stretch a semitone", raised == [("C", "sharp"), ("D", "sharp"), ("F", ""), ("F", "")], raised)
    check("the selection is still there after the edit", highlighted() == 3, highlighted())
    page.keyboard.press("Control+z")
    settle(page)
    check("one undo reverses the whole stretch", pitched(read_notes(base, score_id))[:4] == ["C5", "D5", "E5", "F5"] and version)
    page.keyboard.press("Control+c")
    settle(page)
    check("copying enables paste", menu_offers(page, "Edit", "Paste"))
    rest_in_bar_three = page.evaluate("""() => {
        const measures = [...document.querySelectorAll("#pages g.measure")];
        return measures[2].querySelector("g.rest, g.mRest").id;
    }""")
    click_on(page, page.locator(f"[id='{rest_in_bar_three}']"))
    page.keyboard.press("Control+v")
    settle(page)
    placed = [(bar, step) for bar, step, *_ in read_notes(base, score_id) if bar == 2 and step != "rest"]
    check("paste writes into the chosen bar", [step for _, step in placed] == ["C", "D", "E"], placed)
    page.keyboard.press("Control+a")
    settle(page)
    check("select all takes every note", highlighted() >= 8, highlighted())
    click_on(page, page.locator("#pages g.note").nth(0))
    check("clicking again drops the stretch", highlighted() == 1, highlighted())
    click_on(page, page.locator("#pages g.note").nth(1))
    page.keyboard.press("Control+x")
    settle(page)
    check("cut leaves a rest behind", pitched(read_notes(base, score_id))[:2] == ["C5", "E5"], pitched(read_notes(base, score_id))[:3])

    other = open_blank(page, base, created)
    page.keyboard.press("Escape")
    click_on(page, page.locator("#pages g.rest, #pages g.mRest").first)
    check("the clip survives opening another score", menu_offers(page, "Edit", "Paste"))
    page.keyboard.press("Control+v")
    settle(page)
    check("the last thing cut is what gets pasted", pitched(read_notes(base, other)) == ["D5"], pitched(read_notes(base, other)))


def test_lyrics(page, base: str, shots: Path | None, created: list[str]) -> None:
    score_id = open_blank(page, base, created)
    page.keyboard.press("5")
    page.keyboard.type("cdef", delay=0)
    settle(page)
    page.keyboard.press("Escape")
    click_on(page, page.locator("#pages g.note").first)
    page.keyboard.press("Control+l")
    check("the lyric box opens", page.is_visible("#lyricInput"))
    page.keyboard.type("hal-le-lu now", delay=20)
    page.keyboard.press("Enter")
    settle(page)
    root = saved_score(base, score_id)
    found = [(item.findtext("syllabic"), item.findtext("text")) for item in root.iter("lyric")]
    check("words and syllables land on the right notes", found == [("begin", "hal"), ("middle", "le"), ("end", "lu"), ("single", "now")], found)
    check("the lyric box closes", page.is_hidden("#lyricInput"))
    check("lyrics are drawn", "hal" in page.inner_text("#pages"))
    check("typing a lyric played nothing and wrote no notes", len(pitched(read_notes(base, score_id))) == 4)
    click_on(page, page.locator("#pages g.note .notehead").nth(1))
    page.keyboard.press("Control+l")
    settle(page)
    check("reopening shows the syllable", page.input_value("#lyricInput") == "le", page.input_value("#lyricInput"))
    page.keyboard.press("Escape")
    check("escape leaves the lyric alone", any(item.findtext("text") == "le" for item in saved_score(base, score_id).iter("lyric")))
    if shots:
        page.screenshot(path=str(shots / "lyrics.png"), full_page=True)

    click_on(page, page.locator("#pages g.note").last)
    page.keyboard.press("Control+l")
    settle(page)
    page.keyboard.type("wonderfully-overlong")
    page.keyboard.press("Enter")
    settle(page)
    click_on(page, page.locator("#pages g.note").last)
    page.keyboard.press("n")
    settle(page)
    page.keyboard.press("ArrowLeft")  # Writing starts after the note selected: back onto it.
    settle(page)
    head = page.locator("#pages g.note").last.locator(".notehead").bounding_box()
    caret = page.locator("#caret").bounding_box()
    middle_gap = abs(caret["x"] + caret["width"] / 2 - (head["x"] + head["width"] / 2))
    check("the caret sits on the note, not on its long lyric", middle_gap < 8, middle_gap)
    page.keyboard.press("Escape")

    # A hyphen on the last note has no next note to go to, and the letters after it must stay in the box.
    notes_before = page.locator("#pages g.note").count()
    for label, delay in (("at typing speed", 150), ("all at once", 0)):
        click_on(page, page.locator("#pages g.note").last)
        page.keyboard.press("Control+l")
        settle(page)
        page.keyboard.type("won-der", delay=delay)
        page.keyboard.press("Enter")
        settle(page)
        last_lyric = list(saved_score(base, score_id).iter("lyric"))[-1].findtext("text")
        check(f"the word stays whole on the last note, {label}", last_lyric == "won-der", last_lyric)
        check(f"its letters write no notes, {label}", page.locator("#pages g.note").count() == notes_before)
        check(f"the box closes after it, {label}", not page.is_visible("#lyricInput"))
    click_on(page, page.locator("#pages g.note").last)
    page.keyboard.press("Control+l")
    settle(page)
    page.keyboard.type("end-", delay=150)
    settle(page)
    page.keyboard.press("Escape")
    finished = list(saved_score(base, score_id).iter("lyric"))[-1]
    check("a hyphen left on the last note joins nothing", (finished.findtext("text"), finished.findtext("syllabic")) in (("end", "single"), ("end", "end")), finished.findtext("syllabic"))
    page.keyboard.press("Escape")
    settle(page)

    score_id = open_blank(page, base, created)
    page.keyboard.press("5")
    page.keyboard.type("cdef", delay=0)
    settle(page)
    page.keyboard.press("Escape")
    click_on(page, page.locator("#pages g.note").first)
    with_slow_server(page, True)
    page.keyboard.press("Control+l")
    settle(page)
    page.keyboard.type("one two three four", delay=0)
    page.keyboard.press("Enter")
    settle(page)
    with_slow_server(page, False)
    found = [item.findtext("text") for item in saved_score(base, score_id).iter("lyric")]
    check("words typed faster than the server stay on their own notes", found == ["one", "two", "three", "four"], found)


def test_titles_and_repeats(page, base: str, shots: Path | None, created: list[str]) -> None:
    score_id = open_blank(page, base, created, bars=4)
    page.keyboard.press("Escape")
    menu(page, "File", "Title and composer…")
    page.fill("#titleInput", "Test Song")
    page.fill("#composerInput", "A. Writer")
    page.keyboard.press("Enter")
    settle(page)
    check("the dialog closes once its fields are saved", page.is_hidden("#projectDialog"))
    root = saved_score(base, score_id)
    check("the title is saved", root.findtext("work/work-title") == "Test Song", root.findtext("work/work-title"))
    printed = page.evaluate("""() => document.querySelector("#pages .pgHead")?.textContent ?? "" """)
    check("title and composer are printed", "Test Song" in printed and "A. Writer" in printed, printed.split())
    page.reload()
    page.wait_for_selector("#pages svg")
    check("the title names the score's tab after reloading", page.inner_text("#scoreName") == "Test Song")
    menu(page, "File", "Title and composer…")
    check("the title is shown again where it's changed", page.input_value("#titleInput") == "Test Song" and page.input_value("#composerInput") == "A. Writer")
    page.keyboard.press("Escape")
    title = page.evaluate("""() => {
        const box = [...document.querySelectorAll("#pages .pgHead text")].find(text => text.textContent.includes("Test Song")).getBoundingClientRect();
        return { x: box.left + box.width / 2, y: box.top + box.height / 2 };
    }""")
    page.mouse.dblclick(title["x"], title["y"])
    check("double-clicking the title opens it to change", page.is_visible("#projectDialog") and page.input_value("#titleInput") == "Test Song")
    page.keyboard.press("Escape")

    rests = page.locator("#pages g.mRest, #pages g.rest")
    click_on(page, rests.nth(1))
    choose(page, "repeat:backward")
    settle(page)
    click_on(page, page.locator("#pages g.mRest, #pages g.rest").nth(1))
    choose(page, "ending:1")
    settle(page)
    click_on(page, page.locator("#pages g.mRest, #pages g.rest").nth(2))
    choose(page, "ending:2")
    settle(page)
    played = json.loads(fetch_text(base, f"/api/scores/{score_id}/playback"))["total"]
    root = saved_score(base, score_id)
    check("repeats are saved", len(list(root.iter("repeat"))) == 1 and len(list(root.iter("ending"))) >= 2)
    check("the repeat plays bars 1, 2, 1, 3, 4", played == 20, played)
    page.keyboard.press("Control+z")
    page.keyboard.press("Control+z")
    settle(page)
    click_on(page, page.locator("#pages g.mRest, #pages g.rest").nth(1))
    bar_three = page.locator("#pages g.mRest, #pages g.rest").nth(2).bounding_box()
    page.keyboard.down("Shift")
    page.mouse.click(bar_three["x"] + bar_three["width"] / 2, bar_three["y"] + bar_three["height"] / 2)
    page.keyboard.up("Shift")
    settle(page)
    choose(page, "ending:1")
    settle(page)
    measures = saved_score(base, score_id).find("part").findall("measure")
    starts = [len(measure.findall("barline[@location='left']/ending")) for measure in measures]
    stops = [len(measure.findall("barline[@location='right']/ending")) for measure in measures]
    check("an ending covers a selected stretch of bars", starts == [0, 1, 0, 0] and stops == [0, 0, 1, 0], (starts, stops))
    if shots:
        page.screenshot(path=str(shots / "repeats.png"), full_page=True)
    listed = json.loads(fetch_text(base, "/api/scores"))
    check("the score list uses the title", any(item.get("title") == "Test Song" for item in listed))


# Render what playback would send to the speakers, then measure which pitch sounds in each stretch.
HEAR = """async () => {
    const data = await (await fetch(`/api/scores/${scoreId}/playback`)).json();
    const beat = 60 / data.tempo;
    const rate = 44100;
    const audio = new OfflineAudioContext(1, Math.ceil((data.total * beat + 0.3) * rate), rate);
    schedule(audio, data, 0, 0);
    const samples = (await audio.startRendering()).getChannelData(0);
    const strength = (from, to, midi) => {
        const frequency = 440 * 2 ** ((midi - 69) / 12);
        const step = 2 * Math.PI * frequency / rate;
        let real = 0, imaginary = 0;
        for (let index = from; index < to; index++) {
            real += samples[index] * Math.cos(index * step);
            imaginary += samples[index] * Math.sin(index * step);
        }
        return Math.hypot(real, imaginary) / (to - from);
    };
    const heard = [];
    for (let at = 0; at < data.total; at += 0.5) {
        const from = Math.floor((at + 0.1) * beat * rate);
        const to = Math.floor((at + 0.4) * beat * rate);
        let best = null, loudest = 0.01;
        for (let midi = 36; midi <= 96; midi++) {
            const level = strength(from, to, midi);
            if (level > loudest) { best = midi; loudest = level; }
        }
        heard.push(best);
    }
    // A tied note keeps sounding, so compare the sound across each join with the sound after it.
    const steady = position => {
        const at = Math.floor(position * beat * rate);
        const width = Math.floor(0.03 * rate);
        return strength(at - width, at + width, 79) / strength(at + width * 3, at + width * 5, 79);
    };
    return { heard, tempo: data.tempo, seconds: samples.length / rate, plainJoin: steady(5), tiedJoin: steady(6) };
}"""


def notes_with(root: ET.Element, path: str) -> list[ET.Element]:
    return [note for note in root.iter("note") if note.find(path) is not None]


def written_melody(page, base: str, created: list[str], bars: int = 4, staff: str = "treble", tune: str = "cdefgabc") -> str:
    """Open a blank score, write a melody in quarter notes and stop entering."""
    score_id = open_blank(page, base, created, bars=bars, staff=staff)
    page.keyboard.press("5")
    page.keyboard.type(tune, delay=0)
    settle(page)
    page.keyboard.press("Escape")
    settle(page)
    return score_id


def select_notes(page, first: int, last: int | None = None) -> None:
    """Click a note, and shift-click another to select the stretch between them."""
    click_on(page, page.locator("#pages g.note").nth(first))
    settle(page)
    if last is not None:
        page.keyboard.down("Shift")
        click_on(page, page.locator("#pages g.note").nth(last))
        page.keyboard.up("Shift")
        settle(page)


def press(page, key: str) -> None:
    page.keyboard.press(key)
    settle(page)


def test_musescore_keys(page, base: str, created: list[str]) -> None:
    """The keys someone coming from MuseScore reaches for: semitones, letters, Q and W, intervals, measures."""
    score_id = written_melody(page, base, created)
    first = lambda: read_notes(base, score_id)[0][1:5]
    tune = ["C5", "D5", "E5", "F5", "G5", "A5", "B5", "C6"]
    whole_tune = lambda: pitched(read_notes(base, score_id)) == tune and all(note[3] == "quarter" and not note[4] for note in read_notes(base, score_id)[:8])

    select_notes(page, 0)
    press(page, "ArrowUp")
    check("up raises a note a semitone, written with a sharp", first() == ("C", "5", "quarter", "sharp"), first())
    press(page, "Control+z")
    check("undo takes the semitone back", first() == ("C", "5", "quarter", ""), first())
    press(page, "Control+y")
    check("redo raises it again", first() == ("C", "5", "quarter", "sharp"), first())
    select_notes(page, 0)
    press(page, "ArrowDown")
    press(page, "ArrowDown")
    check("down lowers it a semitone each time, to a plain note where there is one", first() == ("B", "4", "quarter", ""), first())
    press(page, "ArrowDown")
    check("and to a flat where there isn't", first() == ("B", "4", "quarter", "flat"), first())
    press(page, "Control+z")
    press(page, "Alt+Shift+ArrowUp")
    check("alt, shift and up move a note one step of the scale", first() == ("C", "5", "quarter", ""), first())
    press(page, "Alt+Shift+ArrowDown")
    check("and down again", first() == ("B", "4", "quarter", ""), first())
    press(page, "Alt+Shift+ArrowUp")
    check("the tune is whole again", whole_tune(), pitched(read_notes(base, score_id)))

    select_notes(page, 0)
    press(page, "e")
    check("a letter renames the selected note", first() == ("E", "5", "quarter", ""), first())
    check("and leaves the notes after it alone", pitched(read_notes(base, score_id))[1:] == tune[1:])
    press(page, "a")
    check("taking the octave nearest where it was", first() == ("A", "5", "quarter", ""), first())
    press(page, "Control+z")
    press(page, "Control+z")
    check("each renaming is undone on its own", whole_tune(), pitched(read_notes(base, score_id)))
    press(page, "Control+y")
    check("and redone", first() == ("E", "5", "quarter", ""), first())
    press(page, "Control+z")
    click_on(page, page.locator("#pages g.mRest").first)
    settle(page)
    press(page, "g")
    notes = read_notes(base, score_id)
    check("a letter on a selected whole-measure rest writes a note that long", notes[8][1:4] == ("G", "5", "whole") or notes[8][1:4] == ("G", "6", "whole"), notes[8])
    press(page, "Control+z")

    select_notes(page, 0)
    press(page, "w")
    notes = read_notes(base, score_id)
    check("W makes a note twice as long, over the next", notes[0][3] == "half" and notes[1][1] == "E", notes[:3])
    press(page, "Control+z")
    check("undo gives the covered note back", whole_tune())
    select_notes(page, 0)
    press(page, "q")
    notes = read_notes(base, score_id)
    check("Q makes it half as long and leaves a rest", notes[0][3] == "eighth" and notes[1][1] == "rest" and notes[1][3] == "eighth", notes[:3])
    press(page, "Control+z")
    select_notes(page, 0)
    press(page, "Shift+W")
    head = saved_score(base, score_id).find(".//note")
    check("shift and W go to the dotted length", head.findtext("type") == "quarter" and len(head.findall("dot")) == 1)
    press(page, "Shift+W")
    head = saved_score(base, score_id).find(".//note")
    check("and on to the next plain one", head.findtext("type") == "half" and not head.findall("dot"))
    press(page, "Shift+Q")
    head = saved_score(base, score_id).find(".//note")
    check("shift and Q come back down through it", head.findtext("type") == "quarter" and len(head.findall("dot")) == 1)
    for _ in range(3):
        press(page, "Control+z")
    check("three undos put the tune back", whole_tune(), read_notes(base, score_id)[:5])

    select_notes(page, 0)
    press(page, "Alt+3")
    notes = read_notes(base, score_id)
    check("alt and 3 add a third above", notes[0][1:3] == ("C", "5") and notes[1][1:3] == ("E", "5") and notes[1][5], notes[:3])
    press(page, "Control+z")
    select_notes(page, 0)
    press(page, "Alt+8")
    notes = read_notes(base, score_id)
    check("alt and 8 add an octave above", notes[1][1:3] == ("C", "6") and notes[1][5], notes[:3])
    press(page, "Control+z")
    select_notes(page, 0)
    press(page, "Shift+G")
    notes = read_notes(base, score_id)
    check("shift and a letter add that note to the selected note's chord", notes[1][1:3] == ("G", "5") and notes[1][5], notes[:3])
    press(page, "Control+z")
    check("undo takes the added note off", whole_tune())

    ids = page.evaluate("() => [...document.querySelectorAll('#pages g.note')].map(note => note.id)")
    chosen = lambda: page.evaluate("() => selected")
    select_notes(page, 1)
    press(page, "Control+ArrowRight")
    check("control and right go to the next measure's first note", chosen() == ids[4], ids.index(chosen()) if chosen() in ids else chosen())
    press(page, "ArrowRight")
    press(page, "Control+ArrowLeft")
    check("control and left go to the start of this measure first", chosen() == ids[4])
    press(page, "Control+ArrowLeft")
    check("and then to the measure before", chosen() == ids[0])
    press(page, "Control+End")
    last = page.evaluate("() => [...document.querySelectorAll('#pages g.measure')].at(-1).contains(document.getElementById(selected))")
    check("control and End go to the end of the staff", last)
    press(page, "Control+Home")
    check("control and Home go back to its start", chosen() == ids[0])
    press(page, "Control+Shift+ArrowRight")
    check("with shift, a measure key stretches the selection", page.evaluate("() => range?.ids.length") == 5, page.evaluate("() => range?.ids.length"))
    press(page, "Control+Shift+End")
    check("and to the end of the staff", page.evaluate("() => range?.ids.length") == 10, page.evaluate("() => range?.ids.length"))
    press(page, "Escape")

    select_notes(page, 1)
    page.click('#noteBar [data-action="doubleSharp"]')
    settle(page)
    check("the toolbar's double sharp goes on the selected note", read_notes(base, score_id)[1][1:5] == ("D", "5", "quarter", "double-sharp"), read_notes(base, score_id)[1])
    check("and is drawn with its own sign", page.locator("#pages g.accid").count() == 1)
    select_notes(page, 2, 3)
    page.click('#noteBar [data-action="doubleFlat"]')
    settle(page)
    flats = [note[4] for note in read_notes(base, score_id)[:4]]
    check("the toolbar's double flat goes on a whole selection", flats == ["", "double-sharp", "flat-flat", "flat-flat"], flats)
    check("and the toolbar shows it on them", page.get_attribute('#noteBar [data-action="doubleFlat"]', "aria-pressed") == "true")
    press(page, "Control+z")
    press(page, "Control+z")
    check("each is undone in one step", whole_tune())
    press(page, "Control+y")
    check("and redone", read_notes(base, score_id)[1][4] == "double-sharp")
    press(page, "Control+z")
    press(page, "Escape")

    press(page, "n")
    press(page, "5")
    pressed = lambda: page.get_attribute('#lengths button[aria-pressed="true"]', "data-type")
    press(page, "w")
    check("while entering notes, W picks the next longer duration", pressed() == "half", pressed())
    press(page, "q")
    press(page, "q")
    check("and Q the next shorter", pressed() == "eighth", pressed())
    press(page, "Shift+W")
    check("with shift they step through the dot", pressed() == "eighth" and page.get_attribute("#dotButton", "aria-pressed") == "true")
    press(page, "Shift+W")
    check("and off it again", pressed() == "quarter" and page.get_attribute("#dotButton", "aria-pressed") == "false")
    check("choosing a duration writes nothing", whole_tune())
    press(page, "Escape")


def drawn_signs(page, kind: str) -> list[str]:
    """List the symbols drawn for one kind of thing on the pages, by their codes."""
    return page.evaluate("""kind => [...document.querySelectorAll(`#pages g.${kind} use`)]
        .map(use => (use.getAttribute("xlink:href") ?? use.getAttribute("href")).slice(1, 5))""", kind)


def test_time_signs(page, base: str, shots: Path | None, created: list[str]) -> None:
    page.goto(base)
    new_score(page, "treble", 4, "2/2/cut")
    score_id = page.evaluate("() => scoreId")
    created.append(score_id)
    press(page, "Escape")
    times = lambda: [(index, found.findtext("beats"), found.get("symbol")) for index, measure in enumerate(saved_score(base, score_id).find("part").findall("measure")) for found in measure.findall("attributes/time")]
    check("a new score can start in cut time", times() == [(0, "2", "cut")], times())
    check("which is drawn as its sign and not as numbers", drawn_signs(page, "meterSig") == ["E08B"], drawn_signs(page, "meterSig"))
    click_on(page, page.locator("#pages g.mRest").nth(2))
    settle(page)
    choose(page, "time:common")
    settle(page)
    check("the palette's common time changes the time from the selected measure", times() == [(0, "2", "cut"), (2, "4", "common")], times())
    check("and both signs are drawn", drawn_signs(page, "meterSig") == ["E08B", "E08A"], drawn_signs(page, "meterSig"))
    if shots:
        page.screenshot(path=str(shots / "time-signs.png"), full_page=True)
    press(page, "Control+z")
    check("undo takes the change back", times() == [(0, "2", "cut")], times())
    press(page, "Control+y")
    check("redo makes it again", times() == [(0, "2", "cut"), (2, "4", "common")], times())
    click_on(page, page.locator("#pages g.mRest").nth(2))
    settle(page)
    choose(page, "time:4/4")
    settle(page)
    check("numbers replace a sign of the same time", times() == [(0, "2", "cut"), (2, "4", None)] and drawn_signs(page, "meterSig") == ["E08B", "E084", "E084"], (times(), drawn_signs(page, "meterSig")))
    click_on(page, page.locator("#pages g.mRest").first)
    settle(page)
    choose(page, "time:cut")
    settle(page)
    check("choosing the sign already there changes nothing that's written", times() == [(0, "2", "cut"), (2, "4", None)], times())


def test_barlines(page, base: str, shots: Path | None, created: list[str]) -> None:
    score_id = written_melody(page, base, created, bars=8, tune="cdefgabcdefgabcdefgabcdefgabc")
    styles = lambda: [measure.findtext("barline/bar-style") for measure in saved_score(base, score_id).find("part").findall("measure")]
    check("a new score ends with a final barline", styles() == [None] * 7 + ["light-heavy"], styles())
    wanted = {"double": "light-light", "dashed": "dashed", "final": "light-heavy", "heavy": "heavy", "heavyDouble": "heavy-heavy", "dotted": "dotted"}
    for measure, style in enumerate(wanted):
        select_notes(page, measure * 4)
        choose(page, f"barline:{style}")
        settle(page)
    check("each palette barline ends the selected note's measure", styles() == [*wanted.values(), None, "light-heavy"], styles())
    if shots:
        page.screenshot(path=str(shots / "barlines.png"), full_page=True)
    press(page, "Control+z")
    check("undo takes the last one off", styles()[5] is None, styles())
    press(page, "Control+y")
    check("redo puts it back", styles()[5] == "dotted", styles())
    select_notes(page, 0, 6)
    choose(page, "barline:dashed")
    settle(page)
    check("with a stretch selected the barline goes at its end", styles()[:2] == ["light-light", "dashed"], styles())
    select_notes(page, 1)
    choose(page, "barline:single")
    settle(page)
    check("a single barline makes it plain again", styles()[0] is None, styles())
    select_notes(page, 4)
    choose(page, "barline:backward")
    settle(page)
    root = saved_score(base, score_id)
    check("a repeat sign takes a styled barline's place", root.find("part").findall("measure")[1].find("barline/repeat") is not None)
    select_notes(page, 4)
    choose(page, "barline:double")
    settle(page)
    second = saved_score(base, score_id).find("part").findall("measure")[1]
    check("and a barline takes a repeat sign's", second.find("barline/repeat") is None and second.findtext("barline/bar-style") == "light-light")
    press(page, "Escape")
    menu(page, "Add", "Measures", "Insert one measure at end of score")
    settle(page)
    check("a measure added at the end takes the final barline with it", styles()[-2:] == [None, "light-heavy"] and len(styles()) == 9, styles())
    check("nothing selected, the inspector shows the score and no barlines", page.is_visible("#propScore") and inspector_cell(page, "barline:double").count() == 0)
    page.keyboard.press("Control+Shift+P")
    page.fill("#commandInput", "double barline")
    check("and the command palette offers a barline only with a measure to put it on", page.get_attribute('#commandList li[data-cell="barline:double"]', "aria-disabled") == "true")
    page.keyboard.press("Escape")


def right_click(page, x: float, y: float) -> list[str]:
    """Right-click a point and return what the menu that opens offers."""
    page.mouse.click(x, y, button="right")
    settle(page)
    return page.evaluate("""() => [...document.querySelectorAll(".menu")].at(-1)
        ? [...[...document.querySelectorAll(".menu")].at(-1).querySelectorAll("button")].map(button => button.querySelector("span").textContent) : []""")


def pick(page, label: str) -> None:
    page.locator(".menu").last.locator(f'button:has(span:text-is("{label}"))').click()
    settle(page)


def centre_of(page, selector: str, index: int = 0) -> tuple[float, float]:
    box = page.evaluate("""([selector, index]) => {
        const found = document.querySelectorAll(selector)[index];
        const box = found.matches("g.note") ? headBox(found) : found.getBoundingClientRect();
        return [(box.left + box.right) / 2, (box.top + box.bottom) / 2];
    }""", [selector, index])
    return box[0], box[1]


def test_context_menu(page, base: str, created: list[str]) -> None:
    score_id = written_melody(page, base, created)
    tune = pitched(read_notes(base, score_id))
    ids = page.evaluate("() => [...document.querySelectorAll('#pages g.note')].map(note => note.id)")
    measures = lambda: len(saved_score(base, score_id).find("part").findall("measure"))

    offered = right_click(page, *centre_of(page, "#pages g.note", 1))
    check("right-clicking a note selects it", page.evaluate("() => selected") == ids[1])
    check("and opens a menu with the Edit menu's actions", offered[:4] == ["Cut", "Copy", "Paste", "Delete"] and "Delete selected measures" in offered and "Remove selected range" in offered, offered)
    check("and the Add menu's", all(label in offered for label in ["Notes", "Tuplets", "Measures", "Text", "Lines"]), offered)
    press(page, "Escape")
    check("Escape closes it", page.locator(".menu").count() == 0)
    right_click(page, *centre_of(page, "#pages g.note", 1))
    pick(page, "Delete")
    check("Delete from the menu turns the note into a rest", pitched(read_notes(base, score_id)) == [tune[0], *tune[2:]] and page.locator(".menu").count() == 0)
    press(page, "Control+z")
    check("which undo reverses", pitched(read_notes(base, score_id)) == tune)

    select_notes(page, 0, 1)
    right_click(page, *centre_of(page, "#pages g.note", 1))
    check("right-clicking inside a selected stretch keeps the stretch", page.evaluate("() => range?.ids.length") == 2)
    pick(page, "Copy")
    right_click(page, *centre_of(page, "#pages g.note", 6))
    check("right-clicking outside it selects the note clicked", page.evaluate("() => selected") == ids[6] and page.evaluate("() => range") is None)
    pick(page, "Paste")
    check("Copy and Paste from the menu work as the keys do", pitched(read_notes(base, score_id)) == [*tune[:6], tune[0], tune[1]], pitched(read_notes(base, score_id)))
    press(page, "Control+z")

    right_click(page, *centre_of(page, "#pages g.note", 2))
    page.locator(".menu").last.locator('button:has(span:text-is("Text"))').click()
    pick(page, "Staff text")
    check("a submenu's action runs from there too", page.is_visible("#editor"))
    page.fill("#chordInput", "dolce")
    press(page, "Enter")
    check("and the text is written", "dolce" in page.inner_text("#pages"))
    offered = right_click(page, *centre_of(page, "#pages g.dir"))
    check("right-clicking text selects it and offers to edit or delete it", offered == ["Edit text", "Delete"] and mark_chosen(page).startswith("Text: dolce"), offered)
    pick(page, "Edit text")
    check("Edit text opens it", page.is_visible("#editor") and page.input_value("#chordInput") == "dolce")
    press(page, "Escape")
    right_click(page, *centre_of(page, "#pages g.dir"))
    pick(page, "Delete")
    check("Delete removes it", "dolce" not in page.inner_text("#pages"))
    press(page, "Control+z")
    check("and undo brings it back", "dolce" in page.inner_text("#pages"))

    spot = empty_spot(page, 3)
    offered = right_click(page, spot["x"], spot["y"])
    check("right-clicking an empty part of a measure selects the measure", page.evaluate("() => range?.ids.length") == 1 and "Delete selected measures" in offered, offered)
    pick(page, "Delete selected measures")
    check("and its menu deletes it", measures() == 3)
    press(page, "Control+z")
    check("which undo reverses too", measures() == 4)

    paper = bare_paper(page)
    offered = right_click(page, paper["x"], paper["y"])
    check("right-clicking bare paper offers the score's own things", offered == ["Title and composer…", "Measures per line…", "Zoom in", "Zoom out"] and page.evaluate("() => selected") is None, offered)
    pick(page, "Title and composer…")
    check("such as its properties", page.is_visible("#projectDialog"))
    press(page, "Escape")

    press(page, "n")
    check("keys reach the score again once a dialog opened from a menu has closed", page.evaluate("() => editor.on"))
    offered = right_click(page, *centre_of(page, "#pages g.note", 3))
    check("while entering notes a right-click opens no menu and writes nothing", offered == [] and pitched(read_notes(base, score_id)) == tune, offered)
    press(page, "Escape")


def bare_paper(page) -> dict:
    """A place on the paper beside the music, in sight. Fitted to the width, a page's edges are off the desk."""
    return page.evaluate("""() => {
        const desk = $("desk").getBoundingClientRect(), page = document.querySelector("#pages .page").getBoundingClientRect();
        const staff = staffLines(document.querySelector("#pages g.staff"));
        return { x: Math.max(desk.left, page.left) + Math.min(10, (staff.left - Math.max(desk.left, page.left)) / 2), y: Math.min(desk.bottom, page.bottom) - 20 };
    }""")


def empty_spot(page, measure: int) -> dict:
    """Find a point on a measure's staff that's clear of its notes, with the staff's edges."""
    return page.evaluate("""index => {
        const staff = document.querySelectorAll("#pages g.measure")[index].querySelector("g.staff");
        const lines = staffLines(staff);
        const boxes = [...staff.querySelectorAll(EVENTS)].map(element => headBox(element));
        const clear = (x, y) => boxes.every(box => Math.hypot(Math.max(box.left - x, 0, x - box.right), Math.max(box.top - y, 0, y - box.bottom)) > 16)
            && !document.elementFromPoint(x, y)?.closest(EVENTS);
        for (const y of [lines.bottom, (lines.top + lines.bottom) / 2, lines.top]) {
            for (let x = lines.right - 3; x > lines.left; x -= 2) {
                if (clear(x, y)) return { x, y, left: lines.left, right: lines.right };
            }
        }
        return null;
    }""", measure)


def range_boxes(page) -> list[dict]:
    return page.evaluate("""() => [...document.querySelectorAll(".rangeBox")].map(box => {
        const drawn = box.getBoundingClientRect();
        return { left: drawn.left, right: drawn.right };
    })""")


def test_measure_selection(page, base: str, shots: Path | None, created: list[str]) -> None:
    score_id = written_melody(page, base, created)
    measures = lambda: saved_score(base, score_id).find("part").findall("measure")
    tune = pitched(read_notes(base, score_id))
    count = lambda: page.evaluate("() => range?.ids.length ?? 0")

    first = empty_spot(page, 0)
    page.mouse.click(first["x"], first["y"])
    settle(page)
    check("clicking an empty part of a measure selects all of it", count() == 4, count())
    boxes = range_boxes(page)
    check("a box is drawn round the whole measure", len(boxes) == 1 and abs(boxes[0]["left"] - first["left"]) < 2 and abs(boxes[0]["right"] - first["right"]) < 2, (boxes, first))
    second = empty_spot(page, 1)
    page.keyboard.down("Shift")
    page.mouse.click(second["x"], second["y"])
    page.keyboard.up("Shift")
    settle(page)
    boxes = range_boxes(page)
    check("shift-clicking another measure selects up to its end", count() == 8, count())
    check("and the box takes both in", len(boxes) == 1 and abs(boxes[0]["left"] - first["left"]) < 2 and abs(boxes[0]["right"] - second["right"]) < 2, boxes)
    if shots:
        page.screenshot(path=str(shots / "measures.png"), full_page=True)
    press(page, "Control+Delete")
    check("control and Delete take the selected measures out of the score", len(measures()) == 2 and not pitched(read_notes(base, score_id)), len(measures()))
    check("and leave nothing selected", count() == 0 and not range_boxes(page))
    press(page, "Control+z")
    check("one undo brings them all back", len(measures()) == 4 and pitched(read_notes(base, score_id)) == tune)
    press(page, "Control+y")
    check("and one redo removes them again", len(measures()) == 2)
    press(page, "Control+z")

    select_notes(page, 1, 2)
    boxes = range_boxes(page)
    edges = empty_spot(page, 0)
    check("part of a measure gets a box round just those notes", len(boxes) == 1 and boxes[0]["left"] > edges["left"] + 5 and boxes[0]["right"] < edges["right"] - 5, boxes)
    press(page, "Control+Delete")
    left = pitched(read_notes(base, score_id))
    check("control and Delete on part of a measure pull the later notes in", len(measures()) == 4 and left[:2] == ["C5", "F5"], left)
    press(page, "Control+z")
    check("which undoes in one step", pitched(read_notes(base, score_id)) == tune)

    spot = empty_spot(page, 0)
    page.mouse.click(spot["x"], spot["y"])
    settle(page)
    press(page, "Delete")
    notes = read_notes(base, score_id)
    check("plain Delete empties a selected measure and keeps it", len(measures()) == 4 and pitched(notes) == tune[4:], notes[:3])
    press(page, "Control+z")
    spot = empty_spot(page, 3)
    page.mouse.click(spot["x"], spot["y"])
    settle(page)
    inside = page.evaluate("() => document.querySelectorAll('#pages g.measure')[3].contains(document.getElementById(selected))")
    check("an empty measure is selected by its rest", inside and count() == 1, count())
    press(page, "Escape")
    check("Escape clears the selection and its box", count() == 0 and not range_boxes(page) and page.evaluate("() => selected") is None)
    click_on(page, page.locator("#pages g.mRest").last)
    settle(page)
    press(page, "Control+Delete")
    check("control and Delete on a whole-measure rest remove its measure", len(measures()) == 3 and pitched(read_notes(base, score_id)) == tune)
    press(page, "Control+z")
    check("and undo brings the measure back", len(measures()) == 4)
    select_notes(page, 2, 5)
    menu(page, "Edit", "Delete selected measures")
    settle(page)
    check("deleting measures takes every measure the selection touches", len(measures()) == 2 and not pitched(read_notes(base, score_id)))
    press(page, "Control+z")
    check("in one step that undo reverses", len(measures()) == 4 and pitched(read_notes(base, score_id)) == tune)
    # Somewhere that's no measure at all lets go of everything.
    select_notes(page, 0)
    paper = bare_paper(page)
    page.mouse.click(paper["x"], paper["y"])
    settle(page)
    check("a click on bare paper selects nothing", page.evaluate("() => selected") is None)


def test_desk(page, base: str, created: list[str]) -> None:
    """Zooming with the wheel and moving the pages by dragging, as on MuseScore's canvas."""
    written_melody(page, base, created)
    factor = lambda: float(page.evaluate("() => getComputedStyle(document.documentElement).getPropertyValue('--zoom')"))
    page.evaluate("() => setZoom(100)")
    desk = page.locator("#desk").bounding_box()
    page.mouse.move(desk["x"] + desk["width"] / 2, desk["y"] + desk["height"] / 2)
    page.mouse.wheel(0, 200)
    check("the wheel alone doesn't zoom", factor() == 1.0, factor())
    page.keyboard.down("Control")
    page.mouse.wheel(0, -120)
    page.wait_for_function("() => getComputedStyle(document.documentElement).getPropertyValue('--zoom') > 1")
    check("control and the wheel zoom in", factor() > 1.0 and page.input_value("#zoomChoice") == str(round(factor() * 100)), (factor(), page.input_value("#zoomChoice")))
    page.mouse.wheel(0, 120)
    page.wait_for_function("() => Number(getComputedStyle(document.documentElement).getPropertyValue('--zoom')) === 1")
    page.keyboard.up("Control")
    check("and out again", factor() == 1.0, factor())

    page.evaluate("() => setZoom(200)")
    select_notes(page, 0)
    chosen = page.evaluate("() => selected")
    page.evaluate("() => { $('desk').scrollTop = 1000; $('desk').scrollLeft = 300; }")
    place = lambda: page.evaluate("() => [$('desk').scrollLeft, $('desk').scrollTop]")
    before = place()
    x, y = desk["x"] + desk["width"] / 2, desk["y"] + desk["height"] / 2
    page.mouse.move(x, y)
    page.mouse.down()
    page.mouse.move(x - 120, y - 80, steps=6)
    page.mouse.up()
    settle(page)
    after = place()
    check("dragging the paper moves the pages with the pointer", after == [before[0] + 120, before[1] + 80], (before, after))
    check("and doesn't change what's selected", page.evaluate("() => selected") == chosen)
    page.mouse.click(x, y)
    settle(page)
    check("a click that doesn't move still selects nothing", page.evaluate("() => selected") is None and place() == after)
    page.evaluate("() => setZoom(100)")


def click_mark(page, selector: str, twice: bool = False) -> None:
    """Click a mark where a mouse would, in the middle of what's drawn. Once selects it, twice opens it."""
    box = page.evaluate("""selector => {
        const element = document.querySelector(selector);
        element.scrollIntoView({ block: "center" });
        const box = element.getBoundingClientRect();
        return { x: box.left + box.width / 2, y: box.top + box.height / 2 };
    }""", selector)
    if twice:
        page.mouse.dblclick(box["x"], box["y"])
    else:
        page.mouse.click(box["x"], box["y"])
    settle(page)


def mark_chosen(page) -> str:
    """Say what the status bar calls the selected mark, or nothing if none is selected."""
    return page.inner_text("#toolLabel") if page.evaluate("() => selectedMark !== null") else ""


def slur_spot(page, piece: int = 0) -> dict:
    """Find a point on a drawn slur, a quarter of the way along it, in page coordinates."""
    return page.evaluate("""piece => {
        const path = document.querySelectorAll("#pages g.slur")[piece].querySelector("path");
        path.scrollIntoView({ block: "center" });
        const { x, y } = path.getPointAtLength(path.getTotalLength() / 4);
        const spot = new DOMPoint(x, y).matrixTransform(path.getScreenCTM());
        return { x: spot.x, y: spot.y };
    }""", piece)


def test_marks_over_a_line_break(page, base: str, created: list[str]) -> None:
    score_id = written_melody(page, base, created, tune="cdefgabcdefgabcd", bars=8)
    system_breaks(page, 2)
    settle(page)
    select_notes(page, 5, 10)
    page.keyboard.press("s")
    settle(page)
    page.keyboard.press("Escape")
    settle(page)
    check("a slur over a line break is drawn in two pieces", page.locator("#pages g.slur").count() == 2)
    spot = slur_spot(page, 1)
    page.mouse.click(spot["x"], spot["y"])
    settle(page)
    check("its second piece can be clicked too", mark_chosen(page).startswith("Slur"), page.inner_text("#toolLabel"))
    check("and both pieces show as selected", page.locator("#pages g.slur.selected").count() == 2)
    page.keyboard.press("Delete")
    settle(page)
    check("and Delete removes the whole slur", not notes_with(saved_score(base, score_id), "notations/slur"))
    page.keyboard.press("Control+z")
    settle(page)
    check("undo brings the slur back", len(notes_with(saved_score(base, score_id), "notations/slur")) == 2)
    page.keyboard.press("Control+y")
    settle(page)
    check("redo removes it again", not notes_with(saved_score(base, score_id), "notations/slur"))


def test_octave_and_pedal_lines(page, base: str, shots: Path | None, created: list[str]) -> None:
    score_id = written_melody(page, base, created, tune="cdefgabcdefgabcd", bars=8)
    plain = head_heights(page)
    step = page.evaluate("() => staffLines(document.querySelector('#pages g.staff')).step")
    select_notes(page, 0, 2)
    choose(page, "line:8va")
    settle(page)
    check("an 8va line is drawn", page.locator("#pages g.octave").count() == 1)
    lowered = head_heights(page)
    check("the notes under it are drawn an octave lower", all(abs(low - high - 7 * step) < 1.5 for high, low in zip(plain[:3], lowered[:3])) and abs(lowered[3] - plain[3]) < 1, (plain[:4], lowered[:4]))
    octaves = [note.findtext("pitch/octave") for note in saved_score(base, score_id).iter("note") if note.find("pitch") is not None][:3]
    check("and keep the pitch they sound at", octaves == ["5", "5", "5"], octaves)
    sounding = page.evaluate("async () => (await (await fetch(`/api/scores/${scoreId}/playback`)).json()).notes.slice(0, 3).map(note => note.midi)")
    check("so they play as written", sounding == [72, 74, 76], sounding)
    page.keyboard.press("n")
    settle(page)
    click_staff(page, page.evaluate("() => document.querySelectorAll('#pages g.note')[1].id"), 0)
    entered = [(note.findtext("pitch/step"), note.findtext("pitch/octave")) for note in saved_score(base, score_id).iter("note") if note.find("pitch") is not None][1]
    check("a note clicked onto the top line under the 8va is the F an octave up", entered == ("F", "6"), entered)
    page.keyboard.press("Escape")
    settle(page)
    click_mark(page, "#pages g.octave")
    check("the line can be selected", mark_chosen(page).startswith("Ottava"), page.inner_text("#toolLabel"))
    if shots:
        page.screenshot(path=str(shots / "lines.png"))
    page.keyboard.press("Delete")
    settle(page)
    check("Delete removes the whole line", page.locator("#pages g.octave").count() == 0 and not list(saved_score(base, score_id).iter("octave-shift")))
    select_notes(page, 4, 6)
    menu(page, "Add", "Lines", "Ottava 8va bassa")
    settle(page)
    check("Add ▸ Lines puts an 8va bassa below", [shift.get("type") for shift in saved_score(base, score_id).iter("octave-shift")] == ["up", "stop"])
    select_notes(page, 8, 10)
    choose(page, "line:pedal-pedstar")
    settle(page)
    check("a pedal is drawn as Ped. and a star", page.locator("#pages g.pedal").count() == 2)
    held = page.evaluate("async () => (await (await fetch(`/api/scores/${scoreId}/playback`)).json()).notes.slice(8, 11).map(note => note.start + note.length)")
    check("and holds its notes until it comes up", held == [11, 11, 11], held)
    select_notes(page, 12, 14)
    choose(page, "line:pedal-line")
    settle(page)
    click_mark(page, "#pages g.pedal:has(rect)")
    check("a pedal line can be selected", mark_chosen(page).startswith("Pedal"), page.inner_text("#toolLabel"))
    if shots:
        page.screenshot(path=str(shots / "pedals.png"))
    page.keyboard.press("Escape")
    settle(page)


def test_note_marks(page, base: str, shots: Path | None, created: list[str]) -> None:
    score_id = written_melody(page, base, created)
    select_notes(page, 0)
    page.keyboard.press("Shift+S")
    settle(page)
    check("shift-S puts a staccato on the note", len(notes_with(saved_score(base, score_id), "notations/articulations/staccato")) == 1)
    check("the staccato is drawn", page.locator("#pages g.artic").count() >= 1)
    page.keyboard.press("Shift+S")
    settle(page)
    check("again takes it off", not notes_with(saved_score(base, score_id), "notations/articulations/staccato"))
    page.keyboard.press("Control+z")
    settle(page)
    check("undo brings a mark back", len(notes_with(saved_score(base, score_id), "notations/articulations/staccato")) == 1)

    select_notes(page, 1, 3)
    choose(page, "mark:accent")
    settle(page)
    check("a mark goes on a whole selection", len(notes_with(saved_score(base, score_id), "notations/articulations/accent")) == 3)
    select_notes(page, 4)
    choose(page, "mark:fermata")
    settle(page)
    check("a fermata is drawn", page.locator("#pages g.fermata").count() == 1)
    select_notes(page, 5)
    choose(page, "mark:trill")
    settle(page)
    check("a trill is drawn", page.locator("#pages g.trill").count() == 1)

    select_notes(page, 1, 3)
    page.keyboard.press("s")
    settle(page)
    root = saved_score(base, score_id)
    check("S slurs a stretch", len(notes_with(root, "notations/slur")) == 2)
    check("the slur is drawn", page.locator("#pages g.slur").count() == 1)
    page.keyboard.press("Escape")
    settle(page)
    spot = slur_spot(page)
    page.mouse.click(spot["x"], spot["y"] - 4)
    settle(page)
    check("a click just off a slur still finds it", mark_chosen(page).startswith("Slur") and page.is_hidden("#editor"), page.inner_text("#toolLabel"))
    page.keyboard.press("Escape")
    settle(page)
    check("Escape lets go of it", mark_chosen(page) == "" and page.locator("#pages g.slur.selected").count() == 0)
    # At its ends a slur touches the note, which is where a click could go to the wrong one.
    click_on(page, page.locator("#pages g.note").nth(1))
    settle(page)
    check("a note under the end of a slur can still be selected", page.is_hidden("#editor") and page.evaluate("() => selected") is not None)
    # Where a stem really touches the curve, a click lands on both, and the note has to win.
    check("a click on a note beats a slur right beside it", page.evaluate("""() => {
        const path = document.querySelector("#pages g.slur path");
        const { x, y } = path.getPointAtLength(0);
        const spot = new DOMPoint(x, y).matrixTransform(path.getScreenCTM());
        return markAt({ target: document.querySelector("#pages g.note"), clientX: spot.x, clientY: spot.y }) === null;
    }"""))
    page.keyboard.press("Escape")
    settle(page)
    spot = slur_spot(page)
    page.mouse.click(spot["x"], spot["y"])
    settle(page)
    check("clicking a slur selects it", mark_chosen(page).startswith("Slur"), page.inner_text("#toolLabel"))
    check("the inspector names it and offers to delete it", page.inner_text("#propMarkKind") == "Slur" and page.is_visible("#markDelete") and page.is_hidden("#markEdit"))
    page.click("#markDelete")
    settle(page)
    check("the slur can be removed from there", not notes_with(saved_score(base, score_id), "notations/slur"))
    check("and the inspector goes back to the score", page.is_hidden("#propMark") and page.is_visible("#propScore"))

    select_notes(page, 2, 5)
    page.keyboard.press("<")
    settle(page)
    check("< draws a crescendo", page.locator("#pages g.hairpin").count() == 1)
    select_notes(page, 2, 5)
    page.keyboard.press("<")
    settle(page)
    check("the same again takes it away", page.locator("#pages g.hairpin").count() == 0)
    select_notes(page, 2, 5)
    choose(page, "hairpin:diminuendo")
    settle(page)
    root = saved_score(base, score_id)
    check("the button draws a diminuendo", [wedge.get("type") for wedge in root.iter("wedge")] == ["diminuendo", "stop"])
    click_mark(page, "#pages g.hairpin")
    check("clicking a hairpin selects it", mark_chosen(page).startswith("Hairpin"), page.inner_text("#toolLabel"))
    page.keyboard.press("Delete")
    settle(page)
    check("a selected hairpin is removed with Delete", not list(saved_score(base, score_id).iter("wedge")))

    select_notes(page, 2)
    page.keyboard.press("/")
    settle(page)
    root = saved_score(base, score_id)
    grace = notes_with(root, "grace")
    check("/ adds a grace note", len(grace) == 1)
    check("the grace note is selected, ready to move", page.evaluate("() => selected") == grace[0].get("id"))
    page.keyboard.press("ArrowUp")
    settle(page)
    moved = notes_with(saved_score(base, score_id), "grace")[0]
    check("the grace note moves with the arrows", moved.findtext("pitch/step") == "F", moved.findtext("pitch/step"))
    page.keyboard.press("Delete")
    settle(page)
    check("the grace note can be deleted", not notes_with(saved_score(base, score_id), "grace"))
    if shots:
        page.screenshot(path=str(shots / "marks_notes.png"))


def test_placed_marks(page, base: str, shots: Path | None, created: list[str]) -> None:
    score_id = written_melody(page, base, created)
    select_notes(page, 0)
    choose(page, "dynamic:p")
    settle(page)
    check("a dynamic is drawn", page.locator("#pages g.dynam").count() == 1)
    check("a drawn dynamic knows what it is", page.get_attribute("#pages g.dynam", "data-mark") is not None)
    click_mark(page, "#pages g.dynam")
    check("clicking a dynamic selects it and says what it is", mark_chosen(page).startswith("Dynamic: p") and page.is_hidden("#editor"), page.inner_text("#toolLabel"))
    check("the selected dynamic is drawn in the selection colour", page.locator("#pages g.dynam.selected").count() == 1)
    click_mark(page, "#pages g.dynam", twice=True)
    check("double-clicking a dynamic opens its name", page.is_visible("#editor") and page.input_value("#chordInput") == "p", page.input_value("#chordInput"))
    page.fill("#chordInput", "ff")
    page.keyboard.press("Enter")
    settle(page)
    root = saved_score(base, score_id)
    check("a dynamic can be changed where it's drawn", root.find(".//dynamics/ff") is not None)
    click_mark(page, "#pages g.dynam")
    page.keyboard.press("F2")
    check("F2 opens a selected dynamic too", page.is_visible("#editor") and page.input_value("#chordInput") == "ff")
    page.fill("#chordInput", "loud")
    page.keyboard.press("Enter")
    settle(page)
    check("a nonsense dynamic is refused, and says why", page.is_visible("#editorError") and "dynamic" in page.inner_text("#editorError"))
    page.keyboard.press("Escape")
    click_mark(page, "#pages g.dynam", twice=True)
    page.click("#chordDelete")
    settle(page)
    check("an open dynamic can be removed", saved_score(base, score_id).find(".//dynamics") is None)
    page.keyboard.press("Control+z")
    settle(page)
    click_mark(page, "#pages g.dynam")
    page.keyboard.press("Delete")
    settle(page)
    check("a selected dynamic is removed with Delete", saved_score(base, score_id).find(".//dynamics") is None)
    page.keyboard.press("Control+z")
    settle(page)
    check("undo brings the dynamic back", saved_score(base, score_id).find(".//dynamics/ff") is not None)
    page.keyboard.press("Control+y")
    settle(page)
    check("redo removes it again", saved_score(base, score_id).find(".//dynamics") is None)

    select_notes(page, 0)
    choose(page, "tempo:Allegro 144")
    settle(page)
    root = saved_score(base, score_id)
    check("a tempo from the palette is saved", root.find(".//metronome/per-minute").text == "144")
    check("the tempo is drawn", page.locator("#pages g.tempo").count() == 1)
    select_notes(page, 4)
    menu(page, "Add", "Text", "Tempo marking")
    page.fill("#chordInput", "Adagio 66")
    page.keyboard.press("Enter")
    settle(page)
    check("a typed tempo is saved", [found.text for found in saved_score(base, score_id).iter("per-minute")] == ["144", "66"])

    select_notes(page, 1)
    choose(page, "text:staff")
    page.fill("#chordInput", "solo")
    page.keyboard.press("Enter")
    settle(page)
    check("staff text is drawn", "solo" in page.inner_text("#pages"))
    click_mark(page, "#pages g.dir", twice=True)
    check("double-clicking text opens it", page.input_value("#chordInput") == "solo")
    page.fill("#chordInput", "tutti")
    page.keyboard.press("Enter")
    settle(page)
    check("text can be changed where it's drawn", "tutti" in page.inner_text("#pages") and "solo" not in page.inner_text("#pages"))
    click_mark(page, "#pages g.dir")
    check("clicking text selects it and says what it says", mark_chosen(page).startswith("Text: tutti") and page.is_hidden("#editor"), page.inner_text("#toolLabel"))
    check("the inspector offers to edit or delete it", page.inner_text("#propMarkKind") == "Text" and page.is_visible("#markEdit") and page.is_visible("#markDelete"))
    page.click("#markEdit")
    check("Edit text opens it", page.is_visible("#editor") and page.input_value("#chordInput") == "tutti")
    page.keyboard.press("Escape")
    click_mark(page, "#pages g.dir")
    page.keyboard.press("Delete")
    settle(page)
    check("Delete removes selected text", "tutti" not in page.inner_text("#pages"))
    check("and nothing is left selected", mark_chosen(page) == "" and page.is_hidden("#propMark"))
    page.keyboard.press("Control+z")
    settle(page)
    check("undo brings the text back", "tutti" in page.inner_text("#pages"))
    page.keyboard.press("Control+y")
    settle(page)
    check("redo removes it again", "tutti" not in page.inner_text("#pages"))
    page.keyboard.press("Control+z")
    settle(page)
    select_notes(page, 2)
    choose(page, "text:rehearsal")
    settle(page)
    check("a rehearsal letter is drawn", page.locator("#pages g.reh").count() == 1)

    select_notes(page, 0)
    choose(page, "jump:segno")
    settle(page)
    check("a segno is drawn", page.locator("#pages g.repeatMark").count() == 1)
    click_mark(page, "#pages g.repeatMark")
    check("clicking a sign selects it", mark_chosen(page).startswith("Sign"), page.inner_text("#toolLabel"))
    page.keyboard.press("Backspace")
    settle(page)
    check("a selected sign is removed with Backspace", page.locator("#pages g.repeatMark").count() == 0)
    select_notes(page, 7)
    choose(page, "jump:dc")
    settle(page)
    check("a jump is drawn", "D.C." in page.inner_text("#pages"))

    select_notes(page, 3)
    choose(page, "clef:bass")
    settle(page)
    root = saved_score(base, score_id)
    check("a clef change is saved in that bar", root.find("part").findall("measure")[0].find("attributes/clef/sign").text == "F")
    if shots:
        page.screenshot(path=str(shots / "marks_placed.png"))


def test_voice_key_waits_its_turn(page, base: str, created: list[str]) -> None:
    score_id = open_blank(page, base, created, bars=2)
    page.keyboard.press("5")
    with_slow_server(page, True)
    page.keyboard.type("cd", delay=0)
    page.keyboard.press("Control+Alt+2")
    page.keyboard.type("a", delay=0)
    settle(page)
    with_slow_server(page, False)
    notes = saved_score(base, score_id).find("part").find("measure").findall("note")
    sounding = [(note.findtext("voice"), note.findtext("pitch/step")) for note in notes if note.find("pitch") is not None]
    check("notes still waiting keep the voice they were typed in", sounding == [("1", "C"), ("1", "D"), ("2", "A")], sounding)
    page.keyboard.press("Escape")
    settle(page)


def test_voices(page, base: str, shots: Path | None, created: list[str]) -> None:
    score_id = written_melody(page, base, created, tune="cdef")
    select_notes(page, 0)
    page.keyboard.press("n")
    settle(page)
    with_slow_server(page, True)
    page.keyboard.press("Control+Alt+2")
    page.keyboard.press("6")
    page.keyboard.type("ab", delay=0)
    settle(page)
    with_slow_server(page, False)
    root = saved_score(base, score_id)
    upper = [note for note in root.find("part").findall("measure")[0].findall("note") if note.findtext("voice") == "2"]
    check("a voice chosen by key is used at once", [note.findtext("pitch/step") for note in upper] == ["A", "B"], [note.findtext("pitch/step", "rest") for note in upper])
    check("the first voice is left alone", [note.findtext("pitch/step") for note in root.find("part").findall("measure")[0].findall("note") if note.findtext("voice") == "1"] == list("CDEF"))
    check("the voice button shows it", page.get_attribute("#voices button[data-voice='2']", "aria-pressed") == "true")
    check("two voices are drawn", page.locator("#pages g.measure").first.locator("g.layer").count() == 2)
    check("nothing is wrong with the bar", page.is_hidden("#barChecks"))
    page.keyboard.press("6")
    page.keyboard.type("c", delay=0)
    settle(page)
    bars = saved_score(base, score_id).find("part").findall("measure")
    check("a voice carries on over the barline", [note.findtext("pitch/step", "rest") for note in bars[1].findall("note") if note.findtext("voice") == "2"][0] == "C")
    page.keyboard.press("Control+Alt+1")
    page.keyboard.press("Escape")
    settle(page)
    click_on(page, page.locator("#pages g.measure").first.locator("g.layer").nth(1).locator("g.note").first)
    settle(page)
    start = page.evaluate("() => selected")
    page.keyboard.press("ArrowRight")
    settle(page)
    check("the arrows stay in a voice", page.evaluate("() => selected") != start and page.evaluate("() => layerNumber(document.getElementById(selected))") == 1)
    last = page.evaluate("""() => [...document.querySelector("#pages g.measure g.layer").querySelectorAll("g.note")].pop().id""")
    click_on(page, page.locator(f"[id='{last}']"))
    settle(page)
    page.keyboard.press("ArrowRight")
    settle(page)
    check("the arrow leaves the end of a voice for the next bar, not back to the bar's start", page.evaluate("() => document.getElementById(selected).closest('g.measure') !== document.querySelector('#pages g.measure')"))
    select_notes(page, 1)
    page.keyboard.press("Control+Alt+3")
    settle(page)
    voices = {note.findtext("voice") for note in saved_score(base, score_id).find("part").findall("measure")[0].findall("note")}
    check("a selection moves to another voice", "3" in voices, voices)
    if shots:
        page.screenshot(path=str(shots / "marks_voices.png"))


def test_transposing(page, base: str, created: list[str]) -> None:
    score_id = written_melody(page, base, created, tune="cdef")
    select_notes(page, 0)
    menu(page, "Add", "Text", "Chord symbol")
    page.fill("#chordInput", "Cmaj7")
    page.keyboard.press("Enter")
    settle(page)
    page.keyboard.press("Escape")
    settle(page)
    said = transpose(page, key=2)
    settle(page)
    root = saved_score(base, score_id)
    check("the Transpose dialog says what it moves in a short label", said == "Whole score", said)
    check("the whole score moves to D", root.find(".//fifths").text == "2")
    check("its notes move with it", [note.findtext("pitch/step") for note in root.iter("note") if note.find("pitch") is not None][:4] == list("DEFG"))
    check("its chords move with it", page.evaluate("() => score.chords[0].text") == "Dmaj7", page.evaluate("() => score.chords[0].text"))
    page.keyboard.press("Control+z")
    settle(page)
    check("one undo takes it all back", saved_score(base, score_id).find(".//fifths").text == "0")
    select_notes(page, 1, 2)
    said = transpose(page, interval="M2", direction="up")
    settle(page)
    root = saved_score(base, score_id)
    check("and for a selection", said == "Selected notes", said)
    check("a selection moves alone", [note.findtext("pitch/step") for note in root.iter("note") if note.find("pitch") is not None][:4] == list("CEFF"))
    check("the key stays", root.find(".//fifths").text == "0")


def test_instruments_and_layout(page, base: str, shots: Path | None, created: list[str]) -> None:
    score_id = written_melody(page, base, created, bars=12, tune="cdef")
    score_pane(page)
    page.click("#partAdd")
    page.click('#partChooser li:text-is("Brass")')
    page.dblclick('#partChooser [data-instrument="trumpet"]')
    page.click("#partOk")
    settle(page)
    check("the inspector lists both instruments", page.locator("#partList li").all_inner_texts() == ["Music", "Trumpet in B♭"], page.locator("#partList li").all_inner_texts())
    root = saved_score(base, score_id)
    check("an instrument adds a part", len(root.findall("part")) == 2)
    check("its bars match", len(root.findall("part")[1].findall("measure")) == 12)
    check("a B flat trumpet reads two sharps more", root.findall("part")[1].find(".//fifths").text == "2")
    check("both staves are drawn", page.locator("#pages g.measure").first.locator("g.staff").count() == 2)
    page.click("#partsButton")
    check("each part is offered for printing", page.locator("#partsList li").count() == 2)
    page.evaluate("() => { window.asked = []; window.open = address => { window.asked.push(address); }; }")
    page.dblclick("#partsList li >> nth=1")
    asked = page.evaluate("() => window.asked")
    check("a part opens as its own PDF", len(asked) == 1 and asked[0].endswith("score.pdf?part=1"), asked)
    check("and the list of parts closes", page.is_hidden("#partsDialog"))
    lower = page.evaluate("""() => document.querySelector("#pages g.measure").querySelectorAll("g.staff")[1].querySelector("g.mRest, g.rest").id""")
    click_on(page, page.locator(f"[id='{lower}']"))
    settle(page)
    page.keyboard.press("n")
    settle(page)
    page.keyboard.press("5")
    page.keyboard.type("gg", delay=0)
    settle(page)
    page.keyboard.press("Escape")
    settle(page)
    root = saved_score(base, score_id)
    check("notes can be written in the new part", len([note for note in root.findall("part")[1].iter("note") if note.find("pitch") is not None]) == 2)
    with urllib.request.urlopen(f"{base}/api/scores/{score_id}/score.pdf?part=1") as response:
        check("one part prints as a PDF", response.read(5) == b"%PDF-")
    with urllib.request.urlopen(f"{base}/api/scores/{score_id}/score.mid") as response:
        check("a MIDI file downloads", response.read(4) == b"MThd")
    click_on(page, page.locator("#pages g.measure").first.locator("g.staff").nth(1).locator("g.note").first)
    settle(page)
    check("selecting a note selects its instrument in the inspector", page.get_attribute("#partList li >> nth=1", "aria-selected") == "true")
    check("and in the instrument switcher", page.inner_text("#partName") == "Trumpet in B♭", page.inner_text("#partName"))
    score_pane(page)
    page.click("#partRemove")
    settle(page)
    check("an instrument can be removed", len(saved_score(base, score_id).findall("part")) == 1)

    bars_in_lines = """() => [...document.querySelectorAll("#pages g.system")].map(system => system.querySelectorAll("g.measure").length)"""
    system_breaks(page, 4)
    settle(page)
    check("bars can be set to 4 a line", page.evaluate(bars_in_lines) == [4, 4, 4], page.evaluate(bars_in_lines))
    system_breaks(page, 0)
    settle(page)
    check("and given back to the page", page.evaluate(bars_in_lines) != [4, 4, 4], page.evaluate(bars_in_lines))
    click_on(page, page.locator("#pages g.measure").nth(1).locator("g.rest, g.mRest").first)
    settle(page)
    page.keyboard.press("Enter")
    settle(page)
    check("Enter starts a new line at a bar", page.evaluate(bars_in_lines)[0] == 1, page.evaluate(bars_in_lines))
    page.keyboard.press("Enter")
    settle(page)
    check("again takes the break away", page.evaluate(bars_in_lines)[0] > 1, page.evaluate(bars_in_lines))


def open_again(page, score_id: str) -> None:
    """Open a score from the library as a click on its tile does, and wait for it to be drawn."""
    page.evaluate("id => openScore(id)", score_id)
    page.wait_for_selector("#pages g.note")
    settle(page)


def test_boxes_go_with_their_score(page, base: str, created: list[str]) -> None:
    """A lyric or text box left open while another score was opened stayed over the new score, and
    Enter wrote what it held into that score, on its note of the same id."""
    first = written_melody(page, base, created, tune="cdef")
    second = written_melody(page, base, created, tune="gabc")
    open_again(page, first)
    select_notes(page, 0)
    page.keyboard.press("Control+l")
    page.keyboard.type("la")
    open_again(page, second)
    check("a lyric box left open goes with the score it was opened in", page.is_hidden("#lyricInput"))
    select_notes(page, 1)
    page.keyboard.press("Control+t")
    page.wait_for_selector("#editor:not([hidden])")
    page.keyboard.type("dolce")
    open_again(page, first)
    check("and so does a text box", page.is_hidden("#editor"))
    for box in ("#chordInput", "#lyricInput"):  # Whatever box is still open, finished as a person would.
        if page.is_visible(box):
            page.click(box)
            page.keyboard.press("Enter")
    settle(page)
    check("neither wrote into the score opened after it", all(not any(saved_score(base, score_id).iter("lyric")) and not any(saved_score(base, score_id).iter("words")) for score_id in (first, second)))


def test_a_play_pressed_as_the_score_closes(page, base: str, created: list[str]) -> None:
    """Play waits for the score's playback and its recordings, a second or so the first time. A score
    closed or another opened meanwhile was played anyway once they came, from the library, where
    nothing could stop it."""
    written_melody(page, base, created, tune="cdef")
    page.evaluate("() => { window.realFetch ??= window.fetch; window.fetch = async (...asked) => { await new Promise(done => setTimeout(done, 400)); return window.realFetch(...asked); }; }")
    page.click("#play")
    page.click("#brand")  # The logo, which closes the score and goes to the library.
    page.evaluate("() => { window.fetch = window.realFetch; }")
    page.wait_for_timeout(1500)
    check("a Play pressed just before the score is closed doesn't start once it's gone", page.evaluate("() => player === null && playState.starting === null && playState.data === null"))


def test_escape_puts_back_what_was_typed(page, base: str, created: list[str]) -> None:
    """Escape left the title and the position counters by blurring them, which kept what was typed:
    the title was saved with it, and playback moved to the place typed."""
    score_id = written_melody(page, base, created, tune="cdef")
    score_pane(page)
    before = page.input_value("#scoreTitle")
    page.click("#scoreTitle")
    page.keyboard.type("Oops")
    page.keyboard.press("Escape")
    settle(page)
    check("Escape in the title puts back what it said, and saves nothing", page.input_value("#scoreTitle") == before and score_data(base, score_id)["title"] == before, (before, page.input_value("#scoreTitle")))
    page.wait_for_function("() => playState.data")
    shown, place = page.input_value("#beatCounter"), page.evaluate("() => [playState.place, playState.chosen]")
    page.click("#beatCounter")
    page.keyboard.press("Control+a")
    page.keyboard.type("3.2")
    page.keyboard.press("Escape")
    page.wait_for_timeout(100)
    check("Escape in the position counter goes nowhere", page.input_value("#beatCounter") == shown and page.evaluate("() => [playState.place, playState.chosen]") == place, (shown, page.input_value("#beatCounter")))


def head_heights(page) -> list[float]:
    """The height of each notehead on the page, top to bottom being smaller to larger."""
    return page.evaluate("""() => [...document.querySelectorAll("#pages g.note")].map(note => note.querySelector(".notehead").getBoundingClientRect().top)""")


def test_concert_pitch(page, base: str, shots: Path | None, created: list[str]) -> None:
    score_id = written_melody(page, base, created, staff="trumpet", tune="cdef")
    check("concert pitch starts off", page.get_attribute("#concertPitch", "aria-pressed") == "false")
    score_pane(page)
    # It was offered on every score, where View ▸ Original sheet is only offered on one read from a sheet.
    check("a score written here has no original sheet to show", page.is_disabled("#originalShow") and page.get_attribute("#originalShow", "aria-pressed") == "false")
    check("a trumpet in concert C reads D major", page.locator("#pages g.keySig g.keyAccid").count() == 2, page.locator("#pages g.keySig g.keyAccid").count())
    written = head_heights(page)
    step = page.evaluate("() => staffLines(document.querySelector('#pages g.staff')).step")
    score_pane(page)
    page.click("#concertPitch")
    settle(page)
    check("the inspector's button turns concert pitch on", page.get_attribute("#concertPitch", "aria-pressed") == "true")
    ticked = menu_ticked(page, "View", "Concert pitch")
    check("and View ▸ Concert pitch is ticked", ticked == "true", ticked)
    sounding = head_heights(page)
    check("every note is drawn a step lower", all(abs(low - high - step) < 1 for high, low in zip(written, sounding)), (written, sounding, step))
    check("the key is drawn as concert C", page.locator("#pages g.keySig g.keyAccid").count() == 0)
    if shots:
        page.screenshot(path=str(shots / "concert.png"))
    select_notes(page, 0)
    press(page, "g")
    steps = [note.findtext("pitch/step") for note in saved_score(base, score_id).iter("note") if note.find("pitch") is not None]
    check("a letter at concert pitch renames to the note that sounds", steps[:4] == list("ADEF"), steps)
    root = saved_score(base, score_id)
    check("the file keeps the trumpet's written notes and key", root.find(".//fifths").text == "2" and root.find(".//transpose") is not None)
    menu(page, "View", "Concert pitch")
    settle(page)
    check("View ▸ Concert pitch turns it off again", page.get_attribute("#concertPitch", "aria-pressed") == "false")
    press(page, "Control+z")
    check("turning it off is undone like an edit", page.get_attribute("#concertPitch", "aria-pressed") == "true")
    press(page, "Escape")


def test_more_clefs_and_instruments(page, base: str, shots: Path | None, created: list[str]) -> None:
    page.goto(base)
    page.click("#blankOpen")
    more_instruments(page)
    families = page.locator('#newChooser [data-list="families"] li').all_inner_texts()
    check("the families are MuseScore's, in its order", families == ["Woodwinds", "Free Reed", "Brass", "Percussion - Pitched", "Vocals", "Keyboards", "Strings - Plucked", "Strings - Bowed", "Plain staves"], families)
    page.click('#newChooser li:text-is("Percussion - Pitched")')
    offered = page.locator('#newChooser [data-list="instruments"] li').all_inner_texts()
    check("pitched percussion has its instruments", offered == ["Timpani", "Glockenspiel", "Xylophone", "Vibraphone", "Marimba"], offered)
    page.fill("#newChooser input", "clarinet")
    offered = page.locator('#newChooser [data-list="instruments"] li').all_inner_texts()
    check("the clarinets can be searched for", offered == ["Clarinet in E♭", "Clarinet in B♭", "Clarinet in A", "Bass Clarinet"], offered)
    if shots:
        page.screenshot(path=str(shots / "instruments.png"))
    page.click("#blankCancel")
    score_id = written_melody(page, base, created, staff="bass-clarinet", tune="cdefgabcdefg")
    root = saved_score(base, score_id)
    check("a bass clarinet sounds a ninth below how it's written", (root.findtext(".//transpose/diatonic"), root.findtext(".//transpose/chromatic"), root.findtext(".//transpose/octave-change")) == ("-1", "-2", "-1"))
    check("and says what it is for other programs", root.findtext(".//score-instrument/instrument-sound") == "wind.reed.clarinet.bass")
    select_notes(page, 4)
    choose(page, "clef:bass8vb")
    settle(page)
    clefs = page.evaluate("() => [...document.querySelectorAll('#pages g.clef use')].map(use => (use.getAttribute('xlink:href') ?? use.getAttribute('href')).slice(1, 5))")
    check("a bass clef 8va bassa can be chosen", "E064" in clefs, clefs)
    select_notes(page, 8)
    choose(page, "clef:baritoneC")
    settle(page)
    shapes = [(clef.findtext("sign"), clef.findtext("line"), clef.findtext("clef-octave-change")) for clef in saved_score(base, score_id).iter("clef")]
    check("so can a baritone C clef", shapes == [("G", "2", None), ("F", "4", "-1"), ("C", "5", None)], shapes)
    select_notes(page, 8)
    choose(page, "clef:percussion")
    settle(page)
    shapes = [(clef.findtext("sign"), clef.findtext("line")) for clef in saved_score(base, score_id).iter("clef")]
    check("and a percussion clef in its place", shapes[2] == ("percussion", None), shapes)
    clefs = page.evaluate("() => [...document.querySelectorAll('#pages g.clef use')].map(use => (use.getAttribute('xlink:href') ?? use.getAttribute('href')).slice(1, 5))")
    check("each clef is drawn", "E064" in clefs and "E069" in clefs, clefs)
    if shots:
        page.screenshot(path=str(shots / "clefs.png"))


def test_continuous_view(page, base: str, shots: Path | None, created: list[str]) -> None:
    score_id = written_melody(page, base, created, bars=16, tune="cdefgabcdefgabcdefgabc")
    menu(page, "File", "Title and composer…")
    page.fill("#titleInput", "Long Tune")
    page.click("#projectDialog button[type=submit]")
    settle(page)
    systems = lambda: page.locator("#pages g.system").count()
    check("page view lays the music out in systems", systems() > 1, systems())
    page.select_option("#viewMode", "horizontal")
    settle(page)
    check("the horizontal continuous view is one long system", systems() == 1 and page.locator("#pages .page").count() == 1)
    check("without the title frame, as in MuseScore", page.locator("#pages g.pgHead").count() == 0)
    width = page.evaluate("() => score.pageSizes[0][0]")
    check("and as wide as its music", width > 1.5 * 210, width)
    ticked = menu_ticked(page, "View", "One line")
    check("View shows which view it is", ticked == "true", ticked)
    click_on(page, page.locator("#pages g.note").nth(12))
    settle(page)
    check("a note far along can be clicked", page.evaluate("() => selected") == page.locator("#pages g.note").nth(12).get_attribute("id"))
    page.keyboard.press("ArrowRight")
    settle(page)
    check("and the arrows go on from it", page.evaluate("() => selected") == page.locator("#pages g.note").nth(13).get_attribute("id"))
    page.keyboard.press("n")
    settle(page)
    rest = page.evaluate("() => document.querySelectorAll('#pages g.measure')[10].querySelector('g.rest, g.mRest').id")
    click_staff(page, rest, 0)
    written = [note for note in saved_score(base, score_id).findall("part/measure")[10].iter("note") if note.find("pitch") is not None]
    check("a click on the staff writes a note there", [(note.findtext("pitch/step"), note.findtext("pitch/octave")) for note in written] == [("F", "5")])
    page.keyboard.press("Escape")
    settle(page)
    if shots:
        page.screenshot(path=str(shots / "continuous.png"))
    menu(page, "View", "One long page")
    settle(page)
    check("the vertical continuous view is one long page", page.locator("#pages .page").count() == 1 and systems() > 1)
    check("which keeps its title", page.locator("#pages g.pgHead").count() == 1)
    page.reload()
    page.wait_for_selector("#pages svg")
    check("the score keeps its view", page.input_value("#viewMode") == "vertical")
    check("which is no edit to undo", page.evaluate("() => score.canUndo") is True and json.loads(fetch_text(base, f"/api/scores/{score_id}"))["view"] == "vertical")
    check("it still prints", urllib.request.urlopen(f"{base}/api/scores/{score_id}/score.pdf").read(5) == b"%PDF-")
    page.select_option("#viewMode", "page")
    settle(page)
    check("and goes back to page view", systems() > 1 and page.locator("#pages g.pgHead").count() == 1)


def post_json(base: str, path: str, body: dict) -> dict:
    request = urllib.request.Request(f"{base}{path}", data=json.dumps(body).encode(), headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(request) as response:
        return json.loads(response.read())


def test_one_line_keeps_its_start_in_sight(page, base: str, shots: Path | None, created: list[str]) -> None:
    """The one-line view keeps the names, braces, clefs and keys at the left as it scrolls, as they are there."""
    score_id = open_blank(page, base, created, bars=40, staff="piano")
    page.keyboard.press("Escape")
    settle(page)
    post_json(base, f"/api/scores/{score_id}/parts", {"action": "add", "names": ["violin"]})
    measures = saved_score(base, score_id).find("part").findall("measure")
    bass_rest = next(note.get("id") for note in measures[2].iter("note") if note.findtext("staff") == "2")
    post_json(base, f"/api/scores/{score_id}/bars", {"action": "clef", "note": bass_rest, "clef": "treble"})
    post_json(base, f"/api/scores/{score_id}/bars", {"action": "key", "note": next(measures[3].iter("note")).get("id"), "fifths": -1})
    page.reload()
    page.wait_for_selector("#pages svg")
    page.click('#modeSwitch [data-mode="write"]')
    page.select_option("#viewMode", "horizontal")
    settle(page)
    page.evaluate("() => { $('desk').scrollLeft = 0; }")
    page.wait_for_timeout(100)
    check("at the start of the line its own names and clefs are there", page.evaluate("() => $('stickyStart').hidden"))
    page.evaluate("() => { $('desk').scrollLeft = $('desk').scrollWidth; }")
    page.wait_for_timeout(200)
    shown = page.evaluate("""() => {
        const host = $('stickyStart');
        const glyphs = selector => [...host.querySelectorAll(selector)].map(use => use.getAttribute('xlink:href').slice(1, 5));
        return { hidden: host.hidden, left: host.getBoundingClientRect().left - $('desk').getBoundingClientRect().left,
                 names: host.textContent.trim(), clefs: glyphs('g.clef use'), keys: glyphs('g.keySig use') };
    }""")
    check("scrolled along, the start of the line stays at the left", not shown["hidden"] and abs(shown["left"]) < 2 and "Violin" in shown["names"], shown)
    check("with the clefs in force there, the left hand's changed to treble", shown["clefs"] == ["E050", "E050", "E050"], shown["clefs"])
    check("and the key, one flat", shown["keys"].count("E260") == 3, shown["keys"])
    if shots:
        page.screenshot(path=str(shots / "one-line-start.png"))
    page.evaluate("() => { $('desk').scrollLeft = 0; }")
    page.select_option("#viewMode", "page")
    settle(page)
    check("and in pages it's not there", page.evaluate("() => $('stickyStart').hidden"))


def test_page_settings(page, base: str, shots: Path | None, created: list[str]) -> None:
    score_id = written_melody(page, base, created, bars=24, tune="cdefgabc")
    page.select_option("#zoomChoice", "100")  # At its printed size, a page's size on the screen is its size on paper.
    width = lambda: page.evaluate("() => document.querySelector('#pages .page').getBoundingClientRect().width")
    a4 = width()
    step = lambda: page.evaluate("() => staffLines(document.querySelector('#pages g.staff')).step")
    first_step = step()
    menu(page, "Format", "Page settings…")
    check("page settings start from A4, portrait", (page.input_value("#pageSize"), page.is_checked('input[name="orientation"][value="portrait"]'), page.input_value("#pageWidth")) == ("A4", True, "210"))
    page.select_option("#pageSize", "Letter")
    check("a page size fills in its width and height", (page.input_value("#pageWidth"), page.input_value("#pageHeight")) == ("215.9", "279.4"))
    page.check('input[name="orientation"][value="landscape"]')
    check("landscape turns the page", (page.input_value("#pageWidth"), page.input_value("#pageHeight")) == ("279.4", "215.9"))
    page.fill("#staffSpace", "2")
    page.fill("#marginTop", "25")
    page.click("#pageDialog button[type=submit]")
    settle(page)
    check("the page is drawn at its new size", abs(width() / a4 - 279.4 / 210) < 0.01, (a4, width()))
    check("and its staves with the new staff space", abs(step() / first_step - 2 / 1.75) < 0.02, (first_step, step()))
    root = saved_score(base, score_id)
    check("the score keeps it as MusicXML does", (root.findtext("defaults/scaling/millimeters"), root.findtext("defaults/page-layout/page-width")) == ("8", "1397"))
    if shots:
        page.screenshot(path=str(shots / "page_settings.png"))
    tops = "() => [...document.querySelectorAll('#pages g.system')].slice(0, 2).map(system => staffLines(system.querySelector('g.staff')).top)"
    before = page.evaluate(tops)
    menu(page, "Format", "Spacing…")
    check("Style starts from the usual spacing", (page.input_value("#staffDistance"), page.input_value("#systemDistance")) == ("6", "6"))
    page.fill("#systemDistance", "14")
    page.click("#styleDialog button[type=submit]")
    settle(page)
    after = page.evaluate(tops)
    check("more room between systems spreads them", after[1] - after[0] > before[1] - before[0], (before, after))
    page.keyboard.press("Control+z")
    page.keyboard.press("Control+z")
    settle(page)
    check("both can be undone", abs(width() - a4) < 1 and page.evaluate("() => score.layout.width") == 210, width())
    menu(page, "Format", "Page settings…")
    page.fill("#marginLeft", "50")
    page.fill("#marginRight", "50")
    page.fill("#pageWidth", "120")
    page.click("#pageDialog button[type=submit]")
    settle(page)
    check("a page with no room for music is refused", "no room" in page.inner_text("#message"), page.inner_text("#message"))


def test_quick_entry(page, base: str, created: list[str]) -> None:
    score_id = written_melody(page, base, created, tune="cd")
    select_notes(page, 0)
    box = page.evaluate("""() => {
        const note = document.getElementById(selected);
        const head = headBox(note);
        return { x: head.left + head.width / 2, y: head.top + head.height / 2, step: staffLines(note.closest("g.staff")).step };
    }""")
    page.mouse.move(box["x"], box["y"])
    page.mouse.down()
    page.mouse.move(box["x"], box["y"] - box["step"] * 2, steps=4)
    page.mouse.up()
    settle(page)
    first = [note for note in saved_score(base, score_id).iter("note") if note.find("pitch") is not None][0]
    check("dragging a note moves it", first.findtext("pitch/step") == "E", first.findtext("pitch/step"))
    dragged_note = page.evaluate("() => selected")
    box = page.evaluate("""() => {
        const note = document.getElementById(selected);
        const head = headBox(note);
        return { x: head.left + head.width / 2, y: head.top + head.height / 2, step: staffLines(note.closest("g.staff")).step };
    }""")
    page.mouse.move(box["x"], box["y"])
    page.mouse.down()
    page.mouse.move(box["x"], box["y"] - box["step"] * 8, steps=6)
    page.mouse.up()
    settle(page)
    check("a long drag doesn't also count as a click on empty paper", page.evaluate("() => selected") == dragged_note, page.evaluate("() => selected"))
    page.keyboard.press("Control+z")
    settle(page)

    select_notes(page, 1)
    page.keyboard.press("r")
    settle(page)
    steps = [note.findtext("pitch/step") for note in saved_score(base, score_id).iter("note") if note.find("pitch") is not None]
    check("R repeats a note", steps == ["E", "D", "D"], steps)
    select_notes(page, 0)
    page.keyboard.press("#")
    settle(page)
    page.keyboard.press("j")
    settle(page)
    first = [note for note in saved_score(base, score_id).iter("note") if note.find("pitch") is not None][0]
    check("J swaps a note for its other name", (first.findtext("pitch/step"), first.findtext("pitch/alter")) == ("F", None), (first.findtext("pitch/step"), first.findtext("pitch/alter")))
    page.keyboard.press("x")
    settle(page)
    check("X flips a stem", [note for note in saved_score(base, score_id).iter("note") if note.find("stem") is not None] != [])

    select_notes(page, 1)
    page.keyboard.press("Shift+V")
    settle(page)
    page.keyboard.press("Control+c")
    settle(page)
    select_notes(page, 2)
    page.keyboard.press("Control+v")
    settle(page)
    check("paste keeps articulations", len(notes_with(saved_score(base, score_id), "notations/articulations/accent")) == 2)


def test_tuplets_and_verses(page, base: str, shots: Path | None, created: list[str]) -> None:
    score_id = open_blank(page, base, created, bars=2)
    page.keyboard.press("5")
    page.keyboard.press("Control+5")
    settle(page)
    check("Ctrl+5 makes a quintuplet", page.locator("#pages g.tuplet").count() == 1)
    check("it asks for the length it uses", page.evaluate("() => editor.type") == "16th", page.evaluate("() => editor.type"))
    page.keyboard.type("cdefg", delay=0)
    settle(page)
    page.keyboard.press("Escape")
    settle(page)
    root = saved_score(base, score_id)
    in_tuplet = [note for note in root.iter("note") if note.find("time-modification") is not None and note.find("pitch") is not None]
    check("five notes fill the quintuplet", [note.findtext("pitch/step") for note in in_tuplet] == list("CDEFG"))
    check("each is one of five", {note.findtext("time-modification/actual-notes") for note in in_tuplet} == {"5"})
    check("the bar still adds up", page.is_hidden("#barChecks"))

    score_id = written_melody(page, base, created, tune="cd")
    select_notes(page, 0)
    page.keyboard.press("Control+l")
    settle(page)
    page.keyboard.type("one", delay=0)
    page.keyboard.press("ArrowDown")
    settle(page)
    page.keyboard.type("two", delay=0)
    page.keyboard.press("Enter")
    settle(page)
    first = next(note for note in saved_score(base, score_id).iter("note") if note.find("pitch") is not None)
    check("verses stack under one note", [(lyric.get("number"), lyric.findtext("text")) for lyric in first.findall("lyric")] == [("1", "one"), ("2", "two")], [lyric.findtext("text") for lyric in first.findall("lyric")])
    check("both verses are drawn", page.locator("#pages g.verse").count() == 2)
    page.keyboard.press("Escape")
    if shots:
        page.screenshot(path=str(shots / "tuplets_verses.png"))


HARMONICS = """async () => {
    const data = await (await fetch(`/api/scores/${scoreId}/playback`)).json();
    const rate = 44100;
    const audio = new OfflineAudioContext(1, rate, rate);
    schedule(audio, { ...data, notes: data.notes.slice(0, 1), chords: [] }, 0, 0);
    const samples = (await audio.startRendering()).getChannelData(0);
    const strength = frequency => {
        const step = 2 * Math.PI * frequency / rate;
        let real = 0, imaginary = 0;
        for (let index = 2000; index < 12000; index++) {
            real += samples[index] * Math.cos(index * step);
            imaginary += samples[index] * Math.sin(index * step);
        }
        return Math.hypot(real, imaginary);
    };
    const pitch = 440 * 2 ** ((data.notes[0].midi - 69) / 12);
    return strength(pitch * 2) / strength(pitch);
}"""


def test_instrument_sounds(page, base: str, created: list[str]) -> None:
    written_melody(page, base, created, staff="flute", tune="c")
    flute = page.evaluate(HARMONICS)
    written_melody(page, base, created, staff="trumpet", tune="c")
    trumpet = page.evaluate(HARMONICS)
    check("the blank form starts a score for an instrument", page.locator("#pages g.note").count() == 1)
    check("a flute sounds pure", flute < 0.02, flute)
    check("a trumpet sounds bright, so two parts can be told apart", trumpet > 0.3, trumpet)


def test_pickup(page, base: str, created: list[str]) -> None:
    score_id = open_blank(page, base, created, bars=2)
    page.select_option("#pickupChoice", "4")
    settle(page)
    check("the menu makes a pickup with nothing selected", saved_score(base, score_id).find("part").find("measure").get("implicit") == "yes")
    page.keyboard.press("5")
    page.keyboard.type("gcd", delay=0)
    settle(page)
    measures = saved_score(base, score_id).find("part").findall("measure")
    check("writing carries on from the pickup into bar one", [note.findtext("pitch/step") for measure in measures[:2] for note in measure.findall("note") if note.find("pitch") is not None] == list("GCD"))
    check("the first bar has only the pickup in it", len(measures[0].findall("note")) == 1, len(measures[0].findall("note")))
    check("the bar check accepts it", page.is_hidden("#barChecks"))
    page.keyboard.press("Escape")
    settle(page)


def test_measures_numbered_as_the_page_numbers_them(page, base: str, created: list[str]) -> None:
    """After a pickup, the counter, the timeline and the bar checks number the measures as the page does, from 0."""
    score_id = open_blank(page, base, created, bars=8)
    page.select_option("#pickupChoice", "4")
    settle(page)
    page.keyboard.press("5")
    page.keyboard.type("g" + "cdef" * 3, delay=0)
    settle(page)
    page.keyboard.press("Escape")
    settle(page)
    click_on(page, page.locator("#pages g.note").nth(9))
    settle(page)
    page.wait_for_function("() => playState.data?.events?.[plainId(selected)] && $('beatCounter').value !== '1.1'")
    check("a note in the measure the inspector calls 3 is in measure 3 by the counter too", (page.inner_text("#propMeasureName"), page.input_value("#beatCounter")) == ("Measure 3", "3.1"), (page.inner_text("#propMeasureName"), page.input_value("#beatCounter")))
    page.fill("#beatCounter", "2.1")
    page.keyboard.press("Enter")
    check("and measure 2 typed in goes to the measure numbered 2, a pickup and a bar in", page.input_value("#timeCounter") == "00:00:03.0", page.input_value("#timeCounter"))
    page.keyboard.press("F12")
    numbers = page.evaluate("() => [...document.querySelectorAll('#timelineGrid .row.numbers .cell')].map((cell, index) => [index, cell.textContent]).filter(([, text]) => text)")
    check("the timeline numbers its columns so too, the pickup 0", numbers == [[0, "0"], [5, "5"]], numbers)
    page.keyboard.press("F12")
    click_on(page, page.locator("#pages g.note").nth(5))
    settle(page)
    choose(page, "time:3/4")
    settle(page)
    page.click('#barChecks [data-step="here"]')  # From how many don't add up, to the first of them.
    settle(page)
    chip = page.inner_text('#barChecks [data-step="here"]')
    check("and a bar check names the measure the page numbers", chip.startswith("Bar 2:"), chip)
    page.keyboard.press("Control+z")
    settle(page)
    page.keyboard.press("Escape")


def test_files_saved_are_named_after_the_score(page, base: str, created: list[str]) -> None:
    """A file saved from a score is named after its title, so two scores' PDFs aren't score.pdf and score (1).pdf."""
    score_id = written_melody(page, base, created, bars=2, tune="cdef")
    menu(page, "File", "Title and composer…")
    page.fill("#titleInput", "Étude: Day/Night")
    page.click("#projectDialog button[type=submit]")
    settle(page)
    said = {}
    for kind in ("score.musicxml", "score.mid", "score.pdf", "score.pdf?part=0"):
        with urllib.request.urlopen(f"{base}/api/scores/{score_id}/{kind}") as response:
            said[kind] = response.headers.get("Content-Disposition", "")
    check("MusicXML and MIDI are saved under the title, without the characters a file name can't have", "filename*=UTF-8''%C3%89tude%20Day%20Night.musicxml" in said["score.musicxml"] and "Night.mid" in said["score.mid"], said)
    check("and so are the PDF and a part's, which names its instrument", "%C3%89tude%20Day%20Night.pdf" in said["score.pdf"] and "Night%20%28" in said["score.pdf?part=0"], said)
    check("Export PDF saves it under the title too", page.get_attribute("#pdfSave", "download") == "Étude Day Night.pdf", page.get_attribute("#pdfSave", "download"))
    with page.expect_download() as download:
        menu(page, "File", "Export", "Audio (WAV)")
    check("and the audio file", download.value.suggested_filename == "Étude Day Night.wav", download.value.suggested_filename)


def test_audio_file(page, base: str, created: list[str]) -> None:
    written_melody(page, base, created, bars=2, tune="cdef")
    with page.expect_download() as download:
        menu(page, "File", "Export", "Audio (WAV)")
    check("the audio file has a sensible name", download.value.suggested_filename == "score.wav")
    with wave.open(str(download.value.path())) as sound:
        rate, channels, width, length = sound.getframerate(), sound.getnchannels(), sound.getsampwidth(), sound.getnframes()
        frames = sound.readframes(length)
    samples = array.array("h", frames)
    left, right = samples[0::2], samples[1::2]
    tempo = page.evaluate("async () => (await (await fetch(`/api/scores/${scoreId}/playback`)).json()).tempo")
    beat = 60 / tempo
    check("it's a plain stereo WAV another program can read", (rate, channels, width) == (44100, 2, 2), (rate, channels, width))
    check("it lasts as long as the score", abs(length / rate - (8 * beat + 0.5)) < 0.01, length / rate)
    check("the notes can be heard", max(abs(sample) for sample in left[: int(rate * beat * 3)]) > 3000)
    check("in the middle, as nothing is panned", left[: int(rate * beat * 3)] == right[: int(rate * beat * 3)])
    check("the empty bar is silent", max(abs(sample) for sample in samples[int(rate * beat * 4.5) * 2 :]) == 0)
    turned_down = page.evaluate("""async () => {
        const file = new DataView(await wavFile(Float32Array.of(0.5, 2, -1), 44100).arrayBuffer());
        return [file.getInt16(44, true), file.getInt16(46, true), file.getInt16(48, true)];
    }""")
    check("a sound too loud for the file is turned down, not wrapped round", turned_down == [8191, 32767, -16383], turned_down)
    paired = page.evaluate("""async () => {
        const file = new DataView(await wavFile([Float32Array.of(1, 0), Float32Array.of(0, -1)], 44100).arrayBuffer());
        return [file.getUint16(22, true), file.getUint32(28, true), file.getUint16(32, true), file.getInt16(44, true), file.getInt16(46, true), file.getInt16(48, true), file.getInt16(50, true)];
    }""")
    check("a stereo file keeps left and right side by side", paired == [2, 44100 * 4, 4, 32767, 0, 0, -32767], paired)


# Count what the speakers' playback makes its sounds with from here on: an oscillator for each
# stand-in wave, a buffer source for each recording. Exported audio's offline context isn't counted.
COUNT_SOUNDS = """() => {
    window.made = { oscillators: 0, recordings: 0 };
    if (window.countingSounds) return;
    window.countingSounds = true;
    const live = AudioContext.prototype, oscillator = live.createOscillator, source = live.createBufferSource;
    live.createOscillator = function () { made.oscillators += 1; return oscillator.call(this); };
    live.createBufferSource = function () { made.recordings += 1; return source.call(this); };
}"""


def loudness(samples: array.array, rate: int, start: float, end: float) -> float:
    """The RMS of a stereo WAV's samples between two times, in seconds."""
    window = samples[int(start * rate) * 2 : int(end * rate) * 2]
    return math.sqrt(sum(sample * sample for sample in window) / max(1, len(window)))


def held_piano_note(page, base: str, created: list[str]) -> str:
    """A piano score of one bar: middle C as a whole note at 40 a minute, six seconds long."""
    score_id = open_blank(page, base, created, bars=1, staff="piano")
    page.keyboard.press("Escape")
    show_instrument(page)
    page.keyboard.press("n")
    page.keyboard.press("7")
    page.locator('#pianoKeys [data-midi="60"]').click()
    settle(page)
    page.keyboard.press("Escape")
    settle(page)
    select_notes(page, 0)
    menu(page, "Add", "Text", "Tempo marking")
    page.fill("#chordInput", "40")
    page.keyboard.press("Enter")
    settle(page)
    page.keyboard.press("Escape")
    if page.evaluate("() => playState.metronome"):
        page.click("#metronome")
    return score_id


# Each sound started from a recording or a wave, and how far ahead of the moment it was asked for
# each one's stop was set, in seconds: a held key's is set only when it's let go.
TRACK_HOLDS = """() => {
    window.holds = { started: 0, stops: [], levels: [] };
    if (window.trackingHolds) return;
    window.trackingHolds = true;
    for (const kind of [AudioBufferSourceNode, OscillatorNode]) {
        const start = kind.prototype.start, stop = kind.prototype.stop;
        kind.prototype.start = function (...args) { holds.started += 1; return start.apply(this, args); };
        kind.prototype.stop = function (when = 0, ...rest) { holds.stops.push(when - this.context.currentTime); return stop.call(this, when, ...rest); };
    }
    const set = AudioParam.prototype.setValueAtTime;
    AudioParam.prototype.setValueAtTime = function (value, when) { holds.levels.push(value); return set.call(this, value, when); };
}"""


def test_held_keys(context, base: str, created: list[str]) -> None:
    page = context.new_page()
    held_piano_note(page, base, created)
    page.evaluate(TRACK_HOLDS)
    box = page.locator('#pianoKeys [data-midi="67"]').bounding_box()
    page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] * 0.85)
    page.mouse.down()
    page.wait_for_function("() => holds.started > 0")
    page.wait_for_timeout(900)
    holds = page.evaluate("() => holds")
    check("a key held down below sounds on: 0.9 s later nothing has stopped it", holds["started"] == 1 and holds["stops"] == [], holds)
    page.mouse.up()
    page.wait_for_function("() => holds.stops.length > 0")
    holds = page.evaluate("() => holds")
    check("let go, the damper quiets it then, rather than cutting it off", 0.15 < holds["stops"][0] < 0.6, holds)

    # A MIDI keyboard, played while nothing is being written: heard all the same, for as long as held.
    page.evaluate(TRACK_HOLDS)
    page.evaluate("() => midiMessage([0x90, 62, 100])")
    page.wait_for_function("() => holds.started > 0", timeout=5000)
    page.wait_for_timeout(600)
    check("a MIDI key held sounds on, though nothing is being written", page.evaluate("() => holds.stops.length") == 0, page.evaluate("() => holds"))
    page.evaluate("() => midiMessage([0x80, 62, 0])")
    page.wait_for_function("() => holds.stops.length > 0")
    check("and its note-off lets it go", page.evaluate("() => holds.stops.length") == 1)

    page.evaluate(TRACK_HOLDS)
    page.evaluate("() => { midiMessage([0xb0, 64, 127]); midiMessage([0x90, 64, 90]); }")
    page.wait_for_function("() => holds.started > 0")
    page.evaluate("() => midiMessage([0x80, 64, 0])")
    page.wait_for_timeout(500)
    check("with the sustain pedal down, a key let go keeps sounding", page.evaluate("() => holds.stops.length") == 0, page.evaluate("() => holds"))
    page.evaluate("() => midiMessage([0xb0, 64, 0])")
    page.wait_for_function("() => holds.stops.length > 0")
    check("and the pedal let up damps it", page.evaluate("() => holds.stops.length") == 1)

    levels = []
    for velocity in (30, 120):
        page.evaluate(TRACK_HOLDS)
        page.evaluate(f"() => midiMessage([0x90, 60, {velocity}])")
        page.wait_for_function("() => holds.started > 0 && holds.levels.length > 0")
        levels.append(max(page.evaluate("() => holds.levels")))
        page.evaluate("() => midiMessage([0x80, 60, 0])")
    check("a key struck hard sounds louder than one played softly", levels[1] > 2 * levels[0], levels)
    page.close()


def test_piano_sound(context, base: str, created: list[str]) -> None:
    page = context.new_page()
    score_id = held_piano_note(page, base, created)
    data = json.loads(fetch_text(base, f"/api/scores/{score_id}/playback"))
    check("a piano score of one held middle C, played slowly", [(note["midi"], note["length"]) for note in data["notes"]] == [(60, 4.0)] and data["tempo"] == 40, (data["notes"], data["tempo"]))
    with page.expect_download() as download:
        menu(page, "File", "Export", "Audio (WAV)")
    with wave.open(str(download.value.path())) as sound:
        rate = sound.getframerate()
        samples = array.array("h", sound.readframes(sound.getnframes()))
    struck, later = loudness(samples, rate, 0, 0.2), loudness(samples, rate, 2, 2.5)
    check("exported, the piano can be heard", max(abs(sample) for sample in samples[: int(rate * 0.2) * 2]) > 3000)
    # A triangle wave held for six seconds is still nine tenths as loud two seconds in.
    check("and its held note dies away, as a struck string does, where a synthesizer's would hold", struck > 4 * later, (round(struck), round(later)))
    check("let go, the damper quiets it rather than leaving it ringing", max(abs(sample) for sample in samples[int(rate * 6.35) * 2 :]) == 0)
    page.evaluate(COUNT_SOUNDS)
    page.click("#play")
    wait_playing(page, True)
    made = page.evaluate("() => made")
    page.click("#play")
    wait_playing(page, False)
    check("Play sounds a piano's notes from its recordings, with no oscillator", made["recordings"] >= 1 and made["oscillators"] == 0, made)
    page.evaluate(COUNT_SOUNDS)
    page.locator('#pianoKeys [data-midi="64"]').click()
    page.wait_for_function("() => made.recordings + made.oscillators > 0")
    made = page.evaluate("() => made")
    check("a key of the keyboard below sounds the piano, a recording it hadn't needed yet", made == {"oscillators": 0, "recordings": 1}, made)
    page.evaluate(COUNT_SOUNDS)
    select_notes(page, 0)
    page.wait_for_function("() => made.recordings + made.oscillators > 0")
    made = page.evaluate("() => made")
    check("and so does a note selected", made == {"oscillators": 0, "recordings": 1}, made)
    menu(page, "Add", "Text", "Chord symbol")
    page.fill("#chordInput", "C")
    page.keyboard.press("Enter")
    settle(page)
    page.keyboard.press("Escape")
    settle(page)
    page.evaluate(COUNT_SOUNDS)
    page.click("#play")
    wait_playing(page, True)
    made = page.evaluate("() => made")
    page.click("#play")
    wait_playing(page, False)
    check("chord symbols are played softly on the piano too: the note and C E G", made == {"oscillators": 0, "recordings": 4}, made)

    fresh = context.new_page()
    fresh.goto(f"{base}/#{score_id}")
    fresh.wait_for_selector("#pages svg")
    fresh.evaluate(COUNT_SOUNDS)
    fresh.click("#play")
    wait_playing(fresh, True)
    made = fresh.evaluate("() => made")
    fresh.click("#play")
    check("the first Play waits for the recordings, so none of its notes is left to the old sound", made == {"oscillators": 0, "recordings": 4}, made)
    check("and says nothing about it, as they're here in a moment", fresh.is_hidden("#message"), fresh.inner_text("#message"))
    fresh.close()

    broken = context.new_page()
    warned: list[str] = []
    broken.on("console", lambda item: warned.append(item.text) if item.type == "warning" else None)
    broken.route("**/sounds/piano/*", lambda route: route.fulfill(status=404, body=""))
    broken.goto(f"{base}/#{score_id}")
    broken.wait_for_selector("#pages svg")
    broken.evaluate(COUNT_SOUNDS)
    broken.click("#play")
    wait_playing(broken, True)
    made = broken.evaluate("() => made")
    broken.click("#play")
    said = [text for text in warned if "couldn't be loaded" in text]
    check("without its recordings a piano still plays, on its old sound, and says why once", made["oscillators"] >= 1 and made["recordings"] == 0 and len(said) == 1, (made, said))
    broken.close()
    page.close()


def held_note(page, base: str, created: list[str], staff: str, letter: str = "c") -> str:
    """A score of one bar for an instrument: one whole note, typed, at 40 a minute, six seconds long."""
    score_id = open_blank(page, base, created, bars=1, staff=staff)
    page.keyboard.press("Escape")
    show_instrument(page)
    page.keyboard.press("n")
    page.keyboard.press("7")
    page.keyboard.press(letter)
    settle(page)
    page.keyboard.press("Escape")
    settle(page)
    select_notes(page, 0)
    menu(page, "Add", "Text", "Tempo marking")
    page.fill("#chordInput", "40")
    page.keyboard.press("Enter")
    settle(page)
    page.keyboard.press("Escape")
    if page.evaluate("() => playState.metronome"):
        page.click("#metronome")
    return score_id


def exported(page) -> tuple[int, array.array]:
    """The score's audio as exported: its rate and its stereo samples, left and right in turn."""
    with page.expect_download() as download:
        menu(page, "File", "Export", "Audio (WAV)")
    with wave.open(str(download.value.path())) as sound:
        return sound.getframerate(), array.array("h", sound.readframes(sound.getnframes()))


def played(page) -> dict:
    """What Play makes its sounds with, from the start of the score."""
    page.evaluate(COUNT_SOUNDS)
    page.click("#rewind")
    page.click("#play")
    wait_playing(page, True)
    made = page.evaluate("() => made")
    page.click("#play")
    wait_playing(page, False)
    return made


def pressed(page, spot: str) -> dict:
    """What a key, fret or place on a string below makes its sound with, pressed and let go."""
    page.evaluate(COUNT_SOUNDS)
    page.locator(spot).click()
    page.wait_for_function("() => made.recordings + made.oscillators > 0")
    return page.evaluate("() => made")


def test_guitar_sound(context, base: str, created: list[str]) -> None:
    page = context.new_page()
    for staff, name, spot, decays in [
        ("guitar", "guitar", '#fretboard .spot[data-string="1"][data-stop="5"]', 4),
        ("bass-guitar", "bass guitar", '#fretboard .spot[data-string="2"][data-stop="5"]', 2),
    ]:
        score_id = held_note(page, base, created, staff)
        data = json.loads(fetch_text(base, f"/api/scores/{score_id}/playback"))
        check(f"a {name} score of one held note, played slowly", [note["length"] for note in data["notes"]] == [4.0] and data["tempo"] == 40, (data["notes"], data["tempo"]))
        rate, samples = exported(page)
        struck, later = loudness(samples, rate, 0, 0.2), loudness(samples, rate, 2, 2.5)
        check(f"exported, the {name} can be heard", max(abs(sample) for sample in samples[: int(rate * 0.2) * 2]) > 3000)
        # The triangle it was given held on six seconds at nine tenths of its first loudness.
        check(f"and its held note dies away, as a plucked string does", struck > decays * later, (round(struck), round(later)))
        check("let go, it's damped rather than left ringing", max(abs(sample) for sample in samples[int(rate * 6.35) * 2 :]) == 0)
        made = played(page)
        check(f"Play sounds the {name}'s notes from its recordings, with no oscillator", made["recordings"] >= 1 and made["oscillators"] == 0, made)
        made = pressed(page, spot)
        check(f"and so does a fret of the fretboard below, from a recording it hadn't needed yet", made == {"oscillators": 0, "recordings": 1}, made)
    page.close()


# Recordings started from here on, and how many of them have come to their end, by themselves or stopped.
TRACK_ENDS = """() => {
    window.ends = { started: 0, ended: 0 };
    if (window.trackingEnds) return;
    window.trackingEnds = true;
    const start = AudioBufferSourceNode.prototype.start;
    AudioBufferSourceNode.prototype.start = function (...args) {
        ends.started += 1;
        this.addEventListener("ended", () => { ends.ended += 1; });
        return start.apply(this, args);
    };
}"""


def test_bowed_sound(context, base: str, created: list[str]) -> None:
    page = context.new_page()
    for staff, name, letter, spot in [
        ("violin", "violin", "a", '#fingerboard .spot[data-string="2"][data-stop="3"]'),
        ("cello", "cello", "c", '#fingerboard .spot[data-string="3"][data-stop="2"]'),
    ]:
        score_id = held_note(page, base, created, staff, letter)
        data = json.loads(fetch_text(base, f"/api/scores/{score_id}/playback"))
        check(f"a {name} score of one held note, played slowly", [note["length"] for note in data["notes"]] == [4.0] and data["tempo"] == 40, (data["notes"], data["tempo"]))
        rate, samples = exported(page)
        bowing, later, last = loudness(samples, rate, 0.5, 1.5), loudness(samples, rate, 4.5, 5.5), loudness(samples, rate, 5.7, 5.95)
        check(f"exported, the {name} can be heard", max(abs(sample) for sample in samples[: int(rate * 1.5) * 2]) > 3000)
        # Its recordings last a second and a half; a plucked or struck one would be dying away by now.
        check(f"and its held note keeps sounding for as long as it's bowed, past the end of its recording", later > 0.6 * bowing and last > 0.6 * bowing, (round(bowing), round(later), round(last)))
        check("then the bow leaves the string, quieting it rather than cutting it off", max(abs(sample) for sample in samples[int(rate * 6.35) * 2 :]) == 0 and loudness(samples, rate, 6.05, 6.15) > 0)
        made = played(page)
        check(f"Play sounds the {name}'s notes from its recordings, with no oscillator", made["recordings"] >= 1 and made["oscillators"] == 0, made)
        made = pressed(page, spot)
        check(f"and so does a place on the fingerboard below, from a recording it hadn't needed yet", made == {"oscillators": 0, "recordings": 1}, made)
        page.wait_for_timeout(500)
        page.evaluate(TRACK_ENDS)
        box = page.locator(spot).bounding_box()
        page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
        page.mouse.down()
        page.wait_for_timeout(2500)
        held = page.evaluate("() => ends")
        check(f"a place on the {name}'s fingerboard held down keeps sounding past its recording's end", held == {"started": 1, "ended": 0}, held)
        page.mouse.up()
        page.wait_for_timeout(500)
        check("and let go, it stops", page.evaluate("() => ends.ended") == held["started"], page.evaluate("() => ends"))
    page.close()

    broken = context.new_page()
    warned: list[str] = []
    broken.on("console", lambda item: warned.append(item.text) if item.type == "warning" else None)
    broken.route("**/sounds/cello/*", lambda route: route.fulfill(status=404, body=""))
    broken.goto(f"{base}/#{score_id}")
    broken.wait_for_selector("#pages svg")
    broken.evaluate("() => { const make = AudioContext.prototype.createOscillator; window.waves = []; AudioContext.prototype.createOscillator = function () { const made = make.call(this); queueMicrotask(() => waves.push(made.type)); return made; }; }")
    made = played(broken)
    said = [text for text in warned if "couldn't be loaded" in text]
    waves = broken.evaluate("() => waves")
    check("without its recordings a cello still plays, on the sawtooth it had, and says why once", made["oscillators"] >= 1 and made["recordings"] == 0 and set(waves) == {"sawtooth"} and len(said) == 1, (made, waves, said))
    broken.close()


def test_pizzicato_sound(context, base: str, created: list[str]) -> None:
    """A violin's half note plucked, pizz., then one bowed again, arco, at 40 a minute."""
    page = context.new_page()
    score_id = open_blank(page, base, created, bars=1, staff="violin")
    page.keyboard.press("6")
    page.keyboard.type("aa", delay=0)
    settle(page)
    page.keyboard.press("Escape")
    settle(page)
    select_notes(page, 0)
    menu(page, "Add", "Text", "Tempo marking")
    page.fill("#chordInput", "40")
    page.keyboard.press("Enter")
    settle(page)
    notes = [note.get("id") for note in own_notes(saved_score(base, score_id))]
    marks_api(base, score_id, {"action": "pizzicato", "notes": notes[:1], "on": True})
    marks_api(base, score_id, {"action": "pizzicato", "notes": notes[1:], "on": False})
    page.reload()
    page.wait_for_selector("#pages svg")
    if page.evaluate("() => playState.metronome"):
        page.click("#metronome")
    data = json.loads(fetch_text(base, f"/api/scores/{score_id}/playback"))
    check("the first note is plucked and the second bowed", [note.get("program") for note in data["notes"]] == [46, None], data["notes"])
    rate, samples = exported(page)
    plucked, after = loudness(samples, rate, 0, 0.2), loudness(samples, rate, 0.45, 0.7)
    # The sawtooth it had was still seven tenths as loud as it ended.
    check("exported, the pizz. note is plucked: it dies away at once", max(abs(sample) for sample in samples[: int(rate * 0.2) * 2]) > 3000 and plucked > 4 * after, (round(plucked), round(after)))
    bowing, held = loudness(samples, rate, 3.5, 4.0), loudness(samples, rate, 5.0, 5.9)
    check("and the arco note after it is bowed, held to its end", held > 0.6 * bowing, (round(bowing), round(held)))
    made = played(page)
    check("Play sounds both from recordings, with no oscillator", made["recordings"] >= 2 and made["oscillators"] == 0, made)
    heard = page.evaluate("() => [...recordings.buffers.keys()].filter(url => url.includes('violin')).map(url => url.includes('/pizzicato/') ? 'plucked' : 'bowed').sort()")
    check("the violin's plucked recordings for pizz. and its bowed ones for arco", heard == ["bowed", "plucked"], heard)
    page.close()


# A violin, a viola and a cello, named as a quartet's parts are, and a guitar and a bass guitar: each
# part's name, clef and the octave of the A it holds for a bar.
STRING_TRIO = [("Violin I", "G", 2, 4), ("Viola", "C", 3, 4), ("Violoncello", "F", 4, 3)]
GUITARS = [("Guitar", "G", 2, 4), ("Bass Guitar", "F", 4, 2)]


def named_parts(parts: list[tuple], program: int | None) -> bytes:
    """A MusicXML score of the parts, each an A held for a bar, all with one General MIDI sound or none."""
    sound = lambda number: f'<score-instrument id="P{number}-I1"><instrument-name>Strings</instrument-name></score-instrument><midi-instrument id="P{number}-I1"><midi-program>{program}</midi-program></midi-instrument>' if program else ""
    listed = "".join(f'<score-part id="P{number}"><part-name>{name}</part-name>{sound(number)}</score-part>' for number, (name, *_rest) in enumerate(parts, start=1))
    music = "".join(
        f'<part id="P{number}"><measure number="1"><attributes><divisions>1</divisions><key><fifths>0</fifths></key><time><beats>4</beats><beat-type>4</beat-type></time>'
        f"<clef><sign>{sign}</sign><line>{line}</line></clef></attributes><note><pitch><step>A</step><octave>{octave}</octave></pitch><duration>4</duration><type>whole</type></note></measure></part>"
        for number, (_name, sign, line, octave) in enumerate(parts, start=1)
    )
    return f'<?xml version="1.0" encoding="UTF-8"?><score-partwise version="4.0"><part-list>{listed}</part-list>{music}</score-partwise>'.encode()


def test_string_parts_by_their_names(page, base: str, created: list[str]) -> None:
    for parts, program, where in [(STRING_TRIO + GUITARS, None, "with no sound named, as many files' quartets are"), (STRING_TRIO, 49, "given a string section's sound, as Mozart's in music21's corpus are")]:
        page.goto(base)
        page.set_input_files("#file", files=[{"name": "parts.musicxml", "mimeType": "application/xml", "buffer": named_parts(parts, program)}])
        page.wait_for_selector("#pages svg")
        created.append(page.evaluate("() => scoreId"))
        page.wait_for_function("() => playState.data !== null")
        # Each part's A is above a violin's lowest note, so only its name says it isn't a violin.
        played_on = page.evaluate("() => playState.data.notes.map(note => [note.part, note.midi, soundOf(playState.data, note).samples?.name ?? null]).sort()")
        wanted = [[0, 69, "violin"], [1, 69, "viola"], [2, 57, "cello"], [3, 69, "guitar"], [4, 45, "bass guitar"]][: len(parts)]
        check(f"a violin, viola and cello{' and two guitars' if len(parts) > 3 else ''} {where} play their own recordings", played_on == wanted, played_on)
        made = played(page)
        check("so Play sounds no oscillator", made["recordings"] == len(parts) and made["oscillators"] == 0, made)


def mixer_strip(page, name: str):
    return page.locator(f'#mixerStrips .strip:has(.name:text-is("{name}"))')


def test_mixer(page, base: str, shots: Path | None, created: list[str]) -> None:
    score_id = written_melody(page, base, created, bars=2, tune="cdef")
    score_pane(page)
    page.click("#partAdd")
    page.click('#partChooser li:text-is("Woodwinds")')
    page.dblclick('#partChooser [data-instrument="flute"]')
    page.click("#partOk")
    settle(page)
    page.keyboard.press("F10")
    check("F10 shows the mixer below the score, in the instrument's place", page.is_visible("#mixerPanel") and page.inner_text('#dockTabs [aria-selected="true"]') == "Mixer" and page.is_hidden("#pianoPanel"))
    names = page.locator("#mixerStrips .strip .name").all_inner_texts()
    check("it has a strip for each instrument, the chord symbols, the metronome and the master", names == ["Music", "Flute", "Chord symbols", "Metronome", "Master"], names)
    mixer_strip(page, "Music").locator(".fader input").fill("-12")
    mixer_strip(page, "Music").locator(".pan input").fill("-100")
    mixer_strip(page, "Music").locator(".solo").click()
    check("a fader shows its level", mixer_strip(page, "Music").locator(".fader output").inner_text() == "-12.0 dB")
    check("and a pan its side", mixer_strip(page, "Music").locator(".pan output").inner_text() == "L 100")
    page.wait_for_timeout(600)
    saved = json.loads(fetch_text(base, f"/api/scores/{score_id}"))["mixer"]
    parts = list(saved["parts"].values())
    check("the score keeps the mixer", parts[0]["volume"] == -12 and parts[0]["pan"] == -100 and parts[0]["solo"], saved)
    check("which isn't an edit to undo", json.loads(fetch_text(base, f"/api/scores/{score_id}"))["canUndo"] is True and page.evaluate("() => score.canUndo"))
    heard = page.evaluate("""async () => {
        const data = await fetchPlayback();
        const rate = 44100, audio = new OfflineAudioContext(2, rate * 3, rate);
        schedule(audio, data, 0, 0, 1, Infinity, { mixer: mixerForPlayback() });
        const sound = await audio.startRendering();
        const top = samples => samples.reduce((most, sample) => Math.max(most, Math.abs(sample)), 0);
        return [top(sound.getChannelData(0)), top(sound.getChannelData(1))];
    }""")
    check("panned hard left, only the left speaker sounds", heard[0] > 0.01 and heard[1] < 1e-6, heard)
    mixer_strip(page, "Flute").locator(".mute").click()
    quiet = page.evaluate("""async () => {
        const data = await fetchPlayback();
        data.notes = data.notes.map(note => ({ ...note, part: 1 }));
        const audio = new OfflineAudioContext(2, 44100 * 3, 44100);
        schedule(audio, data, 0, 0, 1, Infinity, { mixer: mixerForPlayback() });
        return (await audio.startRendering()).getChannelData(0).reduce((most, sample) => Math.max(most, Math.abs(sample)), 0);
    }""")
    check("a muted instrument is silent", quiet == 0, quiet)
    mixer_strip(page, "Music").locator(".solo").click()
    mixer_strip(page, "Music").locator(".pan input").fill("0")
    mixer_strip(page, "Flute").locator(".mute").click()
    mixer_strip(page, "Flute").locator(".pan input").fill("-100")
    page.wait_for_timeout(600)
    with urllib.request.urlopen(f"{base}/api/scores/{score_id}/score.musicxml") as response:
        exported = ET.fromstring(response.read())
    levels = [(entry.findtext("midi-instrument/volume"), entry.findtext("midi-instrument/pan")) for entry in exported.findall("part-list/score-part")]
    check("MusicXML gets each instrument's volume and pan", levels == [("39.3701", "0"), ("78.7402", "-90")], levels)
    if shots:
        page.screenshot(path=str(shots / "mixer.png"))
    page.keyboard.press("F10")
    check("F10 puts it away again", page.is_hidden("#dock"))
    menu(page, "View", "Mixer")
    check("as View ▸ Mixer shows it", page.is_visible("#mixerPanel"))
    page.click("#dockClose")
    check("and its close button closes it", page.is_hidden("#dock"))


def lit_keys(page, kind: str) -> list[int]:
    return page.evaluate("kind => [...document.querySelectorAll(`#pianoKeys .key.${kind}`)].map(key => Number(key.dataset.midi))", kind)


def test_piano_keyboard(page, base: str, shots: Path | None, created: list[str]) -> None:
    score_id = written_melody(page, base, created, bars=2, tune="cdef")
    page.wait_for_function("() => playState.data !== null")
    page.keyboard.press("p")
    shown = page.is_visible("#pianoPanel")
    page.keyboard.press("p")
    check("P puts the piano keyboard below the score, or away", shown != page.is_visible("#pianoPanel"))
    show_instrument(page)
    check("a piano's part has the keyboard", page.is_visible("#pianoPanel") and page.inner_text('#dockTabs [aria-selected="true"]') == "Keyboard")
    check("with a piano's 88 keys", page.locator("#pianoKeys .key").count() == 88 and page.locator("#pianoKeys .white").count() == 52)
    select_notes(page, 0)
    check("the selected note's key is lit", lit_keys(page, "chosen") == [72], lit_keys(page, "chosen"))
    select_notes(page, 0, 2)
    check("and every key of a selected stretch", lit_keys(page, "chosen") == [72, 74, 76], lit_keys(page, "chosen"))
    page.keyboard.press("Escape")
    page.keyboard.press("n")
    settle(page)
    page.locator('#pianoKeys [data-midi="64"]').click()
    settle(page)
    page.keyboard.down("Shift")
    page.locator('#pianoKeys [data-midi="67"]').click()
    page.keyboard.up("Shift")
    settle(page)
    notes = [(note.findtext("pitch/step"), note.findtext("pitch/octave"), note.find("chord") is not None) for note in saved_score(base, score_id).iter("note") if note.find("pitch") is not None]
    check("in note input a key writes its note, and Shift adds it to the chord", notes[4:6] == [("E", "4", False), ("G", "4", True)], notes[:6])
    page.keyboard.press("Escape")
    settle(page)
    page.keyboard.press("Escape")
    page.click("#rewind")
    page.click("#play")
    page.wait_for_selector("#pianoKeys .key.sounding", timeout=4000)
    check("keys light up as their notes play", len(lit_keys(page, "sounding")) >= 1, lit_keys(page, "sounding"))
    if shots:
        page.screenshot(path=str(shots / "piano.png"))
    page.click("#play")
    check("and go out when playback stops", lit_keys(page, "sounding") == [])
    before = page.evaluate("() => document.querySelector('#pianoKeys .white').getBoundingClientRect().width")
    box = page.locator("#pianoPanel").bounding_box()
    page.mouse.move(box["x"] + 200, box["y"] + 40)
    page.keyboard.down("Control")
    page.mouse.wheel(0, -100)
    page.keyboard.up("Control")
    after = page.evaluate("() => document.querySelector('#pianoKeys .white').getBoundingClientRect().width")
    check("Ctrl and the wheel make the keys wider", after > before, (before, after))
    page.mouse.move(box["x"] + 200, box["y"] + 40)
    page.keyboard.down("Control")
    page.mouse.wheel(0, 100)
    page.keyboard.up("Control")

    written_melody(page, base, created, staff="trumpet", tune="c")
    page.wait_for_function("() => playState.data && Object.keys(playState.data.events).length > 0")
    show_instrument(page)
    select_notes(page, 0)
    check("a trumpet's note lights its written key", lit_keys(page, "chosen") == [73], lit_keys(page, "chosen"))
    check("an instrument that isn't a piano, guitar or violin has the keyboard too", page.is_visible("#pianoPanel"))
    score_pane(page)
    page.click("#concertPitch")
    settle(page)
    page.wait_for_function("() => document.querySelector('#pianoKeys .key.chosen')?.dataset.midi === '71'")
    check("and at concert pitch the key that sounds", lit_keys(page, "chosen") == [71], lit_keys(page, "chosen"))
    page.keyboard.press("p")
    check("P puts the keyboard away", page.is_hidden("#dock"))


def timeline_cell(page, row: str, measure: int):
    return page.locator(f'#timelineGrid .row:has(.label:text-is("{row}")) .cell[data-measure="{measure}"]')


def test_timeline(page, base: str, shots: Path | None, created: list[str]) -> None:
    score_id = written_melody(page, base, created, bars=8, tune="cdefgabcdefg")
    score_pane(page)
    page.click("#partAdd")
    page.click('#partChooser li:text-is("Woodwinds")')
    page.dblclick('#partChooser [data-instrument="flute"]')
    page.click("#partOk")
    settle(page)
    select_notes(page, 4)
    choose(page, "time:3/4")
    settle(page)
    select_notes(page, 0)
    page.keyboard.press("Control+m")
    settle(page)
    page.keyboard.press("F12")
    check("F12 opens the timeline below the score", page.is_visible("#timelinePanel"))
    labels = page.locator("#timelineGrid .label").all_inner_texts()
    check("it has MuseScore's rows, then one for each instrument", labels == ["", "Tempo", "Time signature", "Rehearsal mark", "Key signature", "Barlines", "Jumps and markers", "Music", "Flute"], labels)
    check("a column for each measure", page.locator('#timelineGrid .row:has(.label:text-is("Music")) .cell').count() == 8)
    check("the time signature row shows where it changes", (timeline_cell(page, "Time signature", 0).inner_text(), timeline_cell(page, "Time signature", 1).inner_text()) == ("4/4", "3/4"))
    check("and the rehearsal mark row its letter", timeline_cell(page, "Rehearsal mark", 0).inner_text() == "A")
    check("and the barlines row the end", timeline_cell(page, "Barlines", 7).inner_text() == "final")
    filled = page.evaluate("""() => [...document.querySelectorAll('#timelineGrid .row.part')].map(row => [...row.querySelectorAll('.cell')].map(cell => cell.classList.contains('filled')))""")
    check("an instrument's row shows the measures it plays in", filled[0] == [True] * 3 + [False] * 5 and not any(filled[1]), filled)
    timeline_cell(page, "Flute", 2).click()
    settle(page)
    chosen = page.evaluate("() => [...document.querySelectorAll('#timelineGrid .cell.chosen')].map(cell => [Number(cell.dataset.part), Number(cell.dataset.measure)])")
    check("a click selects that measure of that instrument", chosen == [[1, 2]], chosen)
    lower = page.evaluate("() => document.querySelectorAll('#pages g.measure')[2].querySelectorAll(':scope > g.staff')[1].querySelector('g.mRest, g.rest').id")
    check("on the page too", page.evaluate("() => range?.ids ?? [selected]") == [lower], page.evaluate("() => range?.ids ?? [selected]"))
    page.keyboard.down("Shift")
    timeline_cell(page, "Flute", 4).click()
    page.keyboard.up("Shift")
    settle(page)
    chosen = page.evaluate("() => [...document.querySelectorAll('#timelineGrid .cell.chosen')].map(cell => Number(cell.dataset.measure))")
    check("Shift+click stretches the selection to the measure", chosen == [2, 3, 4], chosen)
    if shots:
        page.screenshot(path=str(shots / "timeline.png"))
    page.keyboard.press("Escape")
    settle(page)
    menu(page, "View", "Timeline")
    check("View ▸ Timeline puts it away", page.is_hidden("#dock"))


def test_midi_keyboard(context, base: str, created: list[str]) -> None:
    page = context.new_page()
    page.add_init_script("""
        window.fakeMidi = { inputs: new Map([["key", { type: "input" }]]), onstatechange: null };
        window.midiAsked = 0;
        navigator.requestMIDIAccess = async () => { window.midiAsked++; return window.fakeMidi; };
        window.press = number => window.fakeMidi.inputs.get("key").onmidimessage({ data: [0x90, number, 90] });
    """)
    page.goto(base)
    check("just opening the app doesn't ask for a MIDI keyboard", page.evaluate("() => window.midiAsked") == 0)
    score_id = open_blank(page, base, created, bars=2)
    settle(page)
    page.keyboard.press("Escape")
    settle(page)
    page.keyboard.press("n")
    settle(page)
    check("writing asks once, however often it's started", page.evaluate("() => window.midiAsked") == 1, page.evaluate("() => window.midiAsked"))
    page.keyboard.press("5")
    page.evaluate("() => { press(61); }")
    settle(page)
    page.wait_for_timeout(120)
    page.evaluate("() => { press(67); }")
    settle(page)
    page.wait_for_timeout(120)
    # Each write takes longer than a chord's keys are apart, as it can on a busy laptop.
    with_slow_server(page, True)
    page.evaluate("() => { press(60); press(64); press(67); }")
    settle(page)
    page.evaluate("() => new Promise(done => { press(62); setTimeout(() => { press(65); done(); }, 80); })")
    settle(page)
    with_slow_server(page, False)
    notes = [note for note in saved_score(base, score_id).iter("note") if note.find("pitch") is not None]
    steps = [(note.findtext("pitch/step"), note.findtext("pitch/alter"), note.findtext("pitch/octave")) for note in notes]
    chords = [note.find("chord") is not None for note in notes]
    check("MIDI keys write exact notes", steps[:2] == [("C", "1", "4"), ("G", None, "4")], steps)
    check("keys pressed together make a chord, however long the server takes to write each", chords[:5] == [False, False, False, True, True], steps)
    check("and keys pressed one after the other, while a write is waiting, stay apart", len(notes) == 7 and chords[5:] == [False, False], steps)
    page.close()


def test_opening_a_file(page, base: str, shots: Path | None, created: list[str]) -> None:
    source = written_melody(page, base, created, tune="cdef")
    select_notes(page, 0)
    choose(page, "dynamic:mf")
    settle(page)
    text = fetch_text(base, f"/api/scores/{source}/score.musicxml")
    page.goto(base)
    page.set_input_files("#file", files=[{"name": "tune.musicxml", "mimeType": "application/xml", "buffer": text.encode()}])
    page.wait_for_selector("#pages svg")
    created.append(page.evaluate("() => scoreId"))
    check("a MusicXML file opens in the editor", page.locator("#pages g.note").count() == 4)
    check("it has no photo panel", page.is_hidden("#original"))
    check("its marks come with it", page.locator("#pages g.dynam").count() == 1)
    page.goto(base)
    page.set_input_files("#file", files=[{"name": "broken.musicxml", "mimeType": "application/xml", "buffer": b"<nonsense"}])
    page.wait_for_selector("#message:not([hidden])")
    check("a broken file says so", "MusicXML" in page.inner_text("#message"), page.inner_text("#message"))


def test_enter_and_space_press_a_focused_button(page, base: str, created: list[str]) -> None:
    """Enter on a button reached from the keyboard didn't press it: with a note selected, it put a line
    break in the score there instead, and in Read mode Enter and Space turned the page."""
    score_id = written_melody(page, base, created, bars=8, tune="cdefgabc" * 2)
    breaks = lambda: fetch_text(base, f"/api/scores/{score_id}/score.musicxml").count('new-system="yes"')
    zoomed = lambda: page.evaluate("() => zoom")
    click_on(page, page.locator("#pages g.note").nth(5))
    settle(page)
    before, at = breaks(), zoomed()
    page.focus("#zoomIn")
    page.keyboard.press("Enter")
    settle(page)
    check("Enter on a focused button presses it, and leaves the score alone", (zoomed() != at, breaks()) == (True, before), (at, zoomed(), before, breaks()))
    at = zoomed()
    page.focus("#zoomOut")
    page.keyboard.press(" ")
    settle(page)
    check("and so does Space, without playing", zoomed() != at and page.get_attribute("#play", "aria-label") == "Play", (at, zoomed()))
    page.click('#modeSwitch [data-mode="read"]')
    for key in ("Enter", " "):
        at = zoomed()
        page.focus("#zoomIn")
        page.keyboard.press(key)
        settle(page)
        check(f"in Read mode too, {key.strip() or 'Space'} presses it rather than turning the page", zoomed() != at, (at, zoomed()))
    page.click('#modeSwitch [data-mode="write"]')
    click_on(page, page.locator("#pages g.note").nth(5))
    settle(page)
    page.keyboard.press("Enter")
    settle(page)
    check("with the focus on the score, Enter still breaks the line at the selected note", breaks() == before + 1, (before, breaks()))
    page.keyboard.press("Control+z")
    settle(page)


def uneven_bars() -> bytes:
    """Eight bars of 4/4, of which the 2nd, 3rd, 5th and 7th have five beats and the 6th three, as a misread photo's do."""
    beats = [4, 5, 5, 4, 5, 3, 5, 4]
    quarter = "<note><pitch><step>C</step><octave>5</octave></pitch><duration>1</duration><type>quarter</type></note>"
    first = "<attributes><divisions>1</divisions><time><beats>4</beats><beat-type>4</beat-type></time><clef><sign>G</sign><line>2</line></clef></attributes>"
    bars = "".join(f'<measure number="{index + 1}">{first if index == 0 else ""}{quarter * count}</measure>' for index, count in enumerate(beats))
    return f'<score-partwise version="4.0"><part-list><score-part id="P1"><part-name/></score-part></part-list><part id="P1">{bars}</part></score-partwise>'.encode()


def test_bars_that_dont_add_up_are_stepped_through(page, base: str, shots: Path | None, created: list[str]) -> None:
    """A sheet read from a photo had a chip for every bar that didn't add up, twenty-one on a real page,
    four rows of them over the music."""
    page.goto(base)
    page.set_input_files("#file", files=[{"name": "uneven.musicxml", "mimeType": "application/xml", "buffer": uneven_bars()}])
    page.wait_for_selector("#pages svg")
    created.append(page.evaluate("() => scoreId"))
    page.click('#modeSwitch [data-mode="write"]')
    said = [text for text in page.locator("#barChecks .chip").all_inner_texts() if text not in ("‹", "›")]
    check("five bars that don't add up are one line saying so, not a chip each", said == ["5 bars don't add up"], said)
    lit = "() => [...document.querySelectorAll('#pages g.measure')].findIndex(measure => measure.classList.contains('barCheckHere'))"
    marked = "() => [...document.querySelectorAll('#pages g.measure')].flatMap((measure, index) => measure.classList.contains('barCheck') ? [index] : [])"
    check("each is marked in the score, and none lit before a step", (page.evaluate(marked), page.evaluate(lit)) == ([1, 2, 4, 5, 6], -1), (page.evaluate(marked), page.evaluate(lit)))
    step = lambda name: (page.click(f'#barChecks [data-step="{name}"]'), settle(page))
    here = lambda: page.inner_text('#barChecks [data-step="here"]')
    in_lit_bar = "() => document.querySelector('#pages g.measure.barCheckHere')?.contains(document.querySelector('#pages g.selected')) ?? false"
    step("on")
    check("› goes to the first, lighting it and selecting its first note", (page.evaluate(lit), here(), page.evaluate(in_lit_bar)) == (1, "Bar 2: too many beats · 1 of 5", True), (page.evaluate(lit), here()))
    step("on")
    check("and on to the next", (page.evaluate(lit), here()) == (2, "Bar 3: too many beats · 2 of 5"), (page.evaluate(lit), here()))
    step("back")
    step("back")
    check("‹ goes back, from the first round to the last", (page.evaluate(lit), here(), page.evaluate(in_lit_bar)) == (6, "Bar 7: too many beats · 5 of 5", True), (page.evaluate(lit), here()))
    if shots:
        page.screenshot(path=str(shots / "bar_steps.png"))
    page.focus('#barChecks [data-step="back"]')
    page.keyboard.press(" ")
    settle(page)
    page.keyboard.press(" ")
    settle(page)
    check("a step pressed from the keyboard keeps its focus, so Space steps again", (page.evaluate(lit), here()) == (4, "Bar 5: too many beats · 3 of 5"), (page.evaluate(lit), here()))
    page.click('#barChecks [data-step="on"]')
    settle(page)
    check("one clicked lets go of it, so the keys go to the score", page.evaluate("() => document.activeElement === document.body"), page.evaluate("() => document.activeElement.outerHTML.slice(0, 80)"))
    page.click('#modeSwitch [data-mode="read"]')
    tinted = "() => getComputedStyle(document.querySelector('#pages g.measure.barCheck > g.staff > path')).stroke !== getComputedStyle(document.querySelector('#pages g.measure:not(.barCheck) > g.staff > path')).stroke"
    check("Read mode shows the music without the marks", not page.evaluate(tinted))
    page.click('#modeSwitch [data-mode="write"]')
    check("which Write mode shows", page.evaluate(tinted))


def test_a_file_titled_only_on_its_page(page, base: str, created: list[str]) -> None:
    """MuseScore 2 wrote the Maple Leaf Rag's title and composer only as words on its first page."""
    rag = next((ROOT / ".venv").glob("lib/python*/site-packages/music21/corpus/joplin/maple_leaf_rag.mxl"))
    page.goto(base)
    page.set_input_files("#file", str(rag))
    page.wait_for_selector("#pages svg")
    score_id = page.evaluate("() => scoreId")
    created.append(score_id)
    check("a file that prints its title only on the page is called by it in the top bar", page.inner_text("#scoreName") == "Maple Leaf Rag", page.inner_text("#scoreName"))
    score_pane(page)
    check("and in the inspector, with its composer", (page.input_value("#scoreTitle"), page.input_value("#scoreComposer")) == ("Maple Leaf Rag", "Scott Joplin"), (page.input_value("#scoreTitle"), page.input_value("#scoreComposer")))
    page.click("#libraryToggle")
    tile = page.locator(f'#historyList a[data-score="{score_id}"]')
    tile.wait_for()
    check("the library lists it by its title, as opened from a file", tile.locator(".name").inner_text() == "Maple Leaf Rag" and "opened from a file" in tile.locator(".state").inner_text(), tile.inner_text())
    page.fill("#homeSearch", "maple leaf")
    check("and its search finds it", page.locator(f'#historyList a[data-score="{score_id}"]').count() == 1)
    page.fill("#homeSearch", "")
    page.click("#libraryClose")


def test_sound_of_marks(page, base: str, created: list[str]) -> None:
    written_melody(page, base, created, tune="cdefcdef")
    select_notes(page, 0)
    menu(page, "Add", "Text", "Tempo marking")
    page.fill("#chordInput", "60")
    page.keyboard.press("Enter")
    settle(page)
    select_notes(page, 0)
    choose(page, "dynamic:pp")
    settle(page)
    select_notes(page, 4)
    choose(page, "dynamic:ff")
    settle(page)
    select_notes(page, 2)
    menu(page, "Add", "Text", "Tempo marking")
    page.fill("#chordInput", "120")
    page.keyboard.press("Enter")
    settle(page)
    select_notes(page, 6)
    page.keyboard.press("Shift+S")
    settle(page)
    heard = page.evaluate("""async () => {
        const data = await (await fetch(`/api/scores/${scoreId}/playback`)).json();
        const rate = 44100;
        const audio = new OfflineAudioContext(1, rate * 8, rate);
        schedule(audio, data, 0, 0);
        const samples = (await audio.startRendering()).getChannelData(0);
        const loudness = (from, to) => {
            let top = 0;
            for (let index = Math.floor(from * rate); index < to * rate; index++) top = Math.max(top, Math.abs(samples[index]));
            return top;
        };
        const fast = new OfflineAudioContext(1, rate * 8, rate);
        const { at } = schedule(fast, data, 0, 0, 2);
        return {
            starts: data.notes.slice(0, 5).map(note => note.start),
            soft: loudness(0.1, 0.4),
            loud: loudness(3.1, 3.3),
            sixth: loudness(4.02, 4.2),
            gap: loudness(4.3, 4.45),
            total: at(data.total),
        };
    }""")
    check("a soft passage is quieter than a loud one", heard["soft"] * 5 < heard["loud"], heard)
    check("a tempo change makes the later notes faster", heard["loud"] > 0.05, heard)
    check("a staccato note stops early", heard["sixth"] > 0.05 and heard["gap"] < heard["sixth"] / 10, heard)
    # Two beats at 60 and fourteen at 120 take nine seconds, or half that at double speed.
    check("the speed control halves the time", abs(heard["total"] - 4.5) < 0.01, heard["total"])


def test_sound(page, base: str, created: list[str]) -> None:
    score_id = open_blank(page, base, created, bars=3)
    page.keyboard.press("5")
    page.keyboard.type("cd", delay=0)
    page.keyboard.press("6")
    page.keyboard.press("e")
    settle(page)
    page.keyboard.press("5")
    page.keyboard.type("ggg", delay=0)
    settle(page)
    page.keyboard.press("Escape")
    click_on(page, page.locator("#pages g.note").nth(3))
    page.keyboard.press("ArrowRight")
    page.keyboard.press("t")
    settle(page)
    bar_two = page.evaluate("""() => document.querySelectorAll("#pages g.measure")[1].querySelector("g.note").id""")
    click_on(page, page.locator(f"[id='{bar_two}']"))
    choose(page, "repeat:backward")
    settle(page)
    first = page.evaluate(HEAR)
    heard = first["heard"]
    check("each note sounds at its written pitch, on its own beat", heard[:6] == [72, 72, 74, 74, 76, 76], heard[:8])
    check("a half note keeps sounding", heard[6:8] == [76, 76], heard[:8])
    check("the next bar starts on time", heard[8:14] == [79] * 6, heard[8:16])
    check("a rest is silent", heard[14:16] == [None, None], heard[14:16])
    check("the repeat plays the start again", heard[16:24] == heard[:8], heard[16:24])
    check("the last bar is silent, as written", heard[32:] == [None] * 8, heard[32:])
    check("the audio is as long as the score", abs(first["seconds"] - (20 * 60 / first["tempo"] + 0.3)) < 0.1, first["seconds"])
    check("a repeated note starts again", first["plainJoin"] < 0.8, first["plainJoin"])
    check("a tied note keeps sounding", first["tiedJoin"] > 0.9, first["tiedJoin"])
    click_on(page, page.locator("#pages g.note").nth(2))
    page.click("#play")
    page.wait_for_function("() => document.querySelector('#pages .playing')")
    check("the playing note lights up", page.locator("#pages .playing").count() >= 1)
    check("playback starts from the selected note", page.get_attribute("#play", "data-notes") == "8", page.get_attribute("#play", "data-notes"))
    page.click("#play")
    check("playback stops", page.locator("#pages .playing").count() == 0)


def test_rewind_shows_where_play_starts(page, base: str, created: list[str]) -> None:
    """Rewind, stopped, brings the place Play will start from into sight: the beginning, or the loop's start."""
    rag = next((ROOT / ".venv").glob("lib/python*/site-packages/music21/corpus/joplin/maple_leaf_rag.mxl"))
    page.goto(base)
    page.set_input_files("#file", str(rag))
    page.wait_for_selector("#pages svg")
    created.append(page.evaluate("() => scoreId"))
    page.keyboard.press("Alt+p")
    page.wait_for_function("() => playState.data")
    page.evaluate("() => { $('desk').scrollTop = $('desk').scrollHeight; }")
    page.click("#rewind")
    top = page.evaluate("() => pageElements()[0].getBoundingClientRect().top - $('desk').getBoundingClientRect().top")
    check("Rewind with the end of the score in sight goes back to its first page", 0 <= top < 30, top)
    notes = page.locator("#pages g.note")
    click_on(page, notes.nth(40))
    page.keyboard.press("a")
    click_on(page, notes.nth(48))
    page.keyboard.press("b")
    page.evaluate("() => { $('desk').scrollTop = $('desk').scrollHeight; }")
    page.click("#rewind")
    shown = page.evaluate("() => { const box = document.getElementById(playState.loop.first).closest('g.measure').getBoundingClientRect(), room = $('desk').getBoundingClientRect(); return box.top >= room.top && box.bottom <= room.bottom; }")
    check("and with a loop, to the bar of the loop's first note, whole", shown, page.evaluate("() => $('desk').scrollTop"))
    page.click("#practiceLoop")
    page.keyboard.press("Escape")
    page.keyboard.press("Alt+w")


def wait_playing(page, playing: bool) -> None:
    page.wait_for_function("wanted => document.querySelector('#play').getAttribute('aria-pressed') === wanted", arg=str(playing).lower())


def test_playback_toolbar(page, base: str, shots: Path | None, created: list[str]) -> None:
    written_melody(page, base, created, bars=4, tune="cdefgabcdefg")
    page.wait_for_function("() => playState.data !== null")
    check("the toolbar has rewind, play, loop, metronome and settings", all(page.is_visible(f"#{name}") for name in ("rewind", "play", "loop", "metronome", "playSettings")))
    check("it shows the tempo", page.inner_text("#tempoValue") == "100", page.inner_text("#tempoValue"))
    page.wait_for_function("() => $('beatCounter').value === '3.4'")
    check("and the position at the note selected, the last written", (page.input_value("#timeCounter"), page.input_value("#beatCounter")) == ("00:00:06.6", "3.4"), (page.input_value("#timeCounter"), page.input_value("#beatCounter")))
    page.keyboard.press("Escape")
    page.click("#rewind")
    check("rewound, at the start", (page.input_value("#timeCounter"), page.input_value("#beatCounter")) == ("00:00:00.0", "1.1"))
    page.fill("#beatCounter", "3.1")
    page.keyboard.press("Enter")
    check("a measure typed in moves the position there", page.input_value("#timeCounter") == "00:00:04.8", page.input_value("#timeCounter"))
    page.keyboard.press(" ")
    wait_playing(page, True)
    check("with nothing selected, Play starts from that position", page.get_attribute("#play", "data-notes") == "4", page.get_attribute("#play", "data-notes"))
    page.wait_for_timeout(400)
    page.keyboard.press(" ")
    wait_playing(page, False)
    measure = page.input_value("#beatCounter")
    check("stopping keeps the place it got to", measure.startswith("3."), measure)
    page.keyboard.press(" ")
    wait_playing(page, True)
    check("and Play carries on from there", page.get_attribute("#play", "data-notes") in ("3", "4"), page.get_attribute("#play", "data-notes"))
    page.keyboard.press(" ")
    wait_playing(page, False)
    page.click("#rewind")
    check("rewind goes back to the start", (page.input_value("#timeCounter"), page.input_value("#beatCounter")) == ("00:00:00.0", "1.1"))
    page.fill("#timeCounter", "00:00:01.2")
    page.keyboard.press("Enter")
    check("a time typed in moves the position there", page.input_value("#beatCounter") == "1.3", page.input_value("#beatCounter"))

    select_notes(page, 1, 2)
    page.click("#loop")
    check("the loop button turns on", page.get_attribute("#loop", "aria-pressed") == "true")
    check("flags mark where the loop starts and ends", page.locator(".loopMarker.in").count() == 1 and page.locator(".loopMarker.out").count() == 1)
    page.click("#play")
    wait_playing(page, True)
    check("the loop plays only the selection", page.get_attribute("#play", "data-notes") == "2", page.get_attribute("#play", "data-notes"))
    page.wait_for_timeout(1700)  # Two quarter notes at 100 a minute take 1.2 seconds.
    place = page.evaluate("() => player && playingPlace()")
    check("and goes round again", place is not None and 1 <= place <= 3, place)
    if shots:
        page.screenshot(path=str(shots / "playback.png"))
    page.click("#play")
    wait_playing(page, False)
    page.click("#loop")
    check("the loop can be turned off", page.get_attribute("#loop", "aria-pressed") == "false" and page.locator(".loopMarker").count() == 0)

    page.click("#metronome")
    check("the metronome turns on", page.get_attribute("#metronome", "aria-pressed") == "true")
    beats = page.evaluate("""async () => {
        const data = await fetchPlayback();
        const { beats } = schedule(new OfflineAudioContext(1, 44100, 44100), data, 0, 0, 1, Infinity, { metronome: playState.metronome });
        return beats.map(beat => [beat.place, beat.strong]);
    }""")
    check("it ticks every beat, higher on each bar's first", beats == [[place, place % 4 == 0] for place in range(16)], beats[:6])
    with page.expect_download() as download:
        menu(page, "File", "Export", "Audio (WAV)")
    with wave.open(str(download.value.path())) as sound:
        rate = sound.getframerate()
        samples = array.array("h", sound.readframes(sound.getnframes()))
    check("exported audio has the ticks in it while it's on", max(abs(sample) for sample in samples[int(rate * 0.6 * 12.5) :]) > 1000)
    page.click("#metronome")

    page.fill("#beatCounter", "1.3")
    page.keyboard.press("Enter")
    page.click("#tempoButton")
    page.fill("#speedValue", "200")
    page.keyboard.press("Enter")
    check("the speed doubles the tempo shown", page.inner_text("#tempoValue") == "200", page.inner_text("#tempoValue"))
    check("and halves the time to a place", page.input_value("#timeCounter") == "00:00:00.6", page.input_value("#timeCounter"))
    page.click("#speedReset")
    check("reset goes back to the written tempo", page.inner_text("#tempoValue") == "100")
    page.keyboard.press("Escape")
    page.mouse.click(5, 5)
    settle(page)


def shown_pages(page) -> list[int]:
    """The pages a reader has in view, counted from 0."""
    return page.evaluate("() => pagesInView().shown")


def test_modes(page, base: str, shots: Path | None, created: list[str]) -> None:
    score_id = open_blank(page, base, created, bars=40)
    page.keyboard.press("5")
    page.keyboard.type("cdefgabc", delay=0)
    settle(page)
    page.keyboard.press("Escape")
    settle(page)
    system_breaks(page, 1)
    settle(page)
    pages = page.locator("#pages .page").count()
    check("a long score has several pages", pages >= 3, pages)
    page.evaluate("() => { window.drawnBefore = [...document.querySelectorAll('#pages .page')]; }")
    select_notes(page, 0)
    press(page, "ArrowUp")
    kept = page.evaluate("() => [...document.querySelectorAll('#pages .page')].filter(element => window.drawnBefore.includes(element)).length")
    check("an edit draws again only the page it changed", kept == pages - 1, (kept, pages))
    press(page, "Control+z")
    press(page, "Escape")
    check("a score opens in Write, with note input and the inspector", page.get_attribute('#modeSwitch [data-mode="write"]', "aria-checked") == "true" and page.is_visible("#noteBar") and page.is_visible("#inspector"))
    show_instrument(page)
    page.click('#modeSwitch [data-mode="read"]')
    check("Read puts away the note input, the inspector, the library and the instrument", all(page.is_hidden(name) for name in ("#noteBar", "#inspector", "#library", "#dock", "#practiceBar")))
    check("and fits the music to the window's width, up to one and a half times its printed size", page.input_value("#zoomChoice") == "width" and abs(zoom_factor(page) - 1.5) < 0.01, zoom_factor(page))
    top = page.evaluate("() => $('desk').scrollTop")
    page.keyboard.press(" ")
    check("where Space reads down the page", page.evaluate("() => $('desk').scrollTop") > top)
    for _ in range(8):
        page.keyboard.press(" ")
    check("and on to the next one below it", page.evaluate("() => pagesInView().shown[0]") >= 1, page.evaluate("() => pagesInView().shown"))
    page.keyboard.press("Home")
    page.select_option("#zoomChoice", "page")
    check("Whole page fits a page in the window", page.evaluate("() => document.querySelector('#pages .page').getBoundingClientRect().height <= $('desk').clientHeight"))
    check("it says which page is in view", page.inner_text("#pageCount").startswith("Page") and f"of {pages}" in page.inner_text("#pageCount"), page.inner_text("#pageCount"))
    start = shown_pages(page)
    page.keyboard.press(" ")
    after_space = shown_pages(page)
    check("Space turns the page", after_space[0] > start[0], (start, after_space))
    page.keyboard.press("Shift+ ")
    check("and Shift+Space turns it back", shown_pages(page) == start, shown_pages(page))
    page.keyboard.press("PageDown")
    check("Page Down turns it too, as a page-turning pedal does", shown_pages(page) == after_space, shown_pages(page))
    page.keyboard.press("ArrowLeft")
    check("and the arrows", shown_pages(page) == start, shown_pages(page))
    desk = page.locator("#desk").bounding_box()
    page.mouse.click(desk["x"] + desk["width"] * 0.8, desk["y"] + desk["height"] / 2)
    check("a click on the right of the score turns forward", shown_pages(page) == after_space, shown_pages(page))
    page.mouse.click(desk["x"] + desk["width"] * 0.2, desk["y"] + desk["height"] / 2)
    check("and on the left back", shown_pages(page) == start, shown_pages(page))
    page.keyboard.press("End")
    check("End goes to the last page", shown_pages(page)[-1] == pages - 1, shown_pages(page))
    page.keyboard.press("Home")
    check("and Home to the first", shown_pages(page)[0] == 0, shown_pages(page))
    before = read_notes(base, score_id)
    for key in ("c", "Delete", "5", "Control+k"):
        page.keyboard.press(key)
    settle(page)
    check("Read changes nothing, whatever is pressed", read_notes(base, score_id) == before and page.is_hidden("#editor"))
    if shots:
        page.screenshot(path=str(shots / "read.png"))
    page.evaluate("() => followNote(document.querySelectorAll('#pages .page')[2].querySelector('g.note, g.rest, g.mRest'))")
    check("playback following a note turns the page to it", 2 in shown_pages(page), shown_pages(page))
    page.reload()
    page.wait_for_selector("#pages svg")
    check("the mode is kept for next time", page.get_attribute('#modeSwitch [data-mode="read"]', "aria-checked") == "true")
    page.keyboard.press("Alt+p")
    check("Alt+P goes to Practice", page.get_attribute("body", "data-mode") == "practice" and page.is_visible("#practiceBar") and page.is_hidden("#noteBar") and page.is_hidden("#inspector"))
    page.keyboard.press("Alt+r")
    check("Alt+R to Read", page.get_attribute("body", "data-mode") == "read")
    page.keyboard.press("n")
    settle(page)
    check("N in Read starts writing", page.get_attribute("body", "data-mode") == "write" and page.get_attribute("#inputToggle", "aria-pressed") == "true")
    page.keyboard.press("Escape")
    page.keyboard.press("Alt+w")
    check("and Alt+W keeps to Write", page.get_attribute("body", "data-mode") == "write" and page.input_value("#zoomChoice") != "page")


def test_writing_starts_in_write(page, base: str, created: list[str]) -> None:
    """Note input belongs to Write: whatever turns it on from Read or Practice goes there too."""
    first = open_blank(page, base, created)
    page.keyboard.press("Escape")
    page.keyboard.press("Alt+r")
    menu(page, "File", "New…")
    page.click('#quickStart [data-quick="piano"] .start')
    page.wait_for_function("id => scoreId !== id && score !== null && editor.on", arg=first)
    score_id = page.evaluate("() => scoreId")
    created.append(score_id)
    check("a new score opens in Write with note input on, though Read was the last mode", page.get_attribute("body", "data-mode") == "write" and page.get_attribute("#inputToggle", "aria-pressed") == "true" and page.is_visible("#noteBar"), page.get_attribute("body", "data-mode"))
    page.keyboard.press("c")
    settle(page)
    written = pitched(read_notes(base, score_id))
    check("and a letter typed straight away is written", len(written) == 1 and written[0].startswith("C"), written)
    page.keyboard.press("Escape")
    page.keyboard.press("Alt+p")
    menu(page, "Add", "Notes", "Note input")
    settle(page)
    check("Add ▸ Note input in Practice goes to Write", page.get_attribute("body", "data-mode") == "write" and page.evaluate("() => editor.on"), page.get_attribute("body", "data-mode"))
    page.keyboard.press("Escape")
    page.keyboard.press("Alt+r")
    command(page, "note input")
    settle(page)
    check("and so does Note input from the command palette in Read", page.get_attribute("body", "data-mode") == "write" and page.evaluate("() => editor.on"), page.get_attribute("body", "data-mode"))
    page.keyboard.press("Escape")


def zoom_factor(page) -> float:
    return float(page.evaluate("() => getComputedStyle(document.documentElement).getPropertyValue('--zoom')"))


def page_boxes(page) -> list[dict]:
    """Where each page is on the desk, and the desk itself, as the window shows them."""
    return page.evaluate("() => [...document.querySelectorAll('#pages .page')].map(page => { const box = page.getBoundingClientRect(); return { left: box.left, right: box.right, top: box.top }; })")


def test_reading_on_a_laptop(page, base: str, created: list[str]) -> None:
    """At a laptop's whole window, Read and Practice show more of the music than one system at a time."""
    rag = next((ROOT / ".venv").glob("lib/python*/site-packages/music21/corpus/joplin/maple_leaf_rag.mxl"))
    size = page.viewport_size
    page.set_viewport_size({"width": 1886, "height": 1080})
    page.goto(base)
    page.set_input_files("#file", str(rag))
    page.wait_for_selector("#pages svg")
    created.append(page.evaluate("() => scoreId"))
    pages = page.locator("#pages .page").count()
    page.keyboard.press("Alt+w")
    page.select_option("#zoomChoice", "width")
    writing = zoom_factor(page)
    page.keyboard.press("Alt+r")
    page.select_option("#zoomChoice", "width")
    desk = page.locator("#desk").bounding_box()
    first = page_boxes(page)[0]
    check("Read fitted to a wide window draws the music no larger than one and a half times its printed size", abs(zoom_factor(page) - 1.5) < 0.01, zoom_factor(page))
    check("with the pages in the middle of the window", abs((first["left"] - desk["x"]) - (desk["x"] + desk["width"] - first["right"])) < 20, (first, desk))
    page.keyboard.press("Alt+p")
    page.select_option("#zoomChoice", "width")
    check("and so does Practice", abs(zoom_factor(page) - 1.5) < 0.01, zoom_factor(page))
    check("while Write keeps the music as wide as it has room for, to aim at", writing > 1.6, writing)

    page.keyboard.press("Alt+r")
    page.select_option("#zoomChoice", "page")
    boxes = page_boxes(page)
    check("Whole page shows two pages side by side, as an open book, when the window has room", pages >= 4 and boxes[0]["top"] == boxes[1]["top"] and boxes[1]["right"] <= desk["x"] + desk["width"] and boxes[2]["top"] > boxes[0]["top"], boxes[:3])
    page.wait_for_timeout(100)
    check("and says so", page.inner_text("#pageCount") == f"Pages 1–2 of {pages}", page.inner_text("#pageCount"))
    page.keyboard.press(" ")
    check("Space turns both pages at once", shown_pages(page) == [2, 3], shown_pages(page))
    page.keyboard.press("Shift+ ")
    check("and Shift+Space turns both back", shown_pages(page) == [0, 1], shown_pages(page))
    page.mouse.click(desk["x"] + desk["width"] * 0.8, desk["y"] + desk["height"] / 2)
    check("a click on the right turns a spread on too", shown_pages(page) == [2, 3], shown_pages(page))
    page.keyboard.press("Home")
    check("Home goes back to the first spread", shown_pages(page) == [0, 1], shown_pages(page))
    page.keyboard.press("End")
    check("and End to the last", shown_pages(page)[-1] == pages - 1 and page.locator("#pages .page").nth(pages - 1).bounding_box()["y"] >= desk["y"] - 1, shown_pages(page))
    page.keyboard.press("Home")
    page.evaluate("() => followNote([...document.querySelectorAll('#pages .page')][2].querySelector('g.note'))")
    check("playback following a note turns to its spread", shown_pages(page) == [2, 3], shown_pages(page))

    page.set_viewport_size({"width": 940, "height": 1080})
    page.wait_for_timeout(200)
    boxes = page_boxes(page)
    check("on a window with room for one page, Whole page shows one to a row", boxes[1]["top"] > boxes[0]["top"] and boxes[0]["left"] == boxes[1]["left"], boxes[:2])
    page.keyboard.press("Home")
    page.keyboard.press(" ")
    check("and Space turns one page", shown_pages(page) == [1], shown_pages(page))
    page.select_option("#zoomChoice", "width")
    page.keyboard.press("Alt+w")
    page.set_viewport_size(size)


def systems_cut_at_the_top(page) -> list[int]:
    """The systems the top of the window cuts through, counted from 0, their notes and marks above the staff and all."""
    return page.evaluate("""() => {
        const top = $("desk").getBoundingClientRect().top;
        return [...document.querySelectorAll("#pages g.system")].map((system, index) => [system.getBoundingClientRect(), index])
            .filter(([box]) => box.top < top - 0.5 && box.bottom > top + 0.5).map(([, index]) => index);
    }""")


def test_reading_on_a_system_at_a_time(page, base: str, created: list[str]) -> None:
    """Space in Read brings up the next system whole, high notes and all, and never cuts one under the top bar."""
    rag = next((ROOT / ".venv").glob("lib/python*/site-packages/music21/corpus/joplin/maple_leaf_rag.mxl"))
    page.goto(base)
    page.set_input_files("#file", str(rag))
    page.wait_for_selector("#pages svg")
    created.append(page.evaluate("() => scoreId"))
    page.keyboard.press("Alt+r")
    page.select_option("#zoomChoice", "width")
    page.keyboard.press("Home")
    systems = page.locator("#pages g.system").count()
    cut, tops = [], []
    for _ in range(systems):
        page.keyboard.press(" ")
        cut += systems_cut_at_the_top(page)
        tops.append(page.evaluate("() => { const top = $('desk').getBoundingClientRect().top; return Math.min(...[...document.querySelectorAll('#pages g.system')].map(system => system.getBoundingClientRect().top).filter(at => at >= top - 0.5)) - top; }"))
    check("reading on with Space never cuts a system under the top bar", not cut, cut)
    check("and brings the next one up to the top, a little below it", all(0 <= gap < 30 for gap in tops[:-1]), tops)
    check("down to the last page", shown_pages(page)[-1] == page.locator("#pages .page").count() - 1, shown_pages(page))
    cut = []
    for _ in range(systems):
        page.keyboard.press("Shift+ ")
        cut += systems_cut_at_the_top(page)
    check("and back with Shift+Space neither", not cut and page.evaluate("() => $('desk').scrollTop") == 0, cut)
    page.keyboard.press("Alt+w")


def music_at_the_top(page, kind: str = "g.system") -> list[int]:
    """The first system, or bar, any of which is in the window, counted from 0."""
    return page.evaluate("""kind => {
        const room = $("desk").getBoundingClientRect();
        return [...document.querySelectorAll(`#pages ${kind}`)].map(element => element.getBoundingClientRect())
            .findIndex(box => box.bottom > room.top + 1 && box.top < room.bottom - 1 && box.right > room.left + 1 && box.left < room.right - 1);
    }""", kind)


def place_in_window(page, index: int, kind: str = "g.system") -> list[int]:
    """How far below the window's top a system, or bar, begins, how far right of its left edge, and how far left of its right edge it ends."""
    return page.evaluate("""([index, kind]) => {
        const room = $("desk").getBoundingClientRect(), box = document.querySelectorAll(`#pages ${kind}`)[index].getBoundingClientRect();
        return [Math.round(box.top - room.top), Math.round(box.left - room.left), Math.round(room.right - box.right)];
    }""", [index, kind])


def at_the_top(place: list[int]) -> bool:
    """Whether a system is at the top of the window, whole across it, as reading on brings one."""
    return 0 <= place[0] < 30 and place[1] >= 0 and place[2] >= 0


def test_zooming_keeps_the_music_in_sight(page, base: str, created: list[str]) -> None:
    """A new zoom keeps the music that was at the top of the window there, however the zoom is changed."""
    rag = next((ROOT / ".venv").glob("lib/python*/site-packages/music21/corpus/joplin/maple_leaf_rag.mxl"))
    size = page.viewport_size
    page.set_viewport_size({"width": 1886, "height": 1080})
    page.goto(base)
    page.set_input_files("#file", str(rag))
    page.wait_for_selector("#pages svg")
    created.append(page.evaluate("() => scoreId"))
    page.keyboard.press("Alt+r")
    page.select_option("#zoomChoice", "width")
    page.keyboard.press("Home")
    page.keyboard.press(" ")
    system = music_at_the_top(page)
    on_page = page.evaluate("index => pageElements().indexOf(document.querySelectorAll('#pages g.system')[index].closest('.page'))", system)
    page.select_option("#zoomChoice", "page")
    check("Whole page after reading on shows the row with the page being read", on_page in shown_pages(page), (system, on_page, shown_pages(page)))
    page.select_option("#zoomChoice", "width")
    check("and Fit width again the system being read", at_the_top(place_in_window(page, system)), place_in_window(page, system))
    page.select_option("#zoomChoice", "page")
    page.keyboard.press(" ")
    turned = shown_pages(page)
    page.select_option("#zoomChoice", "width")
    top = page.evaluate("index => pageElements()[index].getBoundingClientRect().top - $('desk').getBoundingClientRect().top", turned[0])
    check("Fit width after turning a spread shows its first page from the top", 0 <= top < 30, (turned, top))
    for _ in range(2):
        page.keyboard.press(" ")
    system = music_at_the_top(page)
    kept = []
    for change in ("Control+=", "Control+-", "Control+-", "100"):
        if change.isdigit():
            page.select_option("#zoomChoice", change)
        else:
            page.keyboard.press(change)
        kept.append((change, round(zoom_factor(page), 2), place_in_window(page, system)))
    check("zooming in or out, by the keys or the menu, keeps the system being read at the top", all(at_the_top(place) for *_, place in kept), (system, kept))
    page.keyboard.press("Alt+w")
    writing = place_in_window(page, system)
    page.keyboard.press("Alt+r")
    back = place_in_window(page, system)
    check("and so does going to Write and back, each at its own zoom", at_the_top(writing) and at_the_top(back), (system, writing, back))
    page.select_option("#zoomChoice", "width")
    page.keyboard.press("Home")
    page.keyboard.press(" ")
    system = music_at_the_top(page)
    page.set_viewport_size({"width": 960, "height": 1080})
    page.wait_for_timeout(200)
    check("and a narrower window, at a zoom fitted to it", at_the_top(place_in_window(page, system)) and zoom_factor(page) < 1.4, (system, place_in_window(page, system), zoom_factor(page)))
    page.set_viewport_size({"width": 1886, "height": 1080})
    page.select_option("#viewMode", "horizontal")
    settle(page)
    page.select_option("#zoomChoice", "100")
    page.evaluate("() => { const bar = document.querySelectorAll('#pages g.measure')[20].getBoundingClientRect(); $('desk').scrollLeft += bar.left - $('desk').getBoundingClientRect().left - 40; }")
    along = place_in_window(page, 20, "g.measure")
    page.keyboard.press("Control+=")
    zoomed = place_in_window(page, 20, "g.measure")
    check("in the one-line view, the bar at the left of the window stays there", abs(zoomed[1] - along[1]) < 2, (along, zoomed))
    page.select_option("#viewMode", "page")
    settle(page)
    page.keyboard.press("Alt+w")
    page.set_viewport_size(size)


def test_pages_turned_back_to_are_the_ones_kept(page, base: str, created: list[str]) -> None:
    """After turning the pages in Whole page, another zoom or mode shows the pages turned to, not those of an older zoom."""
    rag = next((ROOT / ".venv").glob("lib/python*/site-packages/music21/corpus/joplin/maple_leaf_rag.mxl"))
    size = page.viewport_size
    page.set_viewport_size({"width": 1886, "height": 1080})
    page.goto(base)
    page.set_input_files("#file", str(rag))
    page.wait_for_selector("#pages svg")
    created.append(page.evaluate("() => scoreId"))
    page.keyboard.press("Alt+r")
    page.select_option("#zoomChoice", "width")
    page.keyboard.press("Home")
    on_page = lambda: page.evaluate("index => pageElements().indexOf(document.querySelectorAll('#pages g.system')[index].closest('.page'))", music_at_the_top(page))
    for _ in range(10):
        if on_page() == 1:
            break
        page.keyboard.press(" ")
    page.select_option("#zoomChoice", "page")
    page.keyboard.press(" ")
    page.keyboard.press("Home")
    check("reading the second page at Fit width, then Whole page, a spread on and Home, shows the first spread", shown_pages(page) == [0, 1], shown_pages(page))
    page.keyboard.press("Alt+p")
    top = page.evaluate("() => pageElements()[0].getBoundingClientRect().top - $('desk').getBoundingClientRect().top")
    check("Practice at Fit width then starts from the top of the first page, not the second page read before", 0 <= top < 30, (top, music_at_the_top(page)))
    page.keyboard.press("Alt+r")
    page.select_option("#zoomChoice", "width")
    page.set_viewport_size(size)


def test_the_zoom_menu_reads_in_full(page, base: str, created: list[str]) -> None:
    """Every zoom in the menu at the bottom right reads in full, and the bar keeps its width whichever is chosen."""
    open_blank(page, base, created)
    page.keyboard.press("Escape")
    cut = page.evaluate("""() => {
        const choice = $("zoomChoice"), style = getComputedStyle(choice);
        // A menu of that one choice alone is as wide as a browser needs to show it whole.
        return [...choice.options].map(option => {
            const alone = document.createElement("select");
            alone.style.cssText = `position: absolute; visibility: hidden; width: auto; font: ${style.font}; padding: ${style.padding}; border: ${style.border}`;
            alone.append(new Option(option.text));
            choice.parentElement.append(alone);
            const needs = alone.offsetWidth;
            alone.remove();
            return [option.text, needs, choice.offsetWidth];
        }).filter(([, needs, has]) => needs > has);
    }""")
    check("every zoom in the menu, Whole page too, reads in full", not cut, cut)
    widths = set()
    for value in page.eval_on_selector_all("#zoomChoice option", "options => options.map(option => option.value)"):
        page.select_option("#zoomChoice", value)
        widths.add(round(page.locator("#viewTools").bounding_box()["width"]))
    check("and the zoom bar keeps its width whichever is chosen", len(widths) == 1, widths)
    page.select_option("#zoomChoice", "width")


def test_top_bar_at_half_a_screen(page, base: str, created: list[str]) -> None:
    """A window tiled to half a laptop's screen keeps the title and the instrument readable."""
    open_blank(page, base, created, staff="piano")
    page.keyboard.press("Escape")
    menu(page, "File", "Title and composer…")
    page.fill("#titleInput", "Autumn Leaves in the Evening Rain")
    page.click("#projectDialog button[type=submit]")
    settle(page)
    switcher = "() => ({ shown: getComputedStyle($('partName')).display !== 'none', cut: $('partName').scrollWidth > $('partName').clientWidth + 1 || $('partSwitch').scrollWidth > $('partSwitch').clientWidth + 1, label: $('partSwitch').getAttribute('aria-label'), tip: $('partSwitch').title })"
    title = "() => { const style = getComputedStyle($('scoreName')); return { cut: $('scoreName').scrollWidth > $('scoreName').clientWidth + 1, ellipsis: style.textOverflow === 'ellipsis' && style.display === 'block', tip: $('scoreName').title }; }"
    size = page.viewport_size
    page.set_viewport_size({"width": 1886, "height": size["height"]})
    page.wait_for_timeout(100)
    wide = page.evaluate(switcher)
    check("on a wide window the instrument switcher names the part", wide["shown"] and not wide["cut"], wide)
    page.set_viewport_size({"width": 940, "height": size["height"]})
    page.wait_for_timeout(100)
    narrow = page.evaluate(switcher)
    check("at half a laptop's screen it shows only the instrument's icon, not a cut name", not narrow["shown"] and not narrow["cut"], narrow)
    check("naming the part in its tooltip and to a screen reader", "Piano" in (narrow["label"] or "") and "Piano" in narrow["tip"], narrow)
    named = page.evaluate(title)
    check("and a title too long for the room ends in an ellipsis, with the whole title in its tooltip", named["cut"] and named["ellipsis"] and "Autumn Leaves in the Evening Rain" in named["tip"], named)
    page.set_viewport_size(size)


def test_library(page, base: str, created: list[str]) -> None:
    first = written_melody(page, base, created, tune="cdef")
    menu(page, "File", "Title and composer…")
    page.fill("#titleInput", "Library Song One")
    page.click("#projectDialog button[type=submit]")
    settle(page)
    second = written_melody(page, base, created, tune="gfed")
    check("the library folds away when a score opens", page.is_hidden("#library") and page.get_attribute("#libraryToggle", "aria-pressed") == "false")
    page.click("#libraryToggle")
    page.wait_for_selector(f'#historyList a[data-score="{first}"]')
    check("and its button brings it back beside the open score", page.is_visible("#library") and page.is_visible("#pages"))
    bar, add = page.locator("#noteBar").bounding_box(), page.locator("#addButton").bounding_box()
    check("the note input bar keeps every button in sight beside it", add["x"] + add["width"] <= bar["x"] + bar["width"], (add, bar))
    check("and lists the scores, the open one marked", page.get_attribute(f'#historyList a[data-score="{second}"]', "aria-current") == "true" and page.get_attribute(f'#historyList a[data-score="{first}"]', "aria-current") is None)
    page.fill("#homeSearch", "library song")
    shown = page.locator("#historyList a").count()
    check("its search finds a score by its title", shown >= 1 and page.locator(f'#historyList a[data-score="{first}"]').count() == 1 and page.locator(f'#historyList a[data-score="{second}"]').count() == 0, shown)
    page.click(f'#historyList a[data-score="{first}"]')
    page.wait_for_function("id => scoreId === id && score !== null", arg=first)
    check("a click opens it in place of the other", page.inner_text("#scoreName") == "Library Song One")
    check("and folds the library away", page.is_hidden("#library"))
    page.click("#libraryToggle")
    page.fill("#homeSearch", "")
    page.click("#libraryClose")
    check("the library folds away", page.is_hidden("#library") and page.get_attribute("#libraryToggle", "aria-pressed") == "false")
    page.keyboard.press("F6")
    check("and F6 brings it back", page.is_visible("#library"))
    menu(page, "File", "Close")
    check("with nothing open the library is the whole window", page.is_visible("#library") and page.is_hidden("#workspace") and page.is_hidden("#inspector"))
    check("and shows each score as a page", page.locator(f'#historyList a[data-score="{first}"] img').count() == 1)
    check("a score is begun with New or Open, with no camera button doing what Open does", page.locator(".libraryActions > *").all_inner_texts() == ["New", "Open…"], page.locator(".libraryActions > *").all_inner_texts())


def test_back_and_forward_follow_the_address(page, base: str, created: list[str]) -> None:
    """Back and Forward changed the address but not the score shown, so the two drifted apart, and a
    reload then opened another score than the one on screen. Another score's address did nothing."""
    first = post_json(base, "/api/scores/blank", {"measures": 2, "title": "Going Back One"})["id"]
    second = post_json(base, "/api/scores/blank", {"measures": 2, "title": "Going Back Two"})["id"]
    created.extend([first, second])
    opened = lambda score_id: page.wait_for_function("id => scoreId === id && score !== null && !document.getElementById('workspace').hidden", arg=score_id)
    page.goto(base)
    page.click(f'#historyList a[data-score="{first}"]')
    opened(first)
    page.click("#libraryToggle")
    page.click(f'#historyList a[data-score="{second}"]')
    opened(second)
    page.go_back()
    opened(first)
    check("Back opens the score opened before", page.inner_text("#scoreName") == "Going Back One" and page.url.endswith(f"#{first}"), page.url)
    page.go_back()
    page.wait_for_function("() => document.body.classList.contains('atHome')")
    check("and Back again goes to the library", page.evaluate("() => scoreId") is None and "#" not in page.url, page.url)
    page.go_forward()
    opened(first)
    check("Forward opens it again", page.inner_text("#scoreName") == "Going Back One")
    page.click("#brand")
    page.wait_for_function("() => document.body.classList.contains('atHome')")
    page.go_back()
    opened(first)
    check("Back from the library the logo went to opens the score it left", page.inner_text("#scoreName") == "Going Back One")
    page.evaluate("id => { location.hash = id; }", second)
    opened(second)
    check("another score's address in the same window opens it", page.inner_text("#scoreName") == "Going Back Two")
    page.reload()
    opened(second)
    check("and a reload opens the score that was shown", page.inner_text("#scoreName") == "Going Back Two")


def test_a_score_that_is_gone_says_so(context, base: str) -> None:
    """An old bookmark, or a deleted score's address, opened the library as if nothing had been asked
    for. A page of its own, as the 404 is logged as an error."""
    page = context.new_page()
    try:
        page.goto(f"{base}/#{'0' * 32}")
        page.wait_for_function("() => document.body.classList.contains('atHome') && !document.getElementById('toast').hidden")
        check("a score that isn't there says so, over the library", page.inner_text("#toastText") == "Not in the library" and "#" not in page.url, (page.inner_text("#toastText"), page.url))
    finally:
        page.close()


def test_library_search_by_composer(page, base: str, created: list[str]) -> None:
    """The library finds a score by who wrote it, and says when a search finds nothing."""
    score_id = written_melody(page, base, created, tune="cdef")
    menu(page, "File", "Title and composer…")
    page.fill("#titleInput", "Library Rag")
    page.fill("#composerInput", "Scottie Joplinson")
    page.click("#projectDialog button[type=submit]")
    settle(page)
    page.click("#libraryToggle")
    page.fill("#homeSearch", "joplinson")
    page.wait_for_timeout(100)
    found = page.locator("#historyList a").evaluate_all("tiles => tiles.map(tile => tile.dataset.score)")
    check("its search finds a score by its composer", score_id in found and page.is_hidden("#libraryNone"), found)
    tooltip = page.evaluate("id => document.querySelector(`#historyList a[data-score='${id}']`)?.title ?? ''", score_id)
    check("whose picture names the composer when pointed at", "by Scottie Joplinson" in tooltip, tooltip)
    page.fill("#homeSearch", "nothing is called this")
    page.wait_for_timeout(100)
    said = page.evaluate("() => document.getElementById('libraryNone')?.hidden === false ? document.getElementById('libraryNone').textContent : ''")
    check("a search that finds nothing says so", page.locator("#historyList a").count() == 0 and said == "No match", said)
    page.fill("#homeSearch", "")
    page.wait_for_timeout(100)
    check("and says nothing once the search is cleared", page.is_hidden("#libraryNone"))
    page.click("#libraryClose")


def test_another_score_opened_while_writing(page, base: str, created: list[str]) -> None:
    """A score opened from the library beside one being written in isn't written in by the old cursor."""
    other = written_melody(page, base, created, tune="gfed")
    before = pitched(read_notes(base, other))
    first = written_melody(page, base, created, tune="cd")
    page.keyboard.press("n")
    page.keyboard.type("e", delay=0)
    settle(page)
    check("note input is on in the score being written", page.evaluate("() => editor.on"))
    page.click("#libraryToggle")
    page.click(f'#historyList a[data-score="{other}"]')
    page.wait_for_function("id => scoreId === id && score !== null", arg=other)
    settle(page)
    check("another score opened from the library isn't being written in", not page.evaluate("() => editor.on") and page.get_attribute("#inputToggle", "aria-pressed") != "true", page.evaluate("() => [editor.on, editor.cursor, editor.last]"))
    check("and nothing in it is chosen, so the inspector shows the score", page.evaluate("() => actionTarget()") is None and page.is_visible("#propScore"), page.evaluate("() => actionTarget()"))
    page.keyboard.type("ab", delay=0)
    settle(page)
    check("so letters typed straight away don't write in it", pitched(read_notes(base, other)) == before, pitched(read_notes(base, other)))
    check("and the first score kept what was written in it", pitched(read_notes(base, first)) == ["C5", "D5", "E5"], pitched(read_notes(base, first)))


def test_a_score_opens_at_its_start(page, base: str, created: list[str]) -> None:
    """Another score opened while one is read far down shows its own beginning, not the same depth of it."""
    short = written_melody(page, base, created, tune="cdef")
    rag = next((ROOT / ".venv").glob("lib/python*/site-packages/music21/corpus/joplin/maple_leaf_rag.mxl"))
    page.goto(base)
    page.set_input_files("#file", str(rag))
    page.wait_for_selector("#pages svg")
    created.append(page.evaluate("() => scoreId"))
    page.keyboard.press("Alt+w")
    far_down = "() => { const desk = document.getElementById('desk'); desk.scrollTop = desk.scrollHeight; return desk.scrollTop; }"
    check("the long score is read far down", page.evaluate(far_down) > 2000)
    page.click("#libraryToggle")
    page.click(f'#historyList a[data-score="{short}"]')
    page.wait_for_function("id => scoreId === id && score !== null", arg=short)
    page.wait_for_timeout(200)
    top = "() => [document.getElementById('desk').scrollTop, document.querySelector('#pages g.staff').getBoundingClientRect().top - document.getElementById('desk').getBoundingClientRect().top]"
    scrolled, staff = page.evaluate(top)
    check("a score opened from the library beside it starts at its beginning, its first staff in sight", scrolled == 0 and staff > 0, (scrolled, staff))
    page.click("#libraryToggle")
    page.click(f'#historyList a[data-score="{created[-1]}"]')
    page.wait_for_function("id => scoreId === id && score !== null", arg=created[-1])
    page.evaluate(far_down)
    page.click("#libraryToggle")
    page.click("#blankOpen")
    page.click('#quickStart [data-quick="piano"] .start')
    page.wait_for_function("id => scoreId !== id && score !== null && editor.on", arg=created[-1])
    created.append(page.evaluate("() => scoreId"))
    page.wait_for_timeout(200)
    scrolled, staff = page.evaluate(top)
    check("and so does a new score, with the cursor's staff whole", scrolled == 0 and staff > 0, (scrolled, staff))
    page.keyboard.press("Escape")


def test_inspector(page, base: str, shots: Path | None, created: list[str]) -> None:
    score_id = open_blank(page, base, created, bars=4, staff="piano")
    page.keyboard.press("5")
    page.keyboard.type("cdef", delay=0)
    settle(page)
    page.keyboard.press("Escape")
    settle(page)
    check("leaving note input selects the last note written, which the inspector shows", page.is_visible("#propNote") and page.inner_text("#propKind") == "F5", page.inner_text("#propKind"))
    page.keyboard.press("Escape")
    settle(page)
    check("with nothing selected the inspector shows the score", page.is_visible("#propScore") and page.is_hidden("#propNote") and page.get_attribute('#inspectorTabs [data-pane="score"]', "aria-selected") == "true")
    page.fill("#scoreTitle", "Inspected")
    page.keyboard.press("Enter")
    settle(page)
    check("its title can be typed there", json.loads(fetch_text(base, f"/api/scores/{score_id}"))["title"] == "Inspected" and page.inner_text("#scoreName") == "Inspected")
    check("it lists the instruments by kind", page.locator("#partList li").all_inner_texts() == ["Piano"] and page.locator("#partList li .kind svg").count() == 1)
    select_notes(page, 0)
    check("a selected note is named as it's drawn, with its length, voice and hand", (page.inner_text("#propKind"), page.inner_text("#propWhat")) == ("C5", "Quarter · voice 1 · Piano, right hand"), (page.inner_text("#propKind"), page.inner_text("#propWhat")))
    check("its length shows in the note input bar", page.get_attribute('#lengths [data-type="quarter"]', "aria-pressed") == "true" and page.locator('#lengths [aria-pressed="true"]').count() == 1)
    check("and the inspector doesn't repeat the bar's duration, accidental and voice", page.locator("#lengthRow, #accidentalRow, #voiceRow").count() == 0)
    page.click('#noteBar [data-action="sharp"]')
    settle(page)
    check("an accidental from the bar changes its name in the inspector", page.inner_text("#propKind") == "C♯5", page.inner_text("#propKind"))
    check("and is shown pressed in the bar", page.get_attribute('#noteBar [data-action="sharp"]', "aria-pressed") == "true")
    page.click('#lengths [data-type="half"]')
    settle(page)
    check("and a length its length", read_notes(base, score_id)[0][3] == "half" and page.inner_text("#propWhat").startswith("Half"), page.inner_text("#propWhat"))
    check("which the bar shows", page.get_attribute('#lengths [data-type="half"]', "aria-pressed") == "true")
    check("the pianist's tools come before the pitch buttons", page.evaluate("() => $('propInstrument').compareDocumentPosition($('pitchRow')) & Node.DOCUMENT_POSITION_FOLLOWING") > 0)
    check("the measure's facts are beside it", page.inner_text("#propMeasureName") == "Measure 1" and "4/4" in page.inner_text('#measureGroups .group[data-group="times"] .current'))
    choose(page, "key:2")
    settle(page)
    check("and a key chosen there is shown there", "D major" in page.inner_text('#measureGroups .group[data-group="keys"] .current'), page.inner_text('#measureGroups .group[data-group="keys"] .current'))
    head = page.locator('#noteGroups .group[data-group="dynamics"] .groupHead')
    was = head.get_attribute("aria-expanded")
    head.click()
    check("a group of marks opens and closes", head.get_attribute("aria-expanded") != was)
    if head.get_attribute("aria-expanded") == "false":
        head.click()
    check("a pianist's note has the pedal beside it", page.is_visible('#propInstrument [data-instrument-cell="line:pedal-pedstar"]') and "pianist" in page.inner_text("#propInstrumentName"))
    page.click('#propInstrument [data-instrument-cell="line:pedal-pedstar"]')
    settle(page)
    check("which puts a pedal down", any(mark["kind"] == "pedal" for mark in json.loads(fetch_text(base, f"/api/scores/{score_id}"))["marks"]))
    lower = page.evaluate("""() => document.querySelector("#pages g.measure").querySelectorAll("g.staff")[1].querySelector("g.mRest, g.rest").id""")
    click_on(page, page.locator(f"[id='{lower}']"))
    settle(page)
    check("a rest on the lower staff is the left hand's", page.inner_text("#propKind") == "Rest" and page.inner_text("#propWhat").endswith("Piano, left hand"), page.inner_text("#propWhat"))
    page.click('#inspectorTabs [data-pane="score"]')
    check("the score is a tab away while a note is selected", page.is_visible("#propScore") and page.evaluate("() => selected") == lower)
    page.click('#inspectorTabs [data-pane="selection"]')
    if shots:
        page.screenshot(path=str(shots / "inspector.png"))
    page.keyboard.press("F7")
    check("F7 shows the score", page.is_visible("#propScore"))
    page.keyboard.press("F8")
    check("F8 goes back to the selection", page.is_visible("#propNote"))
    page.keyboard.press("F8")
    check("and again puts the inspector away", page.is_hidden("#inspector"))
    page.keyboard.press("F8")
    check("and back", page.is_visible("#propNote"))
    page.keyboard.press("Escape")


def instrument_box(page) -> dict:
    """What the inspector's box for the instrument shows: its rows and the cells in them, by name."""
    return page.evaluate("""() => {
        const shown = element => element && !element.hidden && element.closest('[hidden]') === null && getComputedStyle(element).display !== 'none';
        const cells = holder => [...holder.querySelectorAll('button[data-cell], button[data-instrument-cell]')].filter(shown).map(button => button.dataset.cell ?? button.dataset.instrumentCell);
        return {
            top: cells($('instrumentCells')),
            rows: Object.fromEntries([...document.querySelectorAll('#instrumentSlots .slot')].filter(shown).map(row => [row.dataset.row || row.id || row.querySelector('.label').textContent, cells(row)])),
        };
    }""")


def test_a_rest_in_the_instrument_box(page, base: str, created: list[str]) -> None:
    """A rest's box for the instrument has only what goes on a rest, as the server takes it."""
    open_blank(page, base, created, staff="piano")
    page.keyboard.press("Escape")
    settle(page)
    click_on(page, page.locator("#pages g.mRest").first)
    if not page.is_visible("#inspector"):
        page.click("#inspectorToggle")
    box = instrument_box(page)
    check("a pianist's rest keeps the pedal and octave lines, without the arpeggio, fingers or hands", box["top"] == ["line:pedal-pedstar", "line:pedal-line", "line:8va", "line:8vb"] and box["rows"] == {}, box)
    page.keyboard.press("Escape")
    page.keyboard.press("n")
    page.keyboard.press("c")
    settle(page)
    page.keyboard.press("Escape")
    settle(page)
    box = instrument_box(page)
    check("while a note has them all", "mark:arpeggio" in box["top"] and set(box["rows"]) == {"Fingers", "Hand"}, box)
    page.keyboard.press("Escape")

    open_blank(page, base, created, staff="violin")
    page.keyboard.press("Escape")
    settle(page)
    click_on(page, page.locator("#pages g.mRest").first)
    box = instrument_box(page)
    check("a violinist's rest has sul, positions, pizz. and arco, but no bowings, fingers or strings", box["top"] == [] and set(box["rows"]) == {"Sul", "Position", "Bow"} and box["rows"]["Bow"] == ["pizzicato:on", "pizzicato:off"], box)
    page.keyboard.press("Escape")

    open_blank(page, base, created, staff="guitar-tab")
    page.keyboard.press("Escape")
    settle(page)
    click_on(page, page.locator("#pages g.staff").first.locator("g.mRest").first)
    box = instrument_box(page)
    check("and a guitarist's the lines and what's shown, without the techniques or strings", box["top"] == [] and set(box["rows"]) == {"Lines", "Show"}, box)
    page.keyboard.press("Escape")


def bar_selected(page) -> int:
    """Which bar is selected, or has the cursor while writing, counted from 0."""
    return page.evaluate("() => measureIndexOf(document.getElementById(editor.on ? plainId(editor.cursor) : range?.first ?? selected))")


def test_go_to_bar(page, base: str, shots: Path | None, created: list[str]) -> None:
    """There was no way to a bar by its number, for when practice says "bar 32 again", but to scroll and look."""
    open_blank(page, base, created, bars=12)
    page.select_option("#pickupChoice", "4")  # Bars are then numbered from 0, as the page numbers them.
    settle(page)
    page.keyboard.press("Escape")
    settle(page)
    page.keyboard.press("Control+g")
    check("Ctrl+G opens the command palette with bar typed", page.is_visible("#commandDialog") and page.input_value("#commandInput") == "bar ", page.input_value("#commandInput"))
    page.keyboard.type("9")
    first = page.locator("#commandList li").first
    check("a number typed after it offers to go to that bar", first.locator(".what").inner_text() == "Go to bar 9" and first.get_attribute("aria-disabled") == "false", first.inner_text())
    if shots:
        page.screenshot(path=str(shots / "go_to_bar.png"))
    page.keyboard.press("Enter")
    settle(page)
    check("Enter selects that bar, as the page numbers it after a pickup", page.is_hidden("#commandDialog") and bar_selected(page) == 9 and page.inner_text("#propMeasureName") == "Measure 9", (bar_selected(page), page.inner_text("#propMeasureName")))
    box = page.evaluate("() => { const box = document.querySelectorAll('#pages g.measure')[9].getBoundingClientRect(), room = $('desk').getBoundingClientRect(); return box.top >= room.top && box.bottom <= room.bottom; }")
    check("and it's in sight", box)
    command(page, "bar 0")
    settle(page)
    check("bar 0 is the pickup", bar_selected(page) == 0)
    page.keyboard.press("Control+Shift+P")
    page.fill("#commandInput", "bar 40")
    first = page.locator("#commandList li").first
    check("a bar the score doesn't have can't be gone to", first.locator(".what").inner_text() == "Go to bar 40" and first.get_attribute("aria-disabled") == "true", first.inner_text())
    page.keyboard.press("Enter")
    check("so Enter leaves the palette open", page.is_visible("#commandDialog"))
    page.fill("#commandInput", "m4")
    page.keyboard.press("Enter")
    settle(page)
    check("m4 goes to bar 4 too", bar_selected(page) == 4)
    page.keyboard.press("Escape")
    settle(page)
    page.keyboard.press("Alt+r")
    settle(page)
    page.keyboard.press("Control+g")
    page.keyboard.type("11")
    page.keyboard.press("Enter")
    settle(page)
    check("in Read, Ctrl+G goes there too", page.evaluate("() => currentMode()") == "read" and bar_selected(page) == 11)
    page.keyboard.press("Alt+w")
    settle(page)
    page.keyboard.press("n")
    settle(page)
    command(page, "go to bar")
    check("Edit ▸ Go to bar… opens it with bar typed", page.is_visible("#commandDialog") and page.input_value("#commandInput") == "bar ", page.input_value("#commandInput"))
    page.keyboard.type("3")
    page.keyboard.press("Enter")
    settle(page)
    check("and while writing it moves the cursor to that bar's start", page.evaluate("() => editor.on") and bar_selected(page) == 3, (page.evaluate("() => [editor.on, editor.cursor]"), bar_selected(page)))
    page.keyboard.press("Escape")
    settle(page)


def change_to(page, card: str | None = None, name: str | None = None) -> None:
    """Change the instrument being worked with through the inspector's Change, to a card's or a name."""
    score_pane(page)
    page.click("#partChange")
    if card:
        page.click(f'#changeQuick [data-quick="{card}"]')
    if name is not None:
        page.fill("#changeName", name)
    page.click("#changeOk")
    settle(page)


def test_change_instrument(page, base: str, shots: Path | None, created: list[str]) -> None:
    """A read sheet's "Instrument 1" stayed on a keyboard's sound for good: no part could be swapped for another instrument, or named."""
    score_id = open_blank(page, base, created, bars=4)
    page.keyboard.press("5")
    page.keyboard.type("cdef", delay=0)
    settle(page)
    page.keyboard.press("Escape")
    settle(page)
    page.keyboard.press("Escape")
    settle(page)
    written = pitched(read_notes(base, score_id))
    score_pane(page)
    page.click("#partChange")
    check("Change opens on the part, with its name", page.is_visible("#changeDialog") and page.input_value("#changeName") == "Music" and page.inner_text("#changeTitle") == "Change Music", page.inner_text("#changeTitle"))
    check("a plain staff is none of the instruments, and there's nothing to change yet", page.locator('#changeQuick [aria-pressed="true"]').count() == 0 and page.is_disabled("#changeOk"))
    page.click('#changeQuick [data-quick="violin"]')
    check("a card chosen is pressed, and the name follows it", page.get_attribute('#changeQuick [data-quick="violin"]', "aria-pressed") == "true" and page.input_value("#changeName") == "Violin" and page.is_enabled("#changeOk"))
    if shots:
        page.screenshot(path=str(shots / "change_instrument.png"))
    page.click("#changeOk")
    settle(page)
    check("the part is a violin, with its fingerboard", page.locator("#partList li").all_inner_texts() == ["Violin"] and page.evaluate("() => [kindOfPart(0), instrumentLabel()]") == ["violin", "Fingerboard"], page.evaluate("() => [score.parts, kindOfPart(0)]"))
    check("and keeps its notes", pitched(read_notes(base, score_id)) == written, pitched(read_notes(base, score_id)))
    check("which the panel below is named for", page.inner_text('#dockTabs [data-dock="instrument"]') == "Fingerboard", page.inner_text('#dockTabs [data-dock="instrument"]'))
    change_to(page, name="Solo")
    check("a name typed names it", page.locator("#partList li").all_inner_texts() == ["Solo"] and page.inner_text("#partName") == "Solo", page.locator("#partList li").all_inner_texts())
    check("and a violin named so is still a violin, by its sound", page.evaluate("() => [kindOfPart(0), playerOf(0)]") == ["violin", "violinist"], page.evaluate("() => [kindOfPart(0), playerOf(0)]"))
    page.click("#partChange")
    check("opened again, its own card is pressed and its name kept", page.get_attribute('#changeQuick [data-quick="violin"]', "aria-pressed") == "true" and page.input_value("#changeName") == "Solo" and page.is_disabled("#changeOk"))
    page.click('#changeQuick [data-quick="cello"]')
    page.keyboard.press("Escape")
    settle(page)
    check("Escape changes nothing", page.evaluate("() => [score.parts, score.sounds]") == [["Solo"], ["strings.violin"]])
    page.keyboard.press("Control+z")
    settle(page)
    check("one undo takes a change back", page.evaluate("() => score.parts") == ["Violin"])
    change_to(page, card="piano")
    check("a piano gets a left hand, which practice offers", page.evaluate("() => [score.partStaves, practiceChoices().map(([key]) => key)]") == [[2], ["part:0", "staff:0:1", "staff:0:2"]], page.evaluate("() => [score.partStaves, practiceChoices()]"))
    page.evaluate("() => { practice.waitFor = 'staff:0:2'; drawPracticeChoices(); }")
    change_to(page, card="guitar-tab")
    check("a guitar gets its tablature, its notes down an octave with its clef", page.evaluate("() => [score.parts, score.fretted[0]?.tab, score.partStaves]") == [["Guitar"], True, [2]] and pitched(read_notes(base, score_id))[:4] == [f"{name[0]}{int(name[1:]) - 1}" for name in written], (page.evaluate("() => [score.parts, score.partStaves]"), pitched(read_notes(base, score_id))))
    check("and practice no longer waits for a left hand it hasn't got", page.evaluate("() => practice.waitFor") == "off", page.evaluate("() => practice.waitFor"))
    score_pane(page)
    page.click("#partChange")
    check("a guitar with tablature is the card with it", page.get_attribute('#changeQuick [data-quick="guitar-tab"]', "aria-pressed") == "true")
    page.click("#changeMore")
    page.fill("#changeChooser input", "double")
    page.click('#changeChooser [data-instrument="double-bass"]')
    check("every other instrument is under More", page.input_value("#changeName") == "Double Bass" and page.locator('#changeQuick [aria-pressed="true"]').count() == 0)
    if shots:
        page.screenshot(path=str(shots / "change_instrument_more.png"))
    page.click("#changeOk")
    settle(page)
    check("which it becomes", page.evaluate("() => [score.parts, score.fretted[0], kindOfPart(0), playerOf(0)]") == [["Double Bass"], None, "violin", "double bassist"], page.evaluate("() => [score.parts, kindOfPart(0)]"))
    command(page, "change instrument")
    check("the palette has it too", page.is_visible("#changeDialog") and page.is_visible("#changeChooser"))
    page.keyboard.press("Escape")
    settle(page)


def test_command_palette(page, base: str, created: list[str]) -> None:
    score_id = written_melody(page, base, created, tune="cdef")
    page.keyboard.press("Escape")
    settle(page)
    page.keyboard.press("Control+Shift+P")
    check("Ctrl+Shift+P opens the command palette", page.is_visible("#commandDialog") and page.evaluate("() => document.activeElement.id") == "commandInput")
    count = page.evaluate("() => commands.list.length")
    leaves = page.evaluate("() => flatten(menuList(), [], []).length")
    check("it has every menu item, and every cell, note action and mode", count > leaves + 150, (count, leaves))
    page.fill("#commandInput", "staccato")
    first = page.locator("#commandList li").first
    check("typing finds a command, with its key", first.locator(".what").inner_text() == "Staccato" and first.locator("kbd").count() >= 2, first.inner_text())
    check("and it can't run with nothing to put it on", first.get_attribute("aria-disabled") == "true")
    page.keyboard.press("Enter")
    check("so Enter leaves it open", page.is_visible("#commandDialog"))
    page.keyboard.press("Escape")
    check("Esc closes it", page.is_hidden("#commandDialog"))
    select_notes(page, 1)
    command(page, "staccato")
    settle(page)
    check("a found command runs on the selection", len(notes_with(saved_score(base, score_id), "notations/articulations/staccato")) == 1)
    page.keyboard.press("/")
    settle(page)
    check("/ on a selected note still adds a grace note", any(note.find("grace") is not None for note in saved_score(base, score_id).iter("note")) and page.is_hidden("#commandDialog"))
    page.keyboard.press("Escape")
    settle(page)
    page.keyboard.press("Escape")
    page.keyboard.press("/")
    check("with nothing chosen / opens the palette", page.is_visible("#commandDialog"))
    page.fill("#commandInput", "prac mode")
    page.keyboard.press("ArrowDown")
    page.keyboard.press("ArrowUp")
    page.keyboard.press("Enter")
    check("words typed in part find a mode, which runs", page.get_attribute("body", "data-mode") == "practice")
    command(page, "write mode")
    command(page, "key d major")
    settle(page)
    check("and a key from the start of the score", saved_score(base, score_id).find(".//fifths").text == "2")
    page.click("#commandOpen")
    page.fill("#commandInput", "zzqx")
    check("the button opens it too, and nothing matching says so", page.inner_text("#commandList") == "Nothing goes by that name.")
    page.keyboard.press("Escape")


def test_dynamics_found_by_name(page, base: str, created: list[str]) -> None:
    """The command palette finds a dynamic by its word, as a musician says it, not only by its letters."""
    score_id = written_melody(page, base, created, tune="cdef")
    select_notes(page, 0)
    page.keyboard.press("Control+Shift+P")
    page.fill("#commandInput", "forte")
    first = page.locator("#commandList li").first.inner_text()
    check("forte finds the dynamic f first", first.startswith("f,") and "forte" in first, first)
    page.keyboard.press("Enter")
    settle(page)
    select_notes(page, 2)
    command(page, "mezzo forte")
    settle(page)
    marks = [next(iter(found)).tag for found in saved_score(base, score_id).iter("dynamics")]
    check("and mezzo forte finds mf, each put on the note chosen", marks == ["f", "mf"], marks)
    page.keyboard.press("Control+Shift+P")
    page.fill("#commandInput", "mf")
    first = page.locator("#commandList li").first.inner_text()
    check("the letters still find it first", first.startswith("mf,"), first)
    page.keyboard.press("Escape")


def neck_spots(page, holder: str, kind: str) -> list[list[int]]:
    return page.evaluate("([holder, kind]) => [...document.querySelectorAll(`#${holder} .spot.${kind}`)].map(spot => [Number(spot.dataset.string), Number(spot.dataset.stop)])", [holder, kind])


def test_fretboard(page, base: str, shots: Path | None, created: list[str]) -> None:
    page.goto(base)
    new_score(page, "guitar", bars=2)
    score_id = page.evaluate("() => scoreId")
    created.append(score_id)
    page.wait_for_function("() => playState.data !== null")
    show_instrument(page)
    check("a guitar's part has a fretboard", page.is_visible("#fretboardPanel") and page.inner_text('#dockTabs [aria-selected="true"]') == "Fretboard" and page.inner_text("#partName") == "Guitar")
    check("six strings in standard tuning, open to the 19th fret", page.locator("#fretboard .stringName").all_inner_texts() == list("EBGDAE") and page.locator("#fretboard .spot").count() == 6 * 20)
    page.keyboard.press("5")
    page.locator('#fretboard .spot[data-string="6"][data-stop="3"]').click()
    settle(page)
    page.keyboard.down("Shift")
    page.locator('#fretboard .spot[data-string="4"][data-stop="0"]').click()
    page.keyboard.up("Shift")
    settle(page)
    page.locator('#fretboard .spot[data-string="1"][data-stop="12"]').click()
    settle(page)
    notes = [(note.findtext("pitch/step"), note.findtext("pitch/octave"), note.find("chord") is not None) for note in saved_score(base, score_id).iter("note") if note.find("pitch") is not None]
    check("a fret writes the note it sounds, and Shift adds a string to the chord", notes == [("G", "2", False), ("D", "3", True), ("E", "5", False)], notes)
    page.keyboard.press("Escape")
    settle(page)
    page.wait_for_function("() => Object.values(playState.data?.events ?? {}).some(event => event[3] === 43)")
    select_notes(page, 0)
    check("a selected note lights where it's played", sorted(neck_spots(page, "fretboard", "chosen")) in ([[6, 3]], [[4, 0], [6, 3]]), neck_spots(page, "fretboard", "chosen"))
    select_notes(page, 2)
    check("in the lowest place it fits", neck_spots(page, "fretboard", "chosen") == [[1, 12]], neck_spots(page, "fretboard", "chosen"))
    page.keyboard.press("Escape")
    page.click("#rewind")
    page.click("#play")
    page.wait_for_selector("#fretboard .spot.sounding", timeout=4000)
    check("frets light as their notes sound", len(neck_spots(page, "fretboard", "sounding")) >= 1)
    if shots:
        page.screenshot(path=str(shots / "fretboard.png"))
    page.click("#play")
    check("and go out when it stops", neck_spots(page, "fretboard", "sounding") == [])


def test_fingerboard_and_switcher(page, base: str, shots: Path | None, created: list[str]) -> None:
    page.goto(base)
    page.click("#blankOpen")
    page.click('#quickStart [data-quick="piano"] .add')
    page.click('#quickStart [data-quick="violin"] .add')
    page.click("#blankNext")
    page.fill("#blankBars", "2")
    page.click("#blankDone")
    page.wait_for_selector("#pages svg")
    score_id = page.evaluate("() => scoreId")
    created.append(score_id)
    page.keyboard.press("Escape")
    settle(page)
    show_instrument(page)
    check("the switcher shows the first instrument", page.inner_text("#partName") == "Piano" and page.is_visible("#pianoPanel"))
    page.click("#partSwitch")
    offered = page.locator(".menu button span:first-child").all_inner_texts()
    check("and offers each one by its kind", offered[:2] == ["Piano · keyboard", "Violin · fingerboard"], offered)
    page.locator('.menu button:has(span:text-is("Violin · fingerboard"))').click()
    check("choosing the violin brings its fingerboard", page.is_visible("#fingerboardPanel") and page.is_hidden("#pianoPanel") and page.inner_text("#partName") == "Violin")
    check("four strings tuned in fifths, with the positions marked", page.locator("#fingerboard .stringName").all_inner_texts() == list("EADG") and page.locator("#fingerboard .number").all_inner_texts() == ["1st", "2nd", "3rd", "4th", "5th", "6th", "7th", "8th", "9th", "10th", "11th", "12th"])
    violin = page.evaluate("() => document.querySelector('#pages g.measure').querySelectorAll(':scope > g.staff')[2].querySelector('g.mRest, g.rest').id")
    click_on(page, page.locator(f"[id='{violin}']"))
    settle(page)
    page.keyboard.press("n")
    settle(page)
    page.keyboard.press("6")
    page.locator('#fingerboard .spot[data-string="2"][data-stop="2"]').click()
    settle(page)
    violin_notes = [(note.findtext("pitch/step"), note.findtext("pitch/octave")) for note in saved_score(base, score_id).findall("part")[1].iter("note") if note.find("pitch") is not None]
    check("a place on a string writes that note in the violin's part", violin_notes == [("B", "4")], violin_notes)
    page.keyboard.press("Escape")
    settle(page)
    page.wait_for_function("() => Object.values(playState.data?.events ?? {}).some(event => event[3] === 71)")
    select_notes(page, 0)
    spots = page.evaluate("() => [...document.querySelectorAll('#fingerboard .spot.chosen')].map(spot => [spot.dataset.string, spot.dataset.stop, spot.dataset.show])")
    check("a selected note lights its place, with its first-position finger", spots == [["2", "2", "1"]], spots)
    check("and has the violinist's bowing beside it in the inspector", "violinist" in page.inner_text("#propInstrumentName") and page.is_visible('#propInstrument [data-instrument-cell="mark:downbow"]') and page.is_visible('#propInstrument [data-instrument-cell="mark:upbow"]'))
    page.click('#propInstrument [data-instrument-cell="mark:upbow"]')
    settle(page)
    check("which marks the note", len(notes_with(saved_score(base, score_id), "notations/technical/up-bow")) == 1)
    if shots:
        page.screenshot(path=str(shots / "fingerboard.png"))
    piano = page.evaluate("() => document.querySelector('#pages g.measure').querySelector('g.staff g.mRest, g.staff g.rest').id")
    click_on(page, page.locator(f"[id='{piano}']"))
    settle(page)
    check("selecting the piano's music switches back to its keyboard", page.inner_text("#partName") == "Piano" and page.is_visible("#pianoPanel"))
    page.keyboard.press("Escape")


def test_letters_for_a_bowed_string_stay_in_its_range(page, base: str, created: list[str]) -> None:
    """A letter typed for a violin takes the octave it plays, not the nearest one below its G string."""
    score_id = open_blank(page, base, created, bars=2, staff="violin")
    page.keyboard.type("gdae", delay=0)
    settle(page)
    written = pitched(read_notes(base, score_id))
    check("G, D, A, E typed down from G4 for a violin end on E4, as E3 is below its lowest string", written == ["G4", "D4", "A3", "E4"], written)
    page.keyboard.press("Escape")


def test_a_bowed_strings_notes_out_of_range_are_listed(page, base: str, created: list[str]) -> None:
    """A violin's note below its G string or above the top of its range is listed, as a guitar's unplayable notes are."""
    score_id = open_blank(page, base, created, bars=2, staff="violin")
    rest = page.evaluate("() => plainId(editor.cursor)")
    click_staff(page, rest, 15)
    written = pitched(read_notes(base, score_id))
    check("a click three ledger lines under a violin's staff writes E3", written == ["E3"], written)
    chip = page.locator("#barChecks [data-range-problem]")
    check("and it's listed as below the violin's lowest string", page.is_visible("#barChecks") and chip.count() == 1 and chip.inner_text() == "Bar 1: E3 is below the violin's lowest string, G3.", chip.all_inner_texts())
    page.evaluate("() => enqueue(() => send(`notes/${plainId(editor.cursor)}`, { action: 'write', type: 'quarter', dots: 0, midi: 107 }))")
    settle(page)
    texts = page.locator("#barChecks [data-range-problem]").all_inner_texts()
    check("so is a MIDI key above the top of its range", texts == ["Bar 1: E3 is below the violin's lowest string, G3.", "Bar 1: B7 is above the top of the violin's range, A7."], texts)
    page.keyboard.press("Escape")
    settle(page)
    first = page.locator("#barChecks [data-range-problem]").first
    first.click()
    settle(page)
    check("and a click on one selects the note", page.evaluate("() => selected") == first.get_attribute("data-range-problem"))
    page.keyboard.press("ArrowUp")
    settle(page)
    for _ in range(2):
        page.keyboard.press("ArrowUp")
        settle(page)
    texts = page.locator("#barChecks [data-range-problem]").all_inner_texts()
    check("put right, up to G3, it's no longer listed", texts == ["Bar 1: B7 is above the top of the violin's range, A7."], texts)
    page.keyboard.press("Escape")


def test_cello_and_double_bass_fingerboards(page, base: str, shots: Path | None, created: list[str]) -> None:
    """A cello and a double bass get fingerboards of their own, with their strings, positions and fingers."""
    for instrument, strings, stop, finger, player, positions in [
        ("cello", list("ADGC"), 4, "3", "cellist", {"3": "2nd", "5": "3rd", "7": "4th", "8": "5th"}),
        ("double-bass", list("GDAE"), 4, "4", "double bassist", {"3": "2nd", "5": "3rd", "7": "4th", "8": "5th"}),
    ]:
        score_id = open_blank(page, base, created, bars=1, staff=instrument)
        show_instrument(page)
        check(f"a {instrument.replace('-', ' ')} has a fingerboard of its strings", page.is_visible("#fingerboardPanel") and page.locator("#fingerboard .stringName").all_inner_texts() == strings, page.locator("#fingerboard .stringName").all_inner_texts())
        marked = page.evaluate("() => Object.fromEntries([...document.querySelectorAll('#fingerboard .number')].map(number => [getComputedStyle(number).gridColumnStart - 2, number.textContent]))")
        check("with its own positions marked", all(marked.get(at) == name for at, name in positions.items()), marked)
        page.locator(f'#fingerboard .spot[data-string="1"][data-stop="{stop}"]').click()
        settle(page)
        page.keyboard.press("Escape")
        settle(page)
        note = own_notes(saved_score(base, score_id))[0].get("id")
        page.wait_for_function("id => playState.data?.events?.[id]", arg=note)
        click_on(page, page.locator(f"[id='{note}']"))
        settle(page)
        lit = page.evaluate("() => [...document.querySelectorAll('#fingerboard .spot.chosen')].map(spot => [spot.dataset.string, spot.dataset.stop, spot.dataset.show])")
        check(f"its note is lit where it was played, with the {player}'s finger", lit == [["1", str(stop), finger]], lit)
        check(f"and the inspector is for the {player}", page.inner_text("#propInstrumentName").strip() == f"For the {player}", page.inner_text("#propInstrumentName"))
        if shots and instrument == "cello":
            page.screenshot(path=str(shots / "cello-fingerboard.png"))
        page.keyboard.press("Escape")


def score_data(base: str, score_id: str) -> dict:
    return json.loads(fetch_text(base, f"/api/scores/{score_id}"))


def test_new_scores_for_players(page, base: str, shots: Path | None, created: list[str]) -> None:
    """Guitarists and bassists get tablature from New score, one click away, and from the instrument choosers."""
    page.goto(base)
    page.click("#blankOpen")
    page.wait_for_selector("#newDialog[open]")
    offered = page.locator("#quickStart .quick .name").all_inner_texts()
    check("New score offers the players' instruments first, as cards", offered == ["Piano", "Guitar", "Violin", "Bass guitar", "Cello", "Viola", "Ukulele", "Voice"], offered)
    check("with the full list of instruments behind More instruments", page.is_hidden("#newChooser") and page.is_visible("#newMore") and page.is_hidden("#blankDone"))
    if shots:
        page.screenshot(path=str(shots / "new-score.png"))
    page.click('#quickStart [data-quick="guitar-tab"] .start')
    page.wait_for_selector("#pages svg")
    score_id = page.evaluate("() => scoreId")
    created.append(score_id)
    data = score_data(base, score_id)
    check("one click on Guitar + tablature starts a guitar score with its TAB staff", data["parts"] == ["Guitar"] and data["partStaves"] == [2] and data["fretted"][0]["tab"] is True, (data["parts"], data["partStaves"]))
    check("ready to write in", page.evaluate("() => editor.on") and page.is_hidden("#newDialog"))
    check("and its staff and tablature are drawn", page.locator("#pages g.measure").first.locator(":scope > g.staff").count() == 2)
    page.keyboard.press("Escape")
    menu(page, "File", "New…")
    more_instruments(page)
    page.fill("#newChooser input", "tablature")
    found = page.locator('#newChooser [data-list="instruments"] li span').all_inner_texts()
    check("searching for tablature finds a guitar and bass with it", {"Guitar + tablature", "Acoustic Guitar + tablature", "Electric Guitar + tablature", "Bass Guitar + tablature"} <= set(found), found)
    page.click('#newChooser [data-instrument="bass-guitar-tab"] button')
    page.click("#blankNext")
    page.fill("#blankBars", "2")
    page.click("#blankDone")
    page.wait_for_function("id => scoreId !== id", arg=score_id)
    page.wait_for_selector("#pages svg")
    bass_id = page.evaluate("() => scoreId")
    created.append(bass_id)
    bass = score_data(base, bass_id)
    check("a bass with tablature can be chosen from the list too", bass["fretted"][0] is not None and bass["fretted"][0]["strings"] == ["E1", "A1", "D2", "G2"] and bass["fretted"][0]["tab"], bass["fretted"])
    page.keyboard.press("Escape")
    page.keyboard.press("i")
    page.fill("#partChooser input", "tablature")
    page.click('#partChooser [data-instrument="guitar-tab"] button')
    page.click("#partOk")
    settle(page)
    both = score_data(base, bass_id)
    check("and a guitar with tablature can be added to a score", both["parts"] == ["Bass Guitar", "Guitar"] and both["fretted"][1]["tab"] is True and both["partStaves"] == [2, 2], (both["parts"], both["partStaves"]))


def own_notes(root: ET.Element, part: int = 0, staff: str = "1") -> list[ET.Element]:
    """A part's notes with a pitch on one of its staves, in order: the standard staff of a guitar, not its tablature."""
    return [note for note in root.findall("part")[part].iter("note") if note.find("pitch") is not None and (note.findtext("staff") or "1") == staff]


def string_and_fret(root: ET.Element, note_id: str) -> tuple:
    copy = next((note for note in root.iter("note") if note.get("id") == f"{note_id}-tab"), None)
    return (copy.findtext("notations/technical/string"), copy.findtext("notations/technical/fret")) if copy is not None else None


def spots(page, holder: str, kind: str) -> list[list[int]]:
    return page.evaluate("([holder, kind]) => [...document.querySelectorAll(`#${holder} .spot.${kind}`)].map(spot => [Number(spot.dataset.string), Number(spot.dataset.stop)])", [holder, kind])


def slot_cell(page, cell: str):
    return page.locator(f'#instrumentSlots [data-cell="{cell}"]')


def test_guitar_notation(page, base: str, shots: Path | None, created: list[str]) -> None:
    """A guitarist's score: letters in the guitar's range, strings from the fretboard and the inspector, techniques, tuning and capo."""
    score_id = open_blank(page, base, created, bars=3, staff="guitar-tab")
    page.keyboard.press("5")
    page.keyboard.type("egc", delay=0)
    settle(page)
    played = [f"{note.findtext('pitch/step')}{note.findtext('pitch/octave')}" for note in own_notes(saved_score(base, score_id))]
    check("letters typed for a guitar land where it plays, from the middle of its staff", played == ["E4", "G4", "C5"], played)
    show_instrument(page)
    page.locator('#fretboard .spot[data-string="4"][data-stop="7"]').click()
    settle(page)
    page.keyboard.down("Shift")
    page.locator('#fretboard .spot[data-string="2"][data-stop="1"]').click()
    page.keyboard.up("Shift")
    settle(page)
    root = saved_score(base, score_id)
    notes = own_notes(root)
    check("a fret clicked while writing writes its note on that string", [string_and_fret(root, note.get("id")) for note in notes[3:5]] == [("4", "7"), ("2", "1")], [string_and_fret(root, note.get("id")) for note in notes[3:5]])
    page.keyboard.press("Escape")
    settle(page)
    page.wait_for_function("() => Object.keys(playState.data?.events ?? {}).length >= 5")
    a3 = notes[3].get("id")
    click_on(page, page.locator(f"[id='{a3}']"))
    settle(page)
    check("the fretboard shows a note where the tablature has it", spots(page, "fretboard", "chosen") == [[4, 7]], spots(page, "fretboard", "chosen"))
    check("and the inspector says its string and fret", page.inner_text("#stringInfo") == "String 4, fret 7" and page.get_attribute('#stringButtons [data-string="4"]', "aria-pressed") == "true", page.inner_text("#stringInfo"))
    page.click('#stringButtons [data-string="3"]')
    settle(page)
    check("another string can be chosen for it", string_and_fret(saved_score(base, score_id), a3) == ("3", "2") and spots(page, "fretboard", "chosen") == [[3, 2]])
    page.click('#stringButtons [data-string="1"]')
    settle(page)
    check("a string that can't play it says why", "String 1 can't play A3" in page.inner_text("#message") and page.locator('#stringButtons [data-string="1"].cannot').count() == 1, page.inner_text("#message"))
    press(page, "Control+z")
    check("and undo puts it back on its first string", string_and_fret(saved_score(base, score_id), a3) == ("4", "7"))
    if shots:
        page.screenshot(path=str(shots / "guitar-strings.png"))

    # Every technique the inspector offers beside a guitar's note: it's written, drawn, and undone.
    techniques = [
        ("join:hammerOn", 0, 1, "notations/technical/hammer-on", "#pages g.xrn-joined"),
        ("join:pullOff", 1, 2, "notations/technical/pull-off", "#pages g.xrn-joined"),
        ("join:slide", 0, 1, "notations/slide", "#pages g.slide, #pages g.gliss"),
        ("bend:full", 1, None, "notations/technical/bend", "#pages g.xrn-bend"),
        ("vibrato", 2, None, "notations/ornaments/wavy-line", "#pages g.trill, #pages g.vibrato, #pages g.ornam"),
        ("line:palmMute", 0, 2, None, "#pages g.dir"),
        ("line:letRing", 0, 2, None, "#pages g.dir"),
        ("harmonic:natural", 0, None, "notations/technical/harmonic", "#pages g.harm-circle, #pages g.artic, #pages g.fing"),
        ("harmonic:artificial", 0, None, "notations/technical/harmonic/artificial", "#pages text"),
        ("deadNote", 1, None, "notehead", "#pages g.note"),
        ("pluck:i", 2, None, "notations/technical/pluck", "#pages g.fing[data-mark]"),
        ("finger:2", 2, None, "notations/technical/fingering", "#pages g.fing[data-mark]"),
        ("string:3", 1, None, "notations/technical/string", "#pages g.fing[data-mark]"),
    ]
    for cell, first, last, saved_at, drawn in techniques:
        select_notes(page, first, last)
        before = page.locator(drawn).count()
        words_before = page.inner_text("#pages")
        slot_cell(page, cell).click()
        settle(page)
        root = saved_score(base, score_id)
        if saved_at:
            written = len([note for note in own_notes(root) if note.find(saved_at) is not None and (saved_at != "notehead" or note.findtext("notehead") == "x")])
        else:
            written = sum(1 for words in root.iter("words") if words.text in ("P.M.", "let ring"))
        shown = page.locator(drawn).count() > before or page.inner_text("#pages") != words_before
        press(page, "Control+z")
        root = saved_score(base, score_id)
        gone = (len([note for note in own_notes(root) if note.find(saved_at) is not None and (saved_at != "notehead" or note.findtext("notehead") == "x")]) if saved_at else sum(1 for words in root.iter("words") if words.text in ("P.M.", "let ring"))) == 0
        check(f"{cell} beside a guitar's note is written, shown and undone", written >= 1 and shown and gone, (written, shown, gone))
    select_notes(page, 1)
    slot_cell(page, "bend:half").click()
    settle(page)
    check("a bend's button is pressed while the note has it", slot_cell(page, "bend:half").get_attribute("aria-pressed") == "true" and slot_cell(page, "bend:full").get_attribute("aria-pressed") == "false")
    page.keyboard.press("Escape")
    settle(page)
    bend = page.locator("#pages g.xrn-bend").first
    bend.evaluate("element => element.scrollIntoView({ block: 'center' })")
    box = bend.bounding_box()
    page.mouse.click(box["x"] + box["width"] / 2, box["y"] + 2)
    settle(page)
    check("a bend on the page can be selected", page.inner_text("#propMarkKind") == "Bend" and page.is_visible("#markEdit"), page.inner_text("#toolLabel"))
    page.keyboard.press("F2")
    page.fill("#chordInput", "1½")
    page.keyboard.press("Enter")
    settle(page)
    check("and retyped", [bend.findtext("bend-alter") for bend in saved_score(base, score_id).iter("bend")] == ["3"])
    page.locator("#pages g.xrn-bend").first.evaluate("element => element.dispatchEvent(new MouseEvent('click', { bubbles: true, clientX: element.getBoundingClientRect().x + 3, clientY: element.getBoundingClientRect().y + 3 }))")
    settle(page)
    page.keyboard.press("Delete")
    settle(page)
    check("and deleted", not list(saved_score(base, score_id).iter("bend")) and page.locator("#pages g.xrn-bend").count() == 0)

    # Ctrl+F types fingers for the selected notes, one each in turn.
    select_notes(page, 0, 2)
    page.keyboard.press("Control+f")
    page.keyboard.type("013")
    page.keyboard.press("Enter")
    settle(page)
    check("Ctrl+F then 013 fingers three notes in turn", [note.findtext("notations/technical/fingering") for note in own_notes(saved_score(base, score_id))[:3]] == ["0", "1", "3"])
    page.keyboard.press("Escape")
    settle(page)
    page.locator("#pages g.fing[data-mark]").first.evaluate("element => element.scrollIntoView({ block: 'center' })")
    finger = page.locator("#pages g.fing[data-mark]").first.bounding_box()
    page.mouse.click(finger["x"] + finger["width"] / 2, finger["y"] + finger["height"] / 2)
    settle(page)
    check("a fingering on the page is selected by a click", page.inner_text("#propMarkKind") == "Fingering")
    page.keyboard.press("Delete")
    settle(page)
    check("and Delete takes it off", [note.findtext("notations/technical/fingering") for note in own_notes(saved_score(base, score_id))[:3]] == [None, "1", "3"])
    press(page, "Control+z")

    # The tuning and capo, from the Score tab, and the fretboard follows them.
    page.keyboard.press("Escape")
    settle(page)
    score_pane(page)
    check("the Score tab has the guitar's tuning and capo", page.is_visible("#partSettings") and page.input_value("#tuningChoice") == "standard" and page.input_value("#capoChoice") == "0")
    page.select_option("#tuningChoice", "dropD")
    settle(page)
    check("a tuning chosen there tunes the guitar", score_data(base, score_id)["fretted"][0]["strings"][0] == "D2" and page.locator("#fretboard .stringName").all_inner_texts()[-1] == "D")
    page.select_option("#capoChoice", "2")
    settle(page)
    check("a capo puts a capo on the fretboard, with the frets behind it out of reach", page.locator("#fretboard .capo").count() == 1 and page.locator('#fretboard .spot.blocked[data-stop="1"]').count() == 6)
    click_on(page, page.locator(f"[id='{a3}']"))
    settle(page)
    page.click('#inspectorTabs [data-pane="selection"]')
    check("and a note's place is its fret from the capo", spots(page, "fretboard", "chosen") == [[4, 7]] and page.inner_text("#stringInfo") == "String 4, fret 5 from the capo on fret 2", (spots(page, "fretboard", "chosen"), page.inner_text("#stringInfo")))
    if shots:
        page.screenshot(path=str(shots / "guitar-capo.png"))
    page.keyboard.press("Escape")
    score_pane(page)
    page.select_option("#tuningChoice", "custom")
    page.fill("#customStrings", "C2 G2 D3 G3 C4 E4")
    page.keyboard.press("Enter")
    settle(page)
    check("a tuning can be typed string by string", score_data(base, score_id)["fretted"][0]["tuning"] == "custom" and page.locator("#fretboard .stringName").all_inner_texts() == ["E", "C", "G", "D", "G", "C"])
    page.click("#tabSwitch")
    settle(page)
    check("the tablature can be taken away", score_data(base, score_id)["partStaves"] == [1] and page.locator("#pages g.measure").first.locator(":scope > g.staff").count() == 1)
    page.click("#tabSwitch")
    settle(page)
    check("and brought back", score_data(base, score_id)["partStaves"] == [2])
    page.click("#diagramsSwitch")
    settle(page)
    check("chord diagrams are switched on there", score_data(base, score_id)["diagrams"] is True and page.get_attribute("#diagramsSwitch", "aria-pressed") == "true")
    press(page, "Control+z")
    check("and undone", score_data(base, score_id)["diagrams"] is False)

    # A note no string can play is listed, and a click goes to it.
    last = own_notes(saved_score(base, score_id))[-1].get("id")
    page.evaluate("id => enqueue(() => send(`notes/${id}`, { action: 'write', type: 'quarter', dots: 0, midi: 30 }))", last)
    settle(page)
    chip = page.locator("#barChecks [data-fret-problem]")
    check("a note no string can play is listed with the bar checks", chip.count() == 1 and "below this instrument's lowest string" in chip.inner_text(), chip.all_inner_texts())
    chip.click()
    settle(page)
    check("and a click selects it", page.evaluate("() => selected") == chip.get_attribute("data-fret-problem"))
    command(page, "hammer-on")
    check("the techniques are in the command palette", True)
    page.keyboard.press("Control+Shift+P")
    page.fill("#commandInput", "type fingers")
    found = page.locator("#commandList li").first.inner_text()
    check("and the fingering box with its key", "Ctrl" in found and "F" in found, found)
    page.keyboard.press("Escape")


def technique_round(page, base: str, score_id: str, cell: str, first: int, last: int | None, written, drawn: str, where: str) -> None:
    """Press a cell beside the selected notes: the score has it, the page shows it, and undo takes it away."""
    select_notes(page, first, last)
    before, words = page.locator(drawn).count(), page.inner_text("#pages")
    page.locator(f'#instrumentSlots [data-cell="{cell}"]').click()
    settle(page)
    has = written(saved_score(base, score_id))
    shown = page.locator(drawn).count() > before or page.inner_text("#pages") != words
    press(page, "Control+z")
    gone = not written(saved_score(base, score_id))
    check(f"{cell} beside a {where}'s note is written, shown and undone", has and shown and gone, (has, shown, gone))


def words_in(root: ET.Element, *texts: str) -> list[str]:
    return [words.text for words in root.iter("words") if words.text in texts]


def test_violin_notation(page, base: str, shots: Path | None, created: list[str]) -> None:
    """A violinist's score: bowings by key, strings, positions and fingers, and the fingerboard following them."""
    score_id = open_blank(page, base, created, bars=3, staff="violin")
    page.keyboard.press("5")
    page.keyboard.type("gbd", delay=0)
    settle(page)
    show_instrument(page)
    page.locator('#fingerboard .spot[data-string="3"][data-stop="9"]').click()
    settle(page)
    page.locator('#fingerboard .spot[data-string="2"][data-stop="2"]').click()
    settle(page)
    notes = own_notes(saved_score(base, score_id))
    check("a place on another string writes the note with that string's number", [note.findtext("notations/technical/string") for note in notes[3:5]] == ["3", None] and [note.findtext("pitch/step") for note in notes[3:5]] == ["B", "B"], [note.findtext("notations/technical/string") for note in notes])
    page.keyboard.press("Escape")
    settle(page)
    page.wait_for_function("() => Object.keys(playState.data?.events ?? {}).length >= 5")
    select_notes(page, 3)
    check("the fingerboard shows it on its string", spots(page, "fingerboard", "chosen") == [[3, 9]], spots(page, "fingerboard", "chosen"))
    select_notes(page, 0)
    page.keyboard.press("[")
    settle(page)
    check("[ marks a down-bow", len(notes_with(saved_score(base, score_id), "notations/technical/down-bow")) == 1 and page.locator("#pages g.artic").count() >= 1)
    select_notes(page, 1)
    page.keyboard.press("]")
    settle(page)
    check("] marks an up-bow", len(notes_with(saved_score(base, score_id), "notations/technical/up-bow")) == 1)
    press(page, "Control+z")
    press(page, "Control+z")
    check("and undo takes them away", not notes_with(saved_score(base, score_id), "notations/technical/down-bow") and not notes_with(saved_score(base, score_id), "notations/technical/up-bow"))
    rows = page.locator("#instrumentSlots .slot").evaluate_all("rows => rows.map(row => row.dataset.row)")
    check("a violinist's note has fingers, strings, sul, positions and bowing beside it", rows == ["Fingers", "String", "Sul", "Position", "Bow"], rows)
    sul_cells = page.locator('#instrumentSlots [data-row="Sul"] button').evaluate_all("buttons => buttons.map(button => button.dataset.cell)")
    check("sul offers the violin's own strings", sul_cells == ["sul:G", "sul:D", "sul:A", "sul:E", "sul:pont.", "sul:tasto"], sul_cells)

    technical = lambda tag: lambda root: bool(notes_with(root, f"notations/technical/{tag}"))
    for cell, first, last, written, drawn in [
        ("finger:2", 1, None, technical("fingering"), "#pages g.fing"),
        ("bowedString:2", 1, None, lambda root: own_notes(root)[1].findtext("notations/technical/string") == "2", "#pages g.fing"),
        ("sul:G", 0, 2, lambda root: bool(words_in(root, "sul G")), "#pages g.dir"),
        ("sul:pont.", 0, 2, lambda root: bool(words_in(root, "sul pont.")), "#pages g.dir"),
        ("position:3", 0, None, lambda root: bool(words_in(root, "III pos.")), "#pages g.dir"),
        ("pizzicato:on", 1, None, lambda root: bool(words_in(root, "pizz.")), "#pages g.dir"),
        ("pizzicato:off", 1, None, lambda root: bool(words_in(root, "arco")), "#pages g.dir"),
        ("mark:open", 0, None, technical("open-string"), "#pages g.artic"),
        ("mark:stopped", 1, None, technical("stopped"), "#pages g.artic"),
        ("harmonic:natural", 2, None, technical("harmonic"), "#pages g.artic, #pages g.fing"),
        ("harmonic:artificial", 2, None, lambda root: len(notes_with(root, "notations/technical/harmonic")) == 2, "#pages g.note"),
    ]:
        technique_round(page, base, score_id, cell, first, last, written, drawn, "violin")

    # A position and a sul over the notes move them on the fingerboard, with the finger they're played with.
    select_notes(page, 0)
    page.locator('#instrumentSlots [data-cell="position:3"]').click()
    settle(page)
    select_notes(page, 1)
    check("a note in third position is shown there, with its finger", page.evaluate("() => [...document.querySelectorAll('#fingerboard .spot.chosen')].map(spot => [spot.dataset.string, spot.dataset.stop, spot.dataset.show])") == [["3", "9", "3"]] and page.get_attribute('#instrumentSlots [data-cell="position:3"]', "aria-pressed") == "true")
    select_notes(page, 0, 2)
    page.locator('#instrumentSlots [data-cell="sul:G"]').click()
    settle(page)
    select_notes(page, 1)
    check("and sul G puts it on the G string", spots(page, "fingerboard", "chosen") == [[4, 16]], spots(page, "fingerboard", "chosen"))
    page.locator('#instrumentSlots [data-cell="finger:4"]').click()
    settle(page)
    check("a finger marked is the one the fingerboard shows", page.evaluate("() => document.querySelector('#fingerboard .spot.chosen').dataset.show") == "4")
    if shots:
        page.screenshot(path=str(shots / "violin-write.png"))
    page.keyboard.press("Escape")
    settle(page)
    position = page.locator("#pages g.dir", has_text="III pos.").first
    position.evaluate("element => element.scrollIntoView({ block: 'center' })")
    box = position.bounding_box()
    page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    settle(page)
    check("a position on the page can be selected", page.inner_text("#propMarkKind") == "Position", page.inner_text("#toolLabel"))
    page.keyboard.press("Delete")
    settle(page)
    check("and deleted", not words_in(saved_score(base, score_id), "III pos."))
    press(page, "Control+z")
    check("and undo brings it back", words_in(saved_score(base, score_id), "III pos.") == ["III pos."])
    page.keyboard.press("Control+Shift+P")
    page.fill("#commandInput", "up bow")
    found = page.locator("#commandList li").first.inner_text()
    page.keyboard.press("Escape")
    check("the palette has the bowings with their keys", "Up bow" in found and "]" in found, found)


def test_piano_notation(page, base: str, shots: Path | None, created: list[str]) -> None:
    """A pianist's score: fingers typed after selecting notes, hands, and a note drawn on the other staff, heard with that hand."""
    score_id = open_blank(page, base, created, bars=2, staff="piano")
    page.keyboard.press("5")
    page.keyboard.type("cegc", delay=0)
    settle(page)
    page.keyboard.press("Escape")
    settle(page)
    lower = page.evaluate("""() => document.querySelector("#pages g.measure").querySelectorAll("g.staff")[1].querySelector("g.mRest, g.rest").id""")
    click_on(page, page.locator(f"[id='{lower}']"))
    settle(page)
    page.keyboard.press("n")
    settle(page)
    page.keyboard.press("6")
    page.keyboard.type("cg", delay=0)
    settle(page)
    page.keyboard.press("Escape")
    settle(page)
    page.keyboard.press("Escape")
    right = lambda: own_notes(saved_score(base, score_id))
    left = lambda: own_notes(saved_score(base, score_id), staff="2")
    fingers = lambda notes: [(note.findtext("notations/technical/fingering"), note.find("notations/technical/fingering").get("placement") if note.find("notations/technical/fingering") is not None else None) for note in notes]
    select_notes(page, 0, 2)
    rows = page.locator("#instrumentSlots .slot").evaluate_all("rows => rows.map(row => row.dataset.row)")
    check("a pianist's note has fingers and hands beside it", rows == ["Fingers", "Hand"], rows)
    page.keyboard.press("Control+f")
    check("Ctrl+F asks for the fingers of the notes selected", page.is_visible("#chordInput") and page.get_attribute("#chordInput", "placeholder") == "135", page.get_attribute("#chordInput", "placeholder"))
    page.keyboard.type("135")
    page.keyboard.press("Enter")
    settle(page)
    check("then 135 fingers them one each, above the right hand", fingers(right()[:3]) == [("1", "above"), ("3", "above"), ("5", "above")], fingers(right()))
    check("and the digits typed there don't change the notes' lengths", [note.findtext("type") for note in right()[:3]] == ["quarter"] * 3)
    left_note = page.evaluate("""() => document.querySelector("#pages g.measure").querySelectorAll("g.staff")[1].querySelector("g.note").id""")
    click_on(page, page.locator(f"[id='{left_note}']"))
    settle(page)
    page.locator('#instrumentSlots [data-cell="finger:5"]').click()
    settle(page)
    check("a finger for the left hand goes below its staff", fingers(left()[:1]) == [("5", "below")], fingers(left()))
    check("and its button shows it", page.get_attribute('#instrumentSlots [data-cell="finger:5"]', "aria-pressed") == "true")
    page.keyboard.press("Control+f")
    page.keyboard.type("0")
    page.keyboard.press("Enter")
    settle(page)
    check("a finger a pianist hasn't got is refused, with the range", page.is_visible("#editorError") and "1 to 5" in page.inner_text("#editorError"), page.inner_text("#editorError"))
    page.keyboard.press("Escape")
    for cell, words in [("hand:RH", ["R.H."]), ("hand:LH", ["L.H."])]:
        technique_round(page, base, score_id, cell, 3, None, lambda root, words=words: words_in(root, *words) == words, "#pages g.dir", "piano")
    select_notes(page, 3)
    page.locator('#instrumentSlots [data-cell="hand:RH"]').click()
    settle(page)
    page.locator('#instrumentSlots [data-cell="hand:LH"]').click()
    settle(page)
    check("the other hand's words take the place of the first's", words_in(saved_score(base, score_id), "R.H.", "L.H.") == ["L.H."])

    # The last note of the right hand drawn on the left hand's staff, as Ctrl+Shift+↓ does in MuseScore.
    crossed = right()[3].get("id")
    lines = lambda staff: page.evaluate("staff => { const lines = staffLines(document.querySelector('#pages g.measure').querySelectorAll('g.staff')[staff]); return [lines.top, lines.bottom]; }", staff)
    head_y = lambda: page.evaluate("id => { const box = document.getElementById(id).querySelector('.notehead').getBoundingClientRect(); return box.top + box.height / 2; }", crossed)
    select_notes(page, 3)
    page.keyboard.press("Control+Shift+ArrowDown")
    settle(page)
    lower_top, lower_bottom = lines(1)
    # It's C6, which the bass clef puts sixteen steps above its top line, A3.
    wanted = lower_top - 16 * (lower_bottom - lower_top) / 8
    check("Ctrl+Shift+↓ draws the note on the staff below, in its clef", score_data(base, score_id)["notes"][crossed][5].get("cross") == 2 and abs(head_y() - wanted) < 3, (head_y(), wanted))
    check("and the inspector says which hand plays it", "left hand" in page.inner_text("#propWhat") and page.get_attribute('#instrumentSlots [data-cell="cross:down"]', "aria-pressed") == "true", page.inner_text("#propWhat"))
    check("its bar still adds up in its own voice", score_data(base, score_id)["barChecks"] == [])
    page.wait_for_function("id => playState.data?.notes?.some(note => note.id === id && note.staff === 2)", arg=crossed)
    heard = lambda choice: page.evaluate("""async choice => {
        practice.hear = choice;
        const data = await fetchPlayback();
        return schedule(new OfflineAudioContext(1, 44100, 44100), data, 0, 0, 1, Infinity, { only: notesOf(choice) }).notes.map(note => note.id);
    }""", choice)
    check("Practice's left hand alone plays it", crossed in heard("staff:0:2") and crossed not in heard("staff:0:1"), heard("staff:0:2"))
    if shots:
        page.screenshot(path=str(shots / "piano-write.png"))
    page.keyboard.press("Control+Shift+ArrowUp")
    settle(page)
    check("and Ctrl+Shift+↑ brings it back", "cross" not in (score_data(base, score_id)["notes"][crossed][5:] or [{}])[0])
    press(page, "Control+z")
    check("which undo takes back", score_data(base, score_id)["notes"][crossed][5].get("cross") == 2)
    page.keyboard.press("Control+Shift+ArrowUp")
    settle(page)
    page.keyboard.press("Control+Shift+ArrowUp")
    settle(page)
    check("there's no staff above the right hand, and it says so", "no staff there" in page.inner_text("#message"), page.inner_text("#message"))
    page.keyboard.press("Control+Shift+P")
    page.fill("#commandInput", "staff below")
    found = page.locator("#commandList li").first.inner_text()
    page.keyboard.press("Escape")
    check("the palette has it with its key", "staff below" in found and "Ctrl" in found and "↓" in found, found)
    page.keyboard.press("Escape")
    page.click('#modeSwitch [data-mode="practice"]')
    page.select_option("#practiceHear", "staff:0:1")
    if shots:
        page.screenshot(path=str(shots / "piano-practice.png"))
    page.click('#modeSwitch [data-mode="write"]')


def click_drawn(page, locator) -> None:
    """Click the middle of something drawn on the page, such as a fingering or the words of a line."""
    locator.evaluate("element => element.scrollIntoView({ block: 'center' })")
    box = locator.bounding_box()
    page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    settle(page)


def marks_api(base: str, score_id: str, body: dict) -> dict:
    request = urllib.request.Request(f"{base}/api/scores/{score_id}/marks", data=json.dumps(body).encode(), headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(request) as response:
        return json.loads(response.read())


def test_every_technique_mark(page, base: str, shots: Path | None, created: list[str]) -> None:
    """Each mark a player's technique leaves on the page is selected by a click, named, retyped where it has words, deleted and undone."""
    score_id = open_blank(page, base, created, bars=2, staff="guitar-tab")
    page.keyboard.press("5")
    page.keyboard.type("egab", delay=0)
    settle(page)
    page.keyboard.press("Escape")
    settle(page)
    ids = [note.get("id") for note in own_notes(saved_score(base, score_id))]
    for body in [{"action": "pluck", "notes": ids[:1], "text": "p"}, {"action": "stringNumber", "notes": ids[1:2], "number": 3},
                 {"action": "join", "notes": ids[2:4], "name": "pullOff"}, {"action": "line", "notes": ids[:2], "name": "palmMute"}]:
        marks_api(base, score_id, body)
    page.reload()
    page.wait_for_selector("#pages svg")
    page.click('#modeSwitch [data-mode="write"]')
    kinds = lambda: sorted(mark["kind"] for mark in score_data(base, score_id)["marks"])
    check("the marks are listed for the page", kinds() == ["pluck", "pull", "string", "textline"], kinds())
    # A pluck and a string number are retyped, as the inspector's Edit text does.
    for drawn, name, retyped, path in [("p", "Right-hand finger", "a", "notations/technical/pluck"), ("3", "String number", "2", "notations/technical/string")]:
        click_drawn(page, page.locator("#pages g.fing[data-mark]", has_text=drawn).first)
        check(f"a drawn {name.lower()} is selected and named", page.inner_text("#propMarkKind") == name and page.is_visible("#markEdit"), page.inner_text("#toolLabel"))
        page.click("#markEdit")
        page.fill("#chordInput", retyped)
        page.keyboard.press("Enter")
        settle(page)
        check(f"and retyped as {retyped}", [note.findtext(path) for note in own_notes(saved_score(base, score_id)) if note.find(path) is not None] == [retyped])
        click_drawn(page, page.locator("#pages g.fing[data-mark]", has_text=retyped).first)
        page.keyboard.press("Delete")
        settle(page)
        check("and deleted", not [note for note in own_notes(saved_score(base, score_id)) if note.find(path) is not None])
        press(page, "Control+z")
        check("and undone", len([note for note in own_notes(saved_score(base, score_id)) if note.find(path) is not None]) == 1)
    check("a guitar's string number retyped moved its tablature to that string", string_and_fret(saved_score(base, score_id), ids[1]) == ("2", "8"), string_and_fret(saved_score(base, score_id), ids[1]))
    page.keyboard.press("Escape")
    settle(page)
    spot = page.evaluate("""() => {
        const path = document.querySelector("#pages g.slur[data-mark] path");
        path.scrollIntoView({ block: "center" });
        const { x, y } = path.getPointAtLength(path.getTotalLength() / 2);
        return new DOMPoint(x, y).matrixTransform(path.getScreenCTM());
    }""")
    page.mouse.click(spot["x"], spot["y"])
    settle(page)
    check("a pull-off's slur is selected, and has no words to change", page.inner_text("#propMarkKind") == "Pull-off" and page.is_hidden("#markEdit"), page.inner_text("#toolLabel"))
    page.keyboard.press("Delete")
    settle(page)
    check("Delete takes both its ends away", not notes_with(saved_score(base, score_id), "notations/technical/pull-off") and page.locator("#pages g.xrn-joined").count() == 0)
    press(page, "Control+z")
    check("and undo brings it back", len(notes_with(saved_score(base, score_id), "notations/technical/pull-off")) == 2)
    click_drawn(page, page.locator("#pages g.dir", has_text="P.M.").first)
    check("palm mute's words select its line", page.inner_text("#propMarkKind") == "Palm mute", page.inner_text("#toolLabel"))
    page.keyboard.press("Delete")
    settle(page)
    check("which Delete takes away with its end", not words_in(saved_score(base, score_id), "P.M.") and not list(saved_score(base, score_id).iter("dashes")))
    press(page, "Control+z")

    # A violin's "sul G" line and pizz., and a pianist's hand, are words that are selected and changed too.
    violin = open_blank(page, base, created, bars=2, staff="violin")
    page.keyboard.press("5")
    page.keyboard.type("gbd", delay=0)
    settle(page)
    page.keyboard.press("Escape")
    settle(page)
    notes = [note.get("id") for note in own_notes(saved_score(base, violin))]
    marks_api(base, violin, {"action": "sul", "notes": notes[:2], "text": "G"})
    marks_api(base, violin, {"action": "pizzicato", "notes": notes[2:3], "on": True})
    marks_api(base, violin, {"action": "hand", "notes": notes[:1], "name": "RH"})
    page.reload()
    page.wait_for_selector("#pages svg")
    click_drawn(page, page.locator("#pages g.dir", has_text="sul G").first)
    check("a sul line is selected by its words", page.inner_text("#propMarkKind") == "String to play on", page.inner_text("#toolLabel"))
    page.keyboard.press("F2")
    page.fill("#chordInput", "sul D")
    page.keyboard.press("Enter")
    settle(page)
    check("and retyped", words_in(saved_score(base, violin), "sul D") == ["sul D"])
    for words, name in [("pizz.", "Pizzicato or arco"), ("R.H.", "Hand")]:
        click_drawn(page, page.locator("#pages g.dir", has_text=words).first)
        check(f"{words} is selected and named", page.inner_text("#propMarkKind") == name, page.inner_text("#toolLabel"))
        page.keyboard.press("Delete")
        settle(page)
        check(f"and {words} deleted", not words_in(saved_score(base, violin), words))
        press(page, "Control+z")
        check(f"and {words} undone", words_in(saved_score(base, violin), words) == [words])

    # Every cell for a player's technique is in the command palette, with its key where it has one.
    found = page.evaluate("""() => {
        const listed = new Map(allCommands().filter(command => command.cell).map(command => [command.cell, command.keys]));
        const wanted = catalogue().filter(palette => ["guitar", "fingers", "bowed", "hands"].includes(palette.id)).flatMap(palette => palette.cells.map(cell => cell.key));
        return { missing: wanted.filter(key => !listed.has(key)), keys: ["mark:downbow", "mark:upbow", "finger:type", "cross:up", "cross:down"].map(key => listed.get(key)), count: wanted.length };
    }""")
    check("every technique is in the command palette, with its key", not found["missing"] and found["keys"] == ["[", "]", "Ctrl+F", "Ctrl+Shift+↑", "Ctrl+Shift+↓"] and found["count"] > 50, found)


def test_techniques_at_concert_pitch(page, base: str, shots: Path | None, created: list[str]) -> None:
    """A bass guitar sounds an octave below its music: at concert pitch its marks, frets and strings stay as they are."""
    score_id = open_blank(page, base, created, bars=2, staff="bass-guitar-tab")
    show_instrument(page)
    page.keyboard.press("5")
    page.locator('#fretboard .spot[data-string="3"][data-stop="5"]').click()
    settle(page)
    page.locator('#fretboard .spot[data-string="2"][data-stop="2"]').click()
    settle(page)
    page.keyboard.press("Escape")
    settle(page)
    ids = [note.get("id") for note in own_notes(saved_score(base, score_id))]
    written = [(note.findtext("pitch/step"), note.findtext("pitch/octave")) for note in own_notes(saved_score(base, score_id))]
    check("a bass's fret writes the note an octave above its sound, on that string", written == [("D", "3"), ("E", "3")] and [string_and_fret(saved_score(base, score_id), note_id) for note_id in ids] == [("3", "5"), ("2", "2")], (written, [string_and_fret(saved_score(base, score_id), note_id) for note_id in ids]))
    marks_api(base, score_id, {"action": "fingering", "notes": ids, "text": "12"})
    marks_api(base, score_id, {"action": "bend", "notes": ids[1:], "name": "half"})
    page.reload()
    page.wait_for_selector("#pages svg")
    page.click('#modeSwitch [data-mode="write"]')
    show_instrument(page)
    drawn = lambda: page.locator("#pages g[data-mark]").count()
    before = drawn()
    page.click("#concertPitch") if page.is_visible("#concertPitch") else menu(page, "View", "Concert pitch")
    settle(page)
    check("at concert pitch the bass's fingerings and bend are still drawn and named", score_data(base, score_id)["concertPitch"] and drawn() == before and before >= 3, (before, drawn()))
    page.wait_for_function("() => playState.data !== null")
    select_notes(page, 0)
    check("its note is still at its string and fret", spots(page, "fretboard", "chosen") == [[3, 5]], spots(page, "fretboard", "chosen"))
    click_drawn(page, page.locator("#pages g.fing[data-mark]").first)
    check("and a fingering is still selected by a click", page.inner_text("#propMarkKind") == "Fingering")
    page.keyboard.press("Escape")
    settle(page)
    last = page.evaluate("() => allEvents().filter(element => staffNumber(element) === 0).at(-1).id")
    click_on(page, page.locator(f"[id='{last}']"))
    settle(page)
    page.keyboard.press("n")
    settle(page)
    page.locator('#fretboard .spot[data-string="1"][data-stop="7"]').click()
    settle(page)
    page.keyboard.press("Escape")
    settle(page)
    root = saved_score(base, score_id)
    newest = own_notes(root)[-1]
    check("a fret clicked at concert pitch writes the same note for the player, on that string", (newest.findtext("pitch/step"), newest.findtext("pitch/octave")) == ("D", "4") and string_and_fret(root, newest.get("id")) == ("1", "7"), (newest.findtext("pitch/step"), newest.findtext("pitch/octave"), string_and_fret(root, newest.get("id"))))
    if shots:
        page.screenshot(path=str(shots / "bass-concert.png"))
    page.click("#concertPitch") if page.is_visible("#concertPitch") else menu(page, "View", "Concert pitch")
    settle(page)


def test_techniques_copied_and_the_capo(page, base: str, shots: Path | None, created: list[str]) -> None:
    """Copied guitar notes keep their techniques and strings, and a capo is named over the music."""
    score_id = open_blank(page, base, created, bars=3, staff="guitar-tab")
    page.keyboard.press("5")
    page.keyboard.type("egab", delay=0)
    settle(page)
    page.keyboard.press("Escape")
    settle(page)
    ids = [note.get("id") for note in own_notes(saved_score(base, score_id))]
    for body in [{"action": "fingering", "notes": ids[:2], "text": "12"}, {"action": "bend", "notes": ids[3:], "name": "full"},
                 {"action": "join", "notes": ids[:2], "name": "hammerOn"}, {"action": "line", "notes": ids[2:4], "name": "palmMute"}]:
        marks_api(base, score_id, body)
    page.evaluate("id => enqueue(() => send(`notes/${id}`, { action: 'string', string: 3 }))", ids[2])
    settle(page)
    page.reload()
    page.wait_for_selector("#pages svg")
    page.click('#modeSwitch [data-mode="write"]')
    select_notes(page, 0, 3)
    page.keyboard.press("Control+c")
    settle(page)
    rest = page.evaluate("() => document.querySelectorAll('#pages g.measure')[1].querySelector('g.staff g.mRest, g.staff g.rest').id")
    click_on(page, page.locator(f"[id='{rest}']"))
    settle(page)
    page.keyboard.press("Control+v")
    settle(page)
    root = saved_score(base, score_id)
    pasted = own_notes(root)[4:8]
    check("pasted notes keep their fingers, bend and hammer-on", [note.findtext("notations/technical/fingering") for note in pasted] == ["1", "2", None, None] and pasted[3].find("notations/technical/bend") is not None and pasted[0].find("notations/technical/hammer-on") is not None)
    check("and the string a note was played on", string_and_fret(root, pasted[2].get("id")) == ("3", "14"), string_and_fret(root, pasted[2].get("id")))
    check("and the page draws them", page.locator("#pages g.xrn-bend").count() == 2 and page.locator("#pages g.xrn-joined").count() == 2)
    check("and the palm mute over them", sum(1 for words in root.iter("words") if words.text == "P.M.") == 2 and page.locator("#pages g.dir", has_text="P.M.").count() == 2)
    press(page, "Control+z")
    check("and one undo takes the paste away", len(own_notes(saved_score(base, score_id))) == 4)
    score_pane(page)
    page.select_option("#capoChoice", "2")
    settle(page)
    check("a capo is named over the music", page.locator("#pages g.xrn-capo").count() == 1 and "Capo 2" in page.locator("#pages g.xrn-capo").text_content())
    page.click('#inspectorTabs [data-pane="selection"]')
    click_drawn(page, page.locator("#pages g.dir", has_text="P.M.").first)
    check("and the marks in its first bar can still be selected", page.inner_text("#propMarkKind") == "Palm mute", page.inner_text("#toolLabel"))
    if shots:
        page.screenshot(path=str(shots / "guitar-capo-words.png"))
    page.keyboard.press("Escape")


def chord_diagram(base: str, score_id: str, index: int = 0) -> dict:
    return score_data(base, score_id)["chords"][index]["diagram"]


def test_chord_diagram_editing(page, base: str, shots: Path | None, created: list[str]) -> None:
    """A chord's diagram is changed in the inspector: another shape, a finger, an open or unplayed string, a barre."""
    score_id = open_blank(page, base, created, bars=2, staff="guitar-tab")
    page.keyboard.press("7")
    page.keyboard.type("ee", delay=0)
    settle(page)
    page.keyboard.press("Escape")
    settle(page)
    notes = [note.get("id") for note in own_notes(saved_score(base, score_id))]
    for note, text in zip(notes, ["C", "G7"]):
        page.evaluate("([id, text]) => enqueue(() => send('chords', { note: id, text }))", [note, text])
    settle(page)
    click_drawn(page, page.locator("#pages g.harm").first)
    check("a chord clicked without diagrams says how to show them", page.is_visible("#propChord") and page.is_visible("#diagramShow") and page.is_hidden("#chordDiagramTools"))
    page.click("#diagramShow")
    settle(page)
    page.wait_for_selector("#chordShapes button")
    check("with them, the inspector draws the chord's diagram and its other shapes", page.is_visible("#chordDiagram svg") and page.locator("#chordShapes button").count() >= 4 and page.locator('#chordShapes button[aria-pressed="true"]').count() == 1)
    page.locator("#chordDiagram [data-string='5'][data-fret='3']").click()
    settle(page)
    check("a click on a string at a fret puts a finger there", chord_diagram(base, score_id) == {"frets": [None, 3, 2, 0, 1, 3], "barre": None, "first": 1, "custom": True}, chord_diagram(base, score_id))
    frame = saved_score(base, score_id).find(".//harmony/frame")
    check("and the score keeps it as the chord's frame", frame is not None and [(note.findtext("string"), note.findtext("fret")) for note in frame.findall("frame-note")][-1] == ("1", "3"))
    page.locator("#chordDiagram [data-string='0'][data-fret='nut']").click()
    settle(page)
    check("above the nut, a string not played is played open", chord_diagram(base, score_id)["frets"][0] == 0)
    press(page, "Control+z")
    press(page, "Control+z")
    check("and undo takes them back", chord_diagram(base, score_id)["custom"] is False)
    click_drawn(page, page.locator("#pages g.harm").first)
    page.wait_for_selector("#chordShapes button")
    page.locator("#chordShapes button", has=page.locator("text")).first.click()
    settle(page)
    chosen = chord_diagram(base, score_id)
    check("another shape is chosen from those offered", chosen["custom"] and chosen["first"] > 1 and "xrn-diagram" in "".join(score_data(base, score_id)["pages"]), chosen)
    if shots:
        page.screenshot(path=str(shots / "chord-diagram.png"))
    page.click("#diagramUsual")
    settle(page)
    check("and Usual shape gives it the library's again", chord_diagram(base, score_id) == {"frets": [None, 3, 2, 0, 1, 0], "barre": None, "first": 1, "custom": False}, chord_diagram(base, score_id))
    page.click("#diagramBody")
    shown_from = page.evaluate("() => Number(document.querySelector('#chordDiagram [data-fret]:not([data-fret=nut])').dataset.fret)")
    page.click("#diagramNut")
    check("the diagram's window moves up the neck and back", shown_from == 2 and page.evaluate("() => chordPane.first") == 1, shown_from)
    for string in range(2, 6):  # The A string is at the third fret already.
        page.locator(f"#chordDiagram [data-string='{string}'][data-fret='3']").click()
        settle(page)
    page.click("#diagramBarre")
    settle(page)
    check("a barre lies across the strings at the lowest fret", chord_diagram(base, score_id)["barre"] == [3, 1, 5], chord_diagram(base, score_id))
    page.keyboard.press("Escape")
    settle(page)


def test_words_copied_with_a_passage(page, base: str, created: list[str]) -> None:
    """A violinist's pizz., position and sul G come with a copied passage, and only where they belong."""
    score_id = open_blank(page, base, created, bars=3, staff="violin")
    page.keyboard.press("5")
    page.keyboard.type("gabc", delay=0)
    settle(page)
    page.keyboard.press("Escape")
    settle(page)
    ids = [note.get("id") for note in own_notes(saved_score(base, score_id))]
    for body in [{"action": "pizzicato", "notes": ids[:1], "on": True}, {"action": "position", "notes": ids[1:2], "number": 3},
                 {"action": "sul", "notes": ids[1:3], "text": "G"}]:
        marks_api(base, score_id, body)
    page.reload()
    page.wait_for_selector("#pages svg")
    page.click('#modeSwitch [data-mode="write"]')
    select_notes(page, 0, 3)
    page.keyboard.press("Control+c")
    settle(page)
    rest = page.evaluate("() => document.querySelectorAll('#pages g.measure')[1].querySelector('g.staff g.mRest, g.staff g.rest').id")
    click_on(page, page.locator(f"[id='{rest}']"))
    settle(page)
    page.keyboard.press("Control+v")
    settle(page)
    said = sorted(words.text for words in saved_score(base, score_id).iter("words"))
    check("a copy brings its pizz., position and sul G", said == ["III pos.", "III pos.", "pizz.", "pizz.", "sul G", "sul G"], said)
    check("and the page draws them", page.locator("#pages g.dir", has_text="sul G").count() == 2)
    press(page, "Control+z")
    check("and one undo takes them away with the notes", sorted(words.text for words in saved_score(base, score_id).iter("words")) == ["III pos.", "pizz.", "sul G"])
    page.keyboard.press("Escape")


def test_marks_drawn_on_notes(page, base: str, shots: Path | None, created: list[str]) -> None:
    """Slides, glissandos, vibratos, harmonics, bowings and articulations are clicked, named, deleted and undone."""
    score_id = open_blank(page, base, created, bars=2, staff="guitar-tab")
    page.keyboard.press("5")
    page.keyboard.type("egabcdef", delay=0)
    settle(page)
    page.keyboard.press("Escape")
    settle(page)
    ids = [note.get("id") for note in own_notes(saved_score(base, score_id))]
    for body in [{"action": "join", "notes": ids[0:2], "name": "slide"}, {"action": "join", "notes": ids[2:4], "name": "glissando"},
                 {"action": "vibrato", "notes": ids[4:6]}, {"action": "harmonic", "notes": ids[6:7], "name": "natural"},
                 {"action": "toggle", "notes": ids[7:8], "name": "upbow"}, {"action": "toggle", "notes": ids[5:6], "name": "staccato"}]:
        marks_api(base, score_id, body)
    page.reload()
    page.wait_for_selector("#pages svg")
    page.click('#modeSwitch [data-mode="write"]')
    listed = {mark["kind"]: mark["id"] for mark in score_data(base, score_id)["marks"]}
    for kind, name, selector, gone in [
        ("slide", "Slide", f'#pages g.gliss[data-mark="{listed["slide"]}"]', "slide"),
        ("glissando", "Glissando", f'#pages g.gliss[data-mark="{listed["glissando"]}"]', "glissando"),
        ("vibrato", "Vibrato", f'#pages g.trill[data-mark="{listed["vibrato"]}"]', "wavy-line"),
        ("harmonic", "Harmonic", f'#pages g.artic[data-mark="{listed["harmonic"]}"]', "harmonic"),
        ("upbow", "Up-bow", f'#pages g.artic[data-mark="{listed["upbow"]}"]', "up-bow"),
        ("staccato", "Staccato", f'#pages g.artic[data-mark="{listed["staccato"]}"]', "staccato"),
    ]:
        click_mark(page, selector)
        named = page.evaluate("() => selectedMark") == listed[kind] and page.inner_text("#propMarkKind") == name
        selected = page.locator(f'#pages [data-mark="{listed[kind]}"].selected').count() >= 1
        page.keyboard.press("Delete")
        settle(page)
        removed = not list(saved_score(base, score_id).iter(gone)) and page.locator(selector).count() == 0
        press(page, "Control+z")
        back = len(list(saved_score(base, score_id).iter(gone))) >= 1
        check(f"a {name.lower()} is selected by a click, deleted and undone", named and selected and removed and back, (named, selected, removed, back))
    if shots:
        click_mark(page, f'#pages g.gliss[data-mark="{listed["slide"]}"]')
        page.screenshot(path=str(shots / "slide-selected.png"))
    page.keyboard.press("Escape")
    click_on(page, page.locator(f"[id='{ids[5]}']"))
    check("a click on the note itself still selects the note", page.evaluate("() => selected") == ids[5] and page.evaluate("() => selectedMark") is None)
    page.keyboard.press("Escape")


def tab_point(page, event_id: str, string: int) -> tuple[float, float]:
    """Where a string of the tablature is, at a note or rest of the staff it's linked under."""
    return tuple(page.evaluate("""([id, string]) => {
        const element = document.getElementById(id);
        element.scrollIntoView({ block: 'center' });
        const lines = stringLines(tabStaffFor(element));
        const box = headBox(element);
        return [box.left + box.width / 2, lines.top + (string - 1) * lines.gap];
    }""", [event_id, string]))


def test_tablature_editing(page, base: str, shots: Path | None, created: list[str]) -> None:
    """Fret numbers are clicked, retyped and moved to other strings; notes are written on the tablature itself."""
    score_id = open_blank(page, base, created, bars=2, staff="guitar-tab")
    page.keyboard.type("ec", delay=0)
    settle(page)
    page.keyboard.press("Escape")
    settle(page)
    first, second = [note.get("id") for note in own_notes(saved_score(base, score_id))]
    click_on(page, page.locator(f"[id='{first}-tab']"))
    settle(page)
    check("a fret number on the tablature is selected by a click", page.evaluate("() => selected") == f"{first}-tab" and page.locator(f"[id='{first}-tab'].selected").count() == 1)
    check("and the inspector says its string and fret", page.inner_text("#stringInfo").startswith("String "), page.inner_text("#stringInfo"))
    page.keyboard.press("5")
    page.wait_for_timeout(800)
    settle(page)
    root = saved_score(base, score_id)
    check("a fret typed on it plays the note there, and the staff above follows", (own_notes(root)[0].findtext("pitch/step"), string_and_fret(root, first)) == ("A", ("1", "5")), (own_notes(root)[0].findtext("pitch/step"), string_and_fret(root, first)))
    click_on(page, page.locator(f"[id='{first}-tab']"))
    settle(page)
    page.keyboard.type("12", delay=60)
    page.wait_for_timeout(800)
    settle(page)
    root = saved_score(base, score_id)
    check("two digits typed together are one fret", (own_notes(root)[0].findtext("pitch/octave"), string_and_fret(root, first)) == ("5", ("1", "12")), string_and_fret(root, first))
    press(page, "Control+z")
    check("and one undo", string_and_fret(saved_score(base, score_id), first) == ("1", "5"))
    click_on(page, page.locator(f"[id='{first}-tab']"))
    settle(page)
    press(page, "Control+ArrowDown")
    root = saved_score(base, score_id)
    check("Ctrl+down moves a fret number to the string below, keeping its sound", (own_notes(root)[0].findtext("pitch/step"), string_and_fret(root, first)) == ("A", ("2", "10")), string_and_fret(root, first))
    click_on(page, page.locator(f"[id='{first}-tab']"))
    settle(page)
    page.keyboard.press("Shift+Digit6")
    settle(page)
    check("Shift and a digit choose its length, as the digits are frets", own_notes(saved_score(base, score_id))[0].findtext("type") == "half")
    press(page, "Control+z")

    # Writing on the tablature: a click on a string writes it open, and a digit the next fret on that string.
    page.keyboard.press("Escape")
    rest = next(note.get("id") for note in saved_score(base, score_id).find("part").findall("measure")[1].iter("note") if (note.findtext("staff") or "1") == "1")
    page.keyboard.press("n")
    x, y = tab_point(page, rest, 3)
    page.mouse.move(x, y)
    check("the ghost on the tablature is a box on a string", page.locator("#ghost.onTab:not([hidden])").count() == 1)
    page.mouse.click(x, y)
    settle(page)
    check("the cursor is a box on the string clicked", page.locator("#caret.onTab:not([hidden])").count() == 1 and page.evaluate("() => editor.string") == 3)
    page.keyboard.press("2")
    settle(page)
    page.keyboard.press("ArrowUp")
    page.keyboard.press("3")
    settle(page)
    root = saved_score(base, score_id)
    written = [(note.findtext("pitch/step"), note.findtext("pitch/octave"), string_and_fret(root, note.get("id"))) for note in own_notes(root)[2:]]
    check("a click writes the open string, and digits frets on the cursor's string", written == [("G", "3", ("3", "0")), ("A", "3", ("3", "2")), ("D", "4", ("2", "3"))], written)
    if shots:
        page.screenshot(path=str(shots / "tab-editing.png"))
    page.keyboard.press("Escape")
    settle(page)

    # A guitar without tablature keeps a string chosen on the fretboard or in the inspector.
    plain = open_blank(page, base, created, bars=1, staff="guitar")
    show_instrument(page)
    page.locator('#fretboard .spot[data-string="2"][data-stop="5"]').click()
    settle(page)
    page.keyboard.press("Escape")
    settle(page)
    note = own_notes(saved_score(base, plain))[0].get("id")
    page.wait_for_function("id => playState.data?.events?.[id]", arg=note)
    click_on(page, page.locator(f"[id='{note}']"))
    settle(page)
    check("a guitar without tablature keeps the string a note was played on", spots(page, "fretboard", "chosen") == [[2, 5]] and page.inner_text("#stringInfo") == "String 2, fret 5", (spots(page, "fretboard", "chosen"), page.inner_text("#stringInfo")))
    page.click('#stringButtons [data-string="3"]')
    settle(page)
    check("and another can be chosen in the inspector", spots(page, "fretboard", "chosen") == [[3, 9]])

    # Tablature on its own, chosen for a new score, with its rhythm drawn on it.
    alone = open_blank(page, base, created, bars=2, staff="guitar-tab-only")
    data = score_data(base, alone)
    check("tablature on its own is a guitar of one staff", data["partStaves"] == [1] and data["fretted"][0]["tabStaff"] == 1)
    check("its rests are drawn", page.locator("#pages g.mRest, #pages g.rest").count() >= 2)
    page.keyboard.press("Shift+Digit4")
    page.keyboard.type("eg", delay=0)
    page.keyboard.press("Shift+Digit5")
    page.keyboard.press("7")
    settle(page)
    root = saved_score(base, alone)
    notes = [(note.findtext("pitch/step"), note.findtext("type"), fretted_place(note)) for note in own_notes(root)]
    check("letters and frets are written on it, at the length chosen", notes == [("E", "eighth", ("1", "0")), ("G", "eighth", ("1", "3")), ("B", "quarter", ("1", "7"))], notes)
    check("with stems and beams", page.locator("#pages g.stem").count() >= 3 and page.locator("#pages g.beam").count() >= 1)
    if shots:
        page.screenshot(path=str(shots / "tab-only.png"))
    page.keyboard.press("Escape")
    settle(page)


def test_tablature_clicked_past_its_fret_numbers(page, base: str, created: list[str]) -> None:
    """A string of the tablature is a string all along its bar, past the fret numbers drawn on it."""
    score_id = open_blank(page, base, created, bars=2, staff="guitar-tab")
    page.keyboard.type("eg", delay=0)
    settle(page)
    rest = next(note.get("id") for note in saved_score(base, score_id).find("part").findall("measure")[0].iter("note") if note.find("rest") is not None and (note.findtext("staff") or "1") == "1")
    x, y = tab_point(page, rest, 1)
    page.mouse.move(x, y)
    check("past the frets on its first string, the ghost is a box on that string", page.locator("#ghost.onTab:not([hidden])").count() == 1, page.evaluate("() => [document.getElementById('ghost').className, document.getElementById('ghostLabel')?.textContent]"))
    page.mouse.click(x, y)
    settle(page)
    root = saved_score(base, score_id)
    written = [(note.findtext("pitch/step"), note.findtext("pitch/octave"), string_and_fret(root, note.get("id"))) for note in own_notes(root)]
    check("and a click there writes that string open, not a note far below the staff above", written[-1] == ("E", "4", ("1", "0")) and len(written) == 3, written)
    x, y = tab_point(page, page.evaluate("() => plainId(editor.cursor)"), 3)
    page.mouse.click(x, y)
    settle(page)
    root = saved_score(base, score_id)
    written = [(note.findtext("pitch/step"), note.findtext("pitch/octave"), string_and_fret(root, note.get("id"))) for note in own_notes(root)]
    check("and so does a click on another string in the same bar", written[-1] == ("G", "3", ("3", "0")) and len(written) == 4, written)
    page.keyboard.press("Escape")


def fretted_place(note: ET.Element) -> tuple | None:
    for technical in note.iterfind("notations/technical"):
        if technical.find("fret") is not None:
            return (technical.findtext("string"), technical.findtext("fret"))
    return None


def test_practice(context, base: str, shots: Path | None, created: list[str]) -> None:
    page = context.new_page()
    page.add_init_script("""
        window.fakeMidi = { inputs: new Map([["key", { type: "input", state: "connected" }]]), onstatechange: null };
        navigator.requestMIDIAccess = async () => window.fakeMidi;
        window.press = number => window.fakeMidi.inputs.get("key").onmidimessage({ data: [0x90, number, 90] });
    """)
    score_id = open_blank(page, base, created, bars=2, staff="piano")
    page.keyboard.press("5")
    page.keyboard.type("cdef", delay=0)
    settle(page)
    page.keyboard.press("Escape")
    settle(page)
    lower = page.evaluate("""() => document.querySelector("#pages g.measure").querySelectorAll("g.staff")[1].querySelector("g.mRest, g.rest").id""")
    click_on(page, page.locator(f"[id='{lower}']"))
    settle(page)
    page.keyboard.press("n")
    settle(page)
    page.keyboard.press("6")
    page.keyboard.type("cg", delay=0)
    settle(page)
    page.keyboard.press("Escape")
    settle(page)
    page.keyboard.press("Escape")
    page.wait_for_function("() => playState.data && playState.data.notes.length === 6")
    page.click('#modeSwitch [data-mode="practice"]')
    check("Practice brings its own tools", page.is_visible("#practiceBar") and page.is_hidden("#noteBar") and page.is_hidden("#inspector") and page.is_visible("#dock"))
    hear = page.locator("#practiceHear option").all_inner_texts()
    check("a piano can be heard whole or one hand alone", hear == ["Everything", "Piano", "Piano, right hand", "Piano, left hand"], hear)
    staves = lambda: page.evaluate("""async () => {
        const data = await fetchPlayback();
        return schedule(new OfflineAudioContext(1, 44100, 44100), data, 0, 0, 1, Infinity, { only: hearing() }).notes.map(note => note.staff);
    }""")
    page.select_option("#practiceHear", "staff:0:1")
    check("the right hand alone plays only the upper staff", staves() == [1, 1, 1, 1], staves())
    page.select_option("#practiceHear", "staff:0:2")
    check("and the left hand the lower", staves() == [2, 2], staves())
    page.click("#rewind")
    page.click("#play")
    wait_playing(page, True)
    check("Play sounds that hand alone", page.get_attribute("#play", "data-notes") == "2", page.get_attribute("#play", "data-notes"))
    page.click("#play")
    wait_playing(page, False)
    page.select_option("#practiceHear", "all")
    page.select_option("#countIn", "1")
    page.click("#rewind")
    page.click("#play")
    wait_playing(page, True)
    lead = page.evaluate("() => player.cycles[0].zero - player.audio.currentTime")
    check("a bar counted in comes before the music: four beats at 100", 2.2 < lead < 2.8, lead)
    page.wait_for_function("() => document.querySelector('#waitState').textContent.startsWith('Count in')")
    check("and the count is shown", page.inner_text("#waitState").startswith("Count in"), page.inner_text("#waitState"))
    page.click("#play")
    wait_playing(page, False)
    page.select_option("#countIn", "0")
    select_notes(page, 1)
    page.keyboard.press("a")
    select_notes(page, 2)
    page.keyboard.press("b")
    check("A and B set the loop's ends", page.evaluate("() => [playState.loop.first, playState.loop.last, playState.looping]") == [page.locator("#pages g.note").nth(1).get_attribute("id"), page.locator("#pages g.note").nth(2).get_attribute("id"), True])
    check("and turn the loop on in both places", page.get_attribute("#practiceLoop", "aria-pressed") == "true" and page.get_attribute("#loop", "aria-pressed") == "true" and page.locator(".loopMarker").count() == 2)
    page.click("#practiceLoop")
    check("which turn it off together", page.get_attribute("#loop", "aria-pressed") == "false")
    page.locator("#practiceSpeed").fill("50")
    check("the speed slider slows the tempo shown", page.inner_text("#tempoValue") == "50" and page.inner_text("#practiceSpeedValue") == "50%")
    page.locator("#practiceSpeed").fill("100")
    page.keyboard.press("Escape")
    waits = page.locator("#waitFor option").all_inner_texts()
    check("playback can wait for the whole piano or one hand", waits == ["Nobody", "Piano", "Piano, right hand", "Piano, left hand"], waits)
    page.select_option("#waitFor", "staff:0:1")
    page.wait_for_function("() => practice.midi === 'ready'")
    check("it says the MIDI keyboard is ready", "MIDI keyboard ready" in page.inner_text("#waitState"), page.inner_text("#waitState"))
    box = page.locator("#waitState").bounding_box()
    check("where it can be seen, as the practice tools wrap to fit", box is not None and box["x"] + box["width"] <= page.viewport_size["width"], box)
    check("and the bar under the score names what's chosen, with no sentence of keys", page.inner_text("#toolLabel") in ("", "Selected") or page.inner_text("#toolLabel").endswith("notes selected"), page.inner_text("#toolLabel"))
    page.click("#rewind")
    page.keyboard.press(" ")
    page.wait_for_function("() => practice.follower?.arrived")
    check("Play waits at the first of your notes", page.inner_text("#waitState") == "Play C5" and page.locator("#pages g.awaited").count() == 1, page.inner_text("#waitState"))
    check("and the keyboard shows it", page.evaluate("() => [...document.querySelectorAll('#pianoKeys .key.expected')].map(key => key.dataset.midi)") == ["72"])
    page.wait_for_timeout(400)
    check("it doesn't move on while it waits", page.evaluate("() => followerPlace()") == 0)
    page.evaluate("() => press(74)")
    check("a wrong note is named", page.inner_text("#waitState").startswith("That was D5"), page.inner_text("#waitState"))
    page.evaluate(COUNT_SOUNDS)
    page.evaluate("() => press(72)")
    page.wait_for_function("() => practice.follower?.index === 1 && practice.follower.arrived")
    check("the right one on a MIDI keyboard plays on to the next", page.inner_text("#waitState") == "Play D5", page.inner_text("#waitState"))
    made = page.evaluate("() => made")
    check("the note played and the left hand playing along are both the piano's recordings", made["oscillators"] == 0 and made["recordings"] >= 2, made)
    page.locator('#pianoKeys [data-midi="74"]').dispatch_event("pointerdown")
    page.wait_for_timeout(300)
    check("and so does the keyboard below", page.evaluate("() => practice.follower?.index") == 2, page.evaluate("() => practice.follower?.index"))
    if shots:
        page.screenshot(path=str(shots / "practice.png"))
    page.keyboard.press(" ")
    wait_playing(page, False)
    check("Space stops waiting", page.evaluate("() => practice.follower") is None and page.locator("#pages g.awaited").count() == 0)
    check("and nothing was written", len([note for note in saved_score(base, score_id).iter("note") if note.find("pitch") is not None]) == 6)
    page.select_option("#waitFor", "off")
    page.close()


def test_a_practice_loop_plays_from_a(context, base: str, created: list[str]) -> None:
    """In Practice an A–B loop is played from A, whichever note was chosen last and wherever it stopped."""
    page = context.new_page()
    written_melody(page, base, created, bars=4, tune="cdefgabc")
    page.wait_for_function("() => playState.data && playState.data.notes.length === 8")
    page.keyboard.press("Alt+p")
    page.select_option("#countIn", "0")
    notes = page.locator("#pages g.note")
    start = lambda: page.evaluate("() => player.cycles[0].from")
    select_notes(page, 2)
    page.keyboard.press("a")
    select_notes(page, 5)
    page.keyboard.press("b")
    check("with B set on the note just chosen, the counter says Play starts at A", page.input_value("#beatCounter") == "1.3", page.input_value("#beatCounter"))
    page.keyboard.press(" ")
    wait_playing(page, True)
    check("and Space plays the loop from A, not from B", start() == 2, start())
    page.wait_for_timeout(400)
    page.keyboard.press(" ")
    wait_playing(page, False)
    page.click("#play")
    wait_playing(page, True)
    check("stopped partway and played again, it starts from A again", start() == 2, start())
    page.click("#play")
    wait_playing(page, False)
    select_notes(page, 4)
    page.click("#play")
    wait_playing(page, True)
    check("and so it does with a note inside the loop chosen", start() == 2, start())
    page.click("#play")
    wait_playing(page, False)
    page.select_option("#countIn", "1")
    page.click("#play")
    wait_playing(page, True)
    lead = page.evaluate("() => player.cycles[0].zero - player.audio.currentTime")
    check("a bar counted in leads up to A, on its third beat: two beats at 100", 1.1 < lead < 1.6, lead)
    page.click("#play")
    wait_playing(page, False)
    page.select_option("#countIn", "0")
    page.locator("#practiceSpeed").fill("80")
    page.click("#speedSteps")
    page.click("#play")
    wait_playing(page, True)
    page.wait_for_function("() => player.cycles.length >= 2", timeout=10000)
    cycles = page.evaluate("() => [player.cycles[0].from, player.cycles[1].from, player.speed]")
    check("each time round starts at A again, a little faster when stepping up", cycles[:2] == [2, 2] and cycles[2] > 0.8, cycles)
    page.click("#play")
    wait_playing(page, False)
    page.click("#speedSteps")
    check("and stopped, the speed goes back to where it started", page.evaluate("() => playState.speed") == 0.8, page.evaluate("() => playState.speed"))
    page.locator("#practiceSpeed").fill("100")
    page.select_option("#waitFor", "part:0")
    select_notes(page, 5)
    page.keyboard.press(" ")
    page.wait_for_function("() => practice.follower?.arrived")
    check("waiting for you, it waits first at A's note", page.inner_text("#waitState") == "Play E5", page.inner_text("#waitState"))
    page.keyboard.press(" ")
    wait_playing(page, False)
    page.select_option("#waitFor", "off")
    page.keyboard.press("Alt+w")
    select_notes(page, 5)
    page.wait_for_function("() => $('beatCounter').value === '2.2'")
    page.click("#play")
    wait_playing(page, True)
    check("in Write, Play still starts from the selected note inside the loop", start() == 5, start())
    page.click("#play")
    wait_playing(page, False)
    page.click("#loop")
    page.close()


def test_practice_details(context, base: str, shots: Path | None, created: list[str]) -> None:
    """A count-in comes in on the music's own beat, waiting for you says how each note fell, and a loop can speed up."""
    page = context.new_page()
    page.add_init_script("""
        window.fakeMidi = { inputs: new Map([["key", { type: "input", state: "connected" }]]), onstatechange: null };
        navigator.requestMIDIAccess = async () => window.fakeMidi;
        window.press = number => window.fakeMidi.inputs.get("key").onmidimessage({ data: [0x90, number, 90] });
        window.lift = number => window.fakeMidi.inputs.get("key").onmidimessage({ data: [0x80, number, 0] });
    """)
    page.goto(base)
    page.click("#blankOpen")
    more_instruments(page)
    page.fill("#newChooser input", "treble")
    page.click('#newChooser [data-instrument="treble"] button')
    page.click("#blankNext")
    page.fill("#blankBars", "2")
    page.select_option("#blankPickup", "4")
    page.click("#blankDone")
    page.wait_for_selector("#pages svg")
    score_id = page.evaluate("() => scoreId")
    created.append(score_id)
    page.click('#modeSwitch [data-mode="write"]')  # The mode an earlier test left is kept.
    if not page.evaluate("() => editor.on"):
        page.keyboard.press("n")
    page.keyboard.press("5")
    page.keyboard.type("cdefg", delay=0)
    settle(page)
    page.keyboard.press("Escape")
    settle(page)
    page.keyboard.press("Escape")
    page.wait_for_function("() => playState.data && playState.data.notes.length === 5")
    page.click('#modeSwitch [data-mode="practice"]')
    lead = lambda: page.evaluate("() => player.cycles[0].zero - player.audio.currentTime")
    counted = {}
    for choice in ("1", "1w"):
        page.select_option("#countIn", choice)
        page.click("#rewind")
        page.click("#play")
        wait_playing(page, True)
        counted[choice] = lead()
        page.click("#play")
        wait_playing(page, False)
    check("before a pickup a bar counted in is the beats it's missing, 1 2 3", 1.6 < counted["1"] < 2.1, counted)
    check("or a whole bar, then those beats", 4.0 < counted["1w"] < 4.5, counted)
    check("and stopping during the count takes it away", page.inner_text("#waitState") == "")
    select_notes(page, 3)
    page.select_option("#countIn", "1")
    page.click("#play")
    wait_playing(page, True)
    check("from a note on the third beat, the count is the two beats before it", 1.0 < lead() < 1.5, lead())
    page.click("#play")
    wait_playing(page, False)
    page.select_option("#countIn", "0")

    # Waiting for you: each note's timing, against the moment the music reached it.
    page.select_option("#waitFor", "part:0")
    page.wait_for_function("() => practice.midi === 'ready'")
    page.click("#rewind")
    page.keyboard.press(" ")
    page.wait_for_function("() => practice.follower?.arrived")
    page.wait_for_timeout(500)
    page.evaluate("() => press(72)")
    page.wait_for_function("() => practice.follower?.index === 1")
    first = own_notes(saved_score(base, score_id))[0].get("id")
    check("a note played after the music reached it is late, and marked so", "Late by" in page.inner_text("#timingState") and page.locator(f"[id='{first}'].late").count() == 1, page.inner_text("#timingState"))
    page.evaluate("() => lift(72)")
    page.evaluate("() => press(74)")
    page.wait_for_function("() => practice.follower?.index === 2", timeout=5000)
    page.evaluate("() => lift(74)")
    check("one played before is early, and one let go at once is short", "1 early" in page.inner_text("#timingState") and "let go early" in page.inner_text("#timingState"), page.inner_text("#timingState"))
    if shots:
        page.screenshot(path=str(shots / "practice-timing.png"))
    page.keyboard.press(" ")
    wait_playing(page, False)
    check("the counts stay in view once it stops", page.is_visible("#timingState"))
    page.select_option("#waitFor", "off")

    # A loop round one note, 60% to 100% in steps of 20%.
    select_notes(page, 1)
    page.click("#practiceLoop")
    page.locator("#practiceSpeed").fill("60")
    page.click("#speedSteps")
    page.select_option("#speedStep", "20")
    page.select_option("#speedTarget", "100")
    page.click("#play")
    wait_playing(page, True)
    page.wait_for_function("() => document.querySelector('#practiceSpeedValue').textContent === '80%'", timeout=5000)
    page.wait_for_function("() => document.querySelector('#practiceSpeedValue').textContent === '100%'", timeout=5000)
    page.wait_for_timeout(1300)
    check("each time round the loop is faster, up to the speed chosen", page.inner_text("#practiceSpeedValue") == "100%")
    page.click("#play")
    wait_playing(page, False)
    check("and stopped, it goes back to where it started", page.inner_text("#practiceSpeedValue") == "60%")
    page.click("#speedSteps")
    page.click("#practiceLoop")
    page.locator("#practiceSpeed").fill("100")
    page.close()


def test_found_by_the_bug_hunt(context, base: str, created: list[str]) -> None:
    """Things the bug hunt over the instrument workspace found, each as a person would meet it."""
    page = context.new_page()
    page.add_init_script("""
        window.fakeMidi = { inputs: new Map([["key", { type: "input", state: "connected" }]]), onstatechange: null };
        navigator.requestMIDIAccess = async () => window.fakeMidi;
        window.press = number => window.fakeMidi.inputs.get("key").onmidimessage({ data: [0x90, number, 90] });
    """)
    score_id = open_blank(page, base, created, bars=8, staff="piano")
    page.click('#modeSwitch [data-mode="write"]')
    if not page.evaluate("() => editor.on"):
        page.keyboard.press("n")
    page.keyboard.press("5")
    page.keyboard.type("cdefgabc", delay=0)
    settle(page)
    page.keyboard.press("Escape")
    settle(page)
    select_notes(page, 5)
    command(page, "staccato")
    settle(page)
    check("Enter in the command palette runs its command and nothing else", 'new-system="yes"' not in fetch_text(base, f"/api/scores/{score_id}/score.musicxml") and len(list(saved_score(base, score_id).iter("staccato"))) == 1)
    page.keyboard.press("Escape")
    page.click('#modeSwitch [data-mode="practice"]')
    page.select_option("#waitFor", "part:0")
    page.click("#rewind")
    page.keyboard.press(" ")
    page.wait_for_function("() => practice.follower?.arrived")
    press(page, "Control+z")
    page.wait_for_timeout(300)
    check("an undo while playback waits for you keeps the notes it waits for marked", page.locator("#pages g.awaited").count() >= 1)
    page.keyboard.press(" ")
    wait_playing(page, False)
    page.select_option("#waitFor", "off")
    page.click('#modeSwitch [data-mode="write"]')
    post_json(base, f"/api/scores/{score_id}/parts", {"action": "add", "names": ["violin", "guitar"]})
    page.reload()
    page.wait_for_selector("#pages svg")
    page.keyboard.press("Control+Shift+P")
    page.fill("#commandInput", "work with violin")
    offered = page.get_attribute("#commandList li:first-child", "aria-disabled")
    page.keyboard.press("Enter")
    check("the palette's instruments and practice commands can be run", offered == "false" and page.inner_text("#partName") == "Violin", (offered, page.inner_text("#partName")))
    page.click('#modeSwitch [data-mode="practice"]')
    page.select_option("#practiceHear", "part:1")
    page.click("#inspectorToggle")
    check("the inspector's button in Practice shows the inspector, in Write", page.evaluate("() => currentMode()") == "write" and page.is_visible("#inspector"))
    page.click('#modeSwitch [data-mode="read"]')
    page.keyboard.press("F6")
    check("and F6 in Read shows the library beside the score, in Write", page.evaluate("() => currentMode()") == "write" and page.is_visible("#library"))
    page.click('#modeSwitch [data-mode="practice"]')
    page.evaluate("() => { choosePart(0); $('partRemove').click(); }")
    settle(page)
    page.wait_for_function("() => score.parts.length === 2")
    check("removing the instrument above the one heard keeps hearing that one", page.evaluate("() => practice.hear") == "part:0" and page.evaluate("() => score.parts[0]") == "Violin", page.evaluate("() => [practice.hear, score.parts]"))

    # Playback: a count-in isn't heard again when the speed changes, and Stop before it starts stops it.
    page.select_option("#practiceHear", "all")
    page.select_option("#countIn", "1")
    page.click("#rewind")
    page.click("#play")
    wait_playing(page, True)
    page.wait_for_timeout(2600)
    page.locator("#practiceSpeed").fill("80")
    page.wait_for_function("() => player?.cycles.length")
    lead = page.evaluate("() => player.cycles[0].zero - player.audio.currentTime")
    check("a new speed while playing carries on without counting in again", lead < 0.5, lead)
    page.click("#play")
    wait_playing(page, False)
    page.select_option("#countIn", "0")
    page.locator("#practiceSpeed").fill("100")
    page.route("**/playback", lambda route: (page.wait_for_timeout(300), route.continue_()))
    page.click("#play")
    page.click("#play")
    page.wait_for_timeout(800)
    check("Play and Stop at once leave nothing playing", page.evaluate("() => player === null && practice.follower === null") and page.get_attribute("#play", "aria-pressed") == "false")
    page.unroute("**/playback")

    page.close()

    # Read: the end of the score is the end.
    reader = context.new_page()
    reader.set_viewport_size({"width": 700, "height": 900})
    long_id = open_blank(reader, base, created, bars=60, staff="piano")
    reader.click('#modeSwitch [data-mode="read"]')
    reader.evaluate("() => setZoom('width')")  # A page taller than the window, read down before it's turned.
    reader.keyboard.press("End")
    reader.wait_for_timeout(200)
    places = []
    for _ in range(5):
        reader.keyboard.press(" ")
        places.append(reader.evaluate("() => [$('desk').scrollLeft, $('desk').scrollTop]"))
    check("Space at the bottom of the last page stays there", places[-1][1] > 0 and places[-1] == places[-2], places)
    reader.evaluate("() => closeScore()")
    check("a score closed in Read leaves the library to open another", reader.is_visible("#library") and reader.is_visible("#blankOpen"))
    reader.evaluate("() => setMode('write')")
    reader.close()

    # A line over a page break stays clickable when only the second page is drawn again.
    pages = context.new_page()
    two = open_blank(pages, base, created, bars=120, staff="treble")
    pages.keyboard.press("7")
    pages.keyboard.type("cd" * 60, delay=0)
    settle(pages)
    pages.keyboard.press("Escape")
    settle(pages)
    ends = pages.evaluate("""() => {
        const drawn = [...document.querySelectorAll('#pages > .page')];
        return [[...drawn[0].querySelectorAll('g.note')].at(-1).id, drawn[1].querySelector('g.note').id, [...drawn[1].querySelectorAll('g.note')].at(-1).id];
    }""")
    pages.evaluate("ids => enqueue(() => send('marks', { action: 'pedal', notes: [ids[0], ids[1]], name: 'line' }))", ends)
    settle(pages)
    pages.evaluate("id => enqueue(() => send(`notes/${id}`, { action: 'repitch', step: 'F' }))", ends[2])
    settle(pages)
    check("a line over a page break is named on both pages after the second is drawn again", pages.evaluate("() => [...document.querySelectorAll('#pages g.pedal')].every(piece => piece.dataset.mark)"))
    pages.close()

    # Each instrument's own key, in the inspector.
    keys = context.new_page()
    trumpet = open_blank(keys, base, created, bars=2, staff="trumpet")
    keys.keyboard.press("Escape")
    post_json(base, f"/api/scores/{trumpet}/parts", {"action": "add", "names": ["piano"]})
    keys.reload()
    keys.wait_for_selector("#pages svg")
    keys.click('#modeSwitch [data-mode="write"]')
    piano_rest = keys.evaluate("() => document.querySelector('#pages g.measure').querySelectorAll(':scope > g.staff')[1].querySelector('g.mRest, g.rest').id")
    click_on(keys, keys.locator(f"[id='{piano_rest}']"))
    settle(keys)
    said = keys.inner_text('#measureGroups .group[data-group="keys"] .current')
    check("the inspector names the piano's key, not the trumpet's above it", said == "C major", said)
    keys.close()


def test_phone(context, base: str, shots: Path | None, created: list[str]) -> None:
    page = context.new_page()
    page.set_viewport_size({"width": 390, "height": 800})
    page.goto(base)
    new_score(page, bars=4)
    score_id = page.evaluate("() => scoreId")
    created.append(score_id)
    page.locator("#pitches button").first.click()
    settle(page)
    check("note buttons work on a phone", pitched(read_notes(base, score_id)) == ["C5"])
    overflow = page.evaluate("() => document.documentElement.scrollWidth - document.documentElement.clientWidth")
    check("nothing overflows at phone width", overflow == 0, overflow)
    size = page.locator("#pages g.note").first.bounding_box()
    check("notes are big enough to tap on a phone", size["width"] >= 8, size["width"])
    if shots:
        page.screenshot(path=str(shots / "phone.png"))
    page.keyboard.press("Escape")
    for mode in ("read", "practice"):
        page.click(f'#modeSwitch [data-mode="{mode}"]')
        overflow = page.evaluate("() => document.documentElement.scrollWidth - document.documentElement.clientWidth")
        check(f"{mode.title()} fits a phone", overflow == 0 and page.is_visible("#pages svg") and page.is_visible("#play"), overflow)
        if mode == "read":
            right = page.evaluate("() => document.querySelector('#pages .page').getBoundingClientRect().right")
            check("Read fits the page in a phone's width", right <= 390, right)
        if shots:
            page.screenshot(path=str(shots / f"phone-{mode}.png"))
    page.click('#modeSwitch [data-mode="write"]')
    page.click("#libraryToggle")
    check("on a phone the library opens over the score", page.is_visible("#library"))
    page.click("#libraryToggle")
    # A guitar's note high on the neck is brought into view on a phone's short fretboard.
    page.goto(base)
    new_score(page, "guitar-tab", bars=2)
    created.append(page.evaluate("() => scoreId"))
    page.evaluate("() => enqueue(() => send(`notes/${editor.cursor}`, { action: 'write', type: 'quarter', dots: 0, midi: 79 }))")
    settle(page)
    page.keyboard.press("Escape")
    settle(page)
    show_instrument(page)
    page.wait_for_function("() => playState.data !== null")
    page.evaluate("() => select(allEvents()[0].id)")
    settle(page)
    seen = page.evaluate("""() => {
        const spot = document.querySelector('#fretboard .spot.chosen'), panel = document.getElementById('fretboardPanel');
        const box = spot.getBoundingClientRect(), view = panel.getBoundingClientRect();
        return [Number(spot.dataset.stop), box.left >= view.left && box.right <= view.right];
    }""")
    check("a guitar note high on the neck is brought into view on a phone", seen == [15, True], seen)
    page.evaluate("() => showInspector(true)")
    overflow = page.evaluate("() => document.documentElement.scrollWidth - document.documentElement.clientWidth")
    check("and the guitarist's box fits a phone", overflow == 0 and page.is_visible("#stringButtons"), overflow)
    if shots:
        page.screenshot(path=str(shots / "phone-guitar.png"))
    page.close()


def test_recognized(page, base: str, shots: Path | None, created: list[str]) -> None:
    page.goto(base)
    page.set_input_files("#file", jazz_chart())
    page.wait_for_selector("#pages svg", timeout=120000)
    score_id = page.evaluate("() => scoreId")
    created.append(score_id)
    page.wait_for_selector(".box")
    boxes = page.locator(".box").count()
    chords = json.loads(fetch_text(base, f"/api/scores/{score_id}"))["chords"]
    check("a recognized sheet shows its chord boxes", boxes == len(chords) and boxes > 0, boxes)
    sheet = page.locator("#images img").first.bounding_box()
    space = page.evaluate("() => staffLines(document.querySelector('#pages g.staff')).step * 2")
    check("a sheet wider than it's tall goes across the top, and the score keeps the window's width", page.evaluate("() => $('original').classList.contains('across')") and sheet["width"] > 400 and space > 9, (sheet["width"], space))
    click_on(page, page.locator("#pages g.note").first)
    menu(page, "Add", "Measures", "Insert one measure before selection")
    settle(page)
    after = json.loads(fetch_text(base, f"/api/scores/{score_id}"))["chords"]
    check("adding a bar keeps every chord linked to its box", sum(chord["box"] is not None for chord in after) == len(chords))
    check("chord boxes survive on the page", page.locator(".box").count() == boxes)
    check("chords after the new bar moved along", after[0]["measure"] == chords[0]["measure"] + 1, (chords[0]["measure"], after[0]["measure"]))
    if shots:
        page.screenshot(path=str(shots / "recognized.png"), full_page=True)
    size = page.viewport_size
    page.set_viewport_size({"width": 390, "height": 844})
    page.click('#modeSwitch [data-mode="read"]')
    page.wait_for_timeout(200)
    check("on a phone, Read shows a sheet read from a photo without scrolling the window sideways", page.evaluate("() => document.documentElement.scrollWidth <= innerWidth") and page.is_hidden("#original"))
    if shots:
        page.screenshot(path=str(shots / "phone-read-recognized.png"))
    page.click('#modeSwitch [data-mode="write"]')
    page.set_viewport_size(size)


def png(width: int, height: int, dark_rows: range | tuple = ()) -> bytes:
    """A grey picture, white but for the rows given, made without an imaging library."""
    rows = b"".join(b"\x00" + (b"\x00" if y in dark_rows else b"\xff") * width for y in range(height))

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    header = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")


def photo(name: str, blank: bool = False) -> dict:
    """A photo to open: five staff lines, or nothing on it at all."""
    return {"name": name, "mimeType": "image/png", "buffer": png(480, 320, () if blank else tuple(range(120, 200, 16)))}


@contextmanager
def slow_reader(seconds: float):
    """Serve the app on a port of its own, with a stand-in that reads a page in this many seconds.

    The real reader takes the fixture's page in a few seconds, too quickly to see the screens shown
    while a sheet waits or is read, and too quickly to cancel. Its scores live in a folder of their
    own, removed afterwards.
    """
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    work = Path(tempfile.mkdtemp(prefix="xrnsheet-e2e-"))
    command = [str(ROOT / ".venv" / "bin" / "python"), str(ROOT / "tests" / "reading_stand_in.py"), "--seconds", str(seconds), "--port", str(port), "--jobs", str(work / "jobs"), "--reader", str(work / "reader")]
    server = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    base = f"http://127.0.0.1:{port}"
    try:
        for _ in range(300):
            try:
                urllib.request.urlopen(f"{base}/api/scores").close()
                break
            except OSError:
                time.sleep(0.1)
        yield base
    finally:
        server.terminate()  # It stops the page it's reading as it goes.
        try:
            server.wait(20)
        except subprocess.TimeoutExpired:
            server.kill()
        shutil.rmtree(work, ignore_errors=True)


def listed(base: str) -> dict[str, dict]:
    return {sheet["id"]: sheet for sheet in json.loads(fetch_text(base, "/api/scores"))}


def test_reading_leaves_the_window_free(page, shots: Path | None) -> None:
    """A sheet being read used to take the whole window, with a spinner and no way out: no library,
    no F6, no Cancel, no time, and a second sheet waited unseen behind it. One that failed was told
    of only in a line that went with the next thing done."""
    with slow_reader(10) as base:
        page.goto(base)
        page.set_input_files("#file", files=[photo("first page.png")])
        page.wait_for_selector("#busy:not([hidden])")
        first = page.evaluate("() => scoreId")
        page.wait_for_function("() => /^\\d+:\\d\\d$/.test(document.getElementById('readingTime')?.textContent ?? '')", timeout=5000)
        check("a sheet being read says which it is, how long it has taken, and can be cancelled", page.inner_text("#readingName") == "first page.png" and page.is_visible("#readingCancel"), page.inner_text("#readingTime"))
        check("and the library's button is there", page.is_visible("#libraryToggle"))
        page.keyboard.press("F6")
        tile = lambda score_id: page.locator(f'#historyList a[data-score="{score_id}"]')
        page.wait_for_selector(f'#historyList a[data-score="{first}"]', timeout=5000)
        check("F6 shows the library beside it, listing it as being read", page.is_visible("#library") and "Reading" in tile(first).inner_text(), tile(first).inner_text())

        page.set_input_files("#file", files=[photo("second page.png")])
        page.wait_for_function("id => scoreId && scoreId !== id && !document.getElementById('busy').hidden", arg=first)
        second = page.evaluate("() => scoreId")
        page.wait_for_function("id => /ahead/.test(document.querySelector(`#historyList a[data-score='${id}']`)?.textContent ?? '')", arg=second, timeout=5000)
        check("a second sheet says it waits its turn, and behind how many", page.inner_text("#busyText") == "Waiting: 1 sheet ahead" and "1 sheet ahead" in tile(second).inner_text(), page.inner_text("#busyText"))
        if shots:
            page.screenshot(path=str(shots / "reading-two-sheets.png"))
        page.keyboard.press("F6")  # Opening the second folded the library away, as opening a score does.
        page.wait_for_selector("#library", state="visible")
        page.locator(f'.jobTile:has(a[data-score="{second}"]) .actions button', has_text="Cancel").click()
        page.wait_for_selector(f'#historyList a[data-score="{second}"]', state="detached", timeout=5000)
        check("Cancel on its tile takes it away, here and on the server", second not in listed(base) and page.evaluate("() => document.body.classList.contains('atHome')"))

        other = post_json(base, "/api/scores/blank", {"measures": 4, "title": "Something else"})["id"]
        page.evaluate("drawHistory()")
        tile(other).click()
        page.wait_for_selector("#pages svg")
        check("another score can be opened and used while the first is read", page.evaluate("() => scoreId") == other and listed(base)[first]["status"] == "processing")
        page.click("#brand")
        check("the logo goes back to the library", page.evaluate("() => document.body.classList.contains('atHome')") and "Reading" in tile(first).inner_text())

        page.wait_for_selector("#toast:not([hidden])", timeout=30000)
        check("a sheet read meanwhile says so when it's done", "has been read" in page.inner_text("#toastText") and page.inner_text("#toastAction") == "Open", page.inner_text("#toastText"))
        page.click("#toastAction")
        page.wait_for_selector("#pages svg")
        check("and opens from there", page.evaluate("() => scoreId") == first and page.is_hidden("#busy"))
        check("a sheet whose reading found no title is called after its file, not Untitled score", page.inner_text("#scoreName") == "First page", page.inner_text("#scoreName"))

        page.set_input_files("#file", files=[photo("blank.png", blank=True)])
        page.wait_for_selector("#busy:not([hidden])")
        failed = page.evaluate("() => scoreId")
        page.click("#readingLibrary")
        page.wait_for_selector(f'.jobTile[data-state="failed"] a[data-score="{failed}"]', timeout=30000)
        check("a sheet that couldn't be read stays in the library, saying why", "No staves" in tile(failed).inner_text() and page.locator(f'.jobTile:has(a[data-score="{failed}"]) .actions button').all_inner_texts() == ["Try again", "Remove"], tile(failed).inner_text())
        check("and says so wherever the window is", "couldn't be read" in page.inner_text("#toastText"), page.inner_text("#toastText"))
        if shots:
            page.screenshot(path=str(shots / "reading-failed.png"))
        tile(failed).click()
        page.wait_for_selector("#readingRemove:not([hidden])")
        check("opened, it says why, with Try again and Remove", "No staves" in page.inner_text("#busyText") and page.is_visible("#readingRetry") and page.is_hidden("#readingCancel"))
        page.click("#readingRemove")
        page.wait_for_selector(f'#historyList a[data-score="{failed}"]', state="detached", timeout=5000)
        check("Remove takes it away", failed not in listed(base))

        page.set_input_files("#file", files=[photo("third page.png")])
        page.wait_for_selector("#readingCancel:not([hidden])")
        third = page.evaluate("() => scoreId")
        page.wait_for_function("() => /^\\d+:\\d\\d$/.test(document.getElementById('readingTime').textContent)", timeout=5000)
        page.click("#readingCancel")
        page.wait_for_function("() => document.body.classList.contains('atHome')", timeout=15000)
        check("Cancel where it's shown stops it and goes back to the library", third not in listed(base) and page.locator(f'#historyList a[data-score="{third}"]').count() == 0)


def test_photos_opened_together_are_one_score(page) -> None:
    """Only the first of several files chosen or dropped was opened, and the rest were dropped without a
    word, so a piece photographed page by page couldn't be one score."""
    page_photo = lambda name, width: {"name": name, "mimeType": "image/png", "buffer": png(width, 320, tuple(range(120, 200, 16)))}
    widths = lambda: page.evaluate("() => [...document.querySelectorAll('.imageBox img')].map(image => image.naturalWidth)")
    with slow_reader(0.2) as base:
        page.goto(base)
        page.set_input_files("#file", files=[page_photo("etude page 10.png", 490), page_photo("etude page 2.png", 482), page_photo("etude page 1.png", 481)])
        page.wait_for_selector("#pages svg", timeout=30000)
        page.wait_for_function("() => document.querySelectorAll('.imageBox img').length === 3 && [...document.querySelectorAll('.imageBox img')].every(image => image.naturalWidth)")
        check("photos chosen together are read as the pages of one score", len(listed(base)) == 1 and page.inner_text("#scoreName") == "Etude page 1", (len(listed(base)), page.inner_text("#scoreName")))
        check("in the order of their names, page 2 before page 10", widths() == [481, 482, 490], widths())

        page.goto(base)
        page.evaluate("""async pages => {
            const dropped = new DataTransfer();
            for (const [name, bytes] of pages) dropped.items.add(new File([new Uint8Array(bytes)], name, { type: "image/png" }));
            document.body.dispatchEvent(new DragEvent("drop", { dataTransfer: dropped, bubbles: true, cancelable: true }));
        }""", [["dropped b.png", list(png(484, 320, tuple(range(120, 200, 16))))], ["dropped a.png", list(png(483, 320, tuple(range(120, 200, 16))))]])
        page.wait_for_function("() => document.querySelectorAll('.imageBox img').length === 2 && [...document.querySelectorAll('.imageBox img')].every(image => image.naturalWidth)", timeout=30000)
        check("and so are photos dropped together", len(listed(base)) == 2 and widths() == [483, 484], widths())
        # The library listed it as being read, and asks again until it's told otherwise.
        page.wait_for_function("() => !sheets.some(sheet => sheet.status === 'processing')")


def test_failed_requests_say_so(context, base: str, created: list[str]) -> None:
    """A plain-text 500 showed "Unexpected token 'I', "Internal S"... is not valid JSON", a server that
    had gone showed "Failed to fetch", an upload that went wrong said nothing once its toast had gone,
    and a sheet the server didn't answer about stopped being asked about, its spinner turning for ever.

    A page of its own, as the failures it asks for are logged as errors, which the others count."""
    page = context.new_page()
    try:
        score_id = post_json(base, "/api/scores/blank", {"measures": 2, "title": "Faults"})["id"]
        created.append(score_id)
        page.goto(f"{base}/#{score_id}")
        page.wait_for_selector("#pages svg")
        retitle = lambda title: (menu(page, "File", "Title and composer…"), page.fill("#titleInput", title), page.click("#projectDialog button[type=submit]"), settle(page))
        page.route("**/title", lambda route: route.fulfill(status=500, body="Internal Server Error", content_type="text/plain"))
        retitle("Faults two")
        check("a fault answered in plain text says the edit didn't work", page.inner_text("#message") == "That didn't work.", page.inner_text("#message"))
        page.unroute("**/title")
        page.route("**/title", lambda route: route.abort())
        retitle("Faults three")
        check("and a server that doesn't answer says so", page.inner_text("#message") == "xrnsheet isn't answering.", page.inner_text("#message"))
        page.unroute("**/title")

        page.route("**/api/scores", lambda route: route.fulfill(status=500, body="Internal Server Error", content_type="text/plain") if route.request.method == "POST" else route.continue_())
        page.set_input_files("#file", files=[photo("page one.png")])
        page.wait_for_function("() => !document.getElementById('message').hidden && /page one/.test(document.getElementById('message').textContent)")
        page.wait_for_timeout(5500)  # Past the toast saying it's being opened.
        check("an upload that fails stays said, with the file's name", page.is_visible("#message") and page.inner_text("#message") == "page one.png: That didn't work.", page.inner_text("#message"))
        page.unroute("**/api/scores")

        unanswered = [2]
        page.route(f"**/api/scores/{score_id}", lambda route: (unanswered.__setitem__(0, unanswered[0] - 1), route.abort()) if unanswered[0] > 0 else route.continue_())
        page.goto(base)
        page.evaluate("id => { location.hash = id; }", score_id)
        page.wait_for_function("() => /isn't answering/.test(document.getElementById('message').textContent)")
        page.wait_for_function("id => scoreId === id && score !== null", arg=score_id, timeout=15000)
        check("a score the server didn't answer about is asked for again until it does", page.is_visible("#pages") and page.is_hidden("#message") and unanswered[0] == 0, page.inner_text("#message"))
    finally:
        page.close()


def on_the_sheet(page, x: float, y: float) -> tuple[float, float]:
    """Where a point of the original's first page, in its own pixels, is in the window."""
    spot = page.evaluate("""([x, y]) => {
        const image = document.querySelector('.imageBox img'), box = image.getBoundingClientRect();
        return { x: box.left + x / image.naturalWidth * box.width, y: box.top + y / image.naturalHeight * box.height };
    }""", [x, y])
    return spot["x"], spot["y"]


def box_in_sight(page, index: int) -> bool:
    return page.evaluate("""index => {
        const box = document.querySelector(`.box[data-index="${index}"]`).getBoundingClientRect(), area = document.getElementById('images').getBoundingClientRect();
        return box.left >= area.left && box.right <= area.right && box.top >= area.top && box.bottom <= area.bottom;
    }""", index)


def test_the_original_sheet(page, base: str, shots: Path | None, created: list[str]) -> None:
    """The original was a fixed picture about 340 pixels across: no zoom, a box on it did nothing, and a
    chord the reader missed, the biggest loss on a handwritten chart, couldn't be added from it."""
    page.goto(base)
    page.set_input_files("#file", jazz_chart())
    page.wait_for_selector("#pages svg", timeout=120000)
    score_id = page.evaluate("() => scoreId")
    created.append(score_id)
    page.wait_for_selector(".box")
    page.wait_for_function("() => sheetPlaces[1]?.length > 0")
    chords = json.loads(fetch_text(base, f"/api/scores/{score_id}"))["chords"]
    width = lambda: page.evaluate("() => document.querySelector('.imageBox').getBoundingClientRect().width")
    fitted = width()
    sheet = page.locator("#images").bounding_box()
    page.mouse.move(sheet["x"] + sheet["width"] / 2, sheet["y"] + sheet["height"] / 2)
    page.keyboard.down("Control")
    page.mouse.wheel(0, -400)
    page.keyboard.up("Control")
    check("Ctrl and the wheel zoom the original", width() > fitted * 1.5 and page.inner_text("#originalFit").endswith("%"), (fitted, width(), page.inner_text("#originalFit")))
    page.mouse.dblclick(sheet["x"] + sheet["width"] / 2, sheet["y"] + sheet["height"] / 2)
    check("a double-click fits it in again", abs(width() - fitted) < 1 and page.inner_text("#originalFit") == "Fit")
    x, y = on_the_sheet(page, chords[4]["box"][0], chords[4]["box"][3] + 40)  # On the staff below the chord.
    page.mouse.dblclick(x, y)
    page.wait_for_timeout(100)
    check("and zooms in on the place double-clicked", width() > fitted * 2 and page.evaluate("() => sheetZoom") == 3, width())
    scrolled = page.evaluate("() => [document.getElementById('images').scrollLeft, document.getElementById('images').scrollTop]")
    page.mouse.move(sheet["x"] + 200, sheet["y"] + 60)
    page.mouse.down()
    page.mouse.move(sheet["x"] + 300, sheet["y"] + 40, steps=5)
    page.mouse.up()
    moved = page.evaluate("() => [document.getElementById('images').scrollLeft, document.getElementById('images').scrollTop]")
    check("dragging moves about it", moved[0] < scrolled[0] - 50 and moved[1] > scrolled[1] + 10 and page.is_hidden("#editor"), (scrolled, moved))

    far = len(chords) - 1
    page.locator(f'#pages g.harm[data-index="{far}"]').evaluate("element => element.scrollIntoView({ block: 'center' })")
    click_on(page, page.locator(f'#pages g.harm[data-index="{far}"]'))
    check("choosing a chord in the score brings its box into sight on the zoomed original", page.locator(f'.box.active[data-index="{far}"]').count() == 1 and box_in_sight(page, far))
    page.keyboard.press("Escape")
    page.click("#originalFit")
    page.click('.box[data-index="1"]')
    page.wait_for_selector("#editor:not([hidden])")
    check("a box clicked on the original opens its chord in the score to change", page.input_value("#chordInput") == chords[1]["text"] and page.evaluate("() => selectedChord") == 1 and page.locator('.box.active[data-index="1"]').count() == 1)
    page.keyboard.press("Escape")

    missed = chords[4]
    page.click(f'.box[data-index="{missed["index"]}"]')
    page.click("#chordDelete")
    settle(page)
    check("(a chord removed, as if the reader had missed it)", len(json.loads(fetch_text(base, f"/api/scores/{score_id}"))["chords"]) == len(chords) - 1)
    unit = json.loads(fetch_text(base, f"/api/scores/{score_id}/source/1/layout"))["lines"][0]["unit"]
    left, top, right, bottom = missed["box"]
    x, y = on_the_sheet(page, left + unit / 2, (top + bottom) / 2)  # As the reader places a chord: by its box's left edge.
    page.mouse.move(x, y)
    tag = page.inner_text("#sheetGhost .tag") if page.is_visible("#sheetGhost") else None
    check("the original shows where a chord clicked there goes, as a player counts it", tag == f"Add a chord: bar {missed['measure'] + 1}, beat 1", tag)
    if shots:
        page.screenshot(path=str(shots / "original-add-chord.png"))
    page.mouse.click(x, y)
    page.wait_for_selector("#editor:not([hidden])")
    page.keyboard.type(missed["text"])
    page.keyboard.press("Enter")
    settle(page)
    after = json.loads(fetch_text(base, f"/api/scores/{score_id}"))["chords"]
    back = [chord for chord in after if (chord["measure"], chord["onset"]) == (missed["measure"], missed["onset"])]
    # It's where the reader had read it, so it's that box again, and what the reader learns from counts it as read right.
    check("a click there and the chord typed writes it at that bar and beat, with its box", [chord["text"] for chord in back] == [missed["text"]] and back[0]["box"] == missed["box"] and page.locator(f'.box[data-index="{back[0]["index"]}"]').count() == 1, back)
    page.click("#undo")
    settle(page)
    check("and it's undone like any edit", len(json.loads(fetch_text(base, f"/api/scores/{score_id}"))["chords"]) == len(chords) - 1)

    room = lambda: page.locator("#original").bounding_box()
    before = room()
    page.click("#originalLarger")
    page.wait_for_timeout(100)
    larger = room()
    check("the original can be given more room", larger["height"] > before["height"] + 60 and page.get_attribute("#originalLarger", "aria-pressed") == "true", (before, larger))
    page.click("#originalLarger")
    grip = page.locator("#originalGrip").bounding_box()
    page.mouse.move(grip["x"] + grip["width"] / 2, grip["y"] + grip["height"] / 2)
    page.mouse.down()
    page.mouse.move(grip["x"] + grip["width"] / 2, grip["y"] + 120, steps=4)
    page.mouse.up()
    check("or have its edge dragged", room()["height"] > before["height"] + 80, (before, room()))
    check("and the score beside it is still fitted to what's left", page.input_value("#zoomChoice") == "width" and page.locator("#pages svg").first.bounding_box()["height"] > 100)
    page.click("#originalLarger")
    page.click("#originalLarger")  # Back to the usual room, for the tests after.
    page.evaluate("() => { keepSetting('originalHeight', ''); originalRoom(''); }")


def test_the_original_sheets_button(page, base: str, created: list[str]) -> None:
    """The inspector's Original sheet was never shown pressed, though the original was there and View ▸
    Original sheet was ticked, so it read as off, and pressing it to show the original hid it."""
    page.goto(base)
    page.set_input_files("#file", jazz_chart())
    page.wait_for_selector("#pages svg", timeout=120000)
    created.append(page.evaluate("() => scoreId"))
    inspector_was_shown = page.is_visible("#inspector")
    score_pane(page)
    check("the inspector's Original sheet is pressed while the original is shown", page.is_visible("#original") and page.is_enabled("#originalShow") and page.get_attribute("#originalShow", "aria-pressed") == "true")
    page.click("#originalShow")
    check("pressing it hides the original, and says so as the menu does", page.is_hidden("#original") and page.get_attribute("#originalShow", "aria-pressed") == "false" and menu_ticked(page, "View", "Original sheet") == "false")
    menu(page, "View", "Original sheet")
    check("and the menu showing it again presses it", page.is_visible("#original") and page.get_attribute("#originalShow", "aria-pressed") == "true")
    page.click("#originalClose")
    check("as its own close button lets it go", page.is_hidden("#original") and page.get_attribute("#originalShow", "aria-pressed") == "false")
    page.click("#originalShow")
    if not inspector_was_shown:
        page.click("#inspectorToggle")


def test_marking_checked_with_things_still_listed(page, base: str, created: list[str]) -> None:
    """Mark as checked was taken at once with 13 chords and 21 bars still listed, and a checked sheet's
    chords are taught to the chord reader as right, so an early press taught wrong chords as confirmed."""
    page.goto(base)
    page.set_input_files("#file", jazz_chart())
    page.wait_for_selector("#pages svg", timeout=120000)
    score_id = page.evaluate("() => scoreId")
    created.append(score_id)
    first = page.evaluate("() => score.places && Object.keys(score.places)[0]")
    post_json(base, f"/api/scores/{score_id}/bars", {"action": "time", "note": first, "beats": 3, "beat_type": 4})  # Bars that no longer add up.
    page.evaluate("id => openScore(id)", score_id)
    page.wait_for_selector("#pages svg")
    data = json.loads(fetch_text(base, f"/api/scores/{score_id}"))
    chords = sum(chord["confidence"] is not None and chord["confidence"] < 0.8 for chord in data["chords"])
    bars = len(data["barChecks"])
    checked = lambda: json.loads(fetch_text(base, f"/api/scores/{score_id}"))["checked"]
    page.click("#checked")
    said = page.inner_text("#checkedWhat") if page.is_visible("#checkedDialog") else None
    check("with chords and bars still listed, Mark as checked asks first, saying how many", chords > 0 and bars > 0 and said == f"{chords} chords and {bars} bars are still listed to check.", said)
    page.click('#checkedDialog button[value="back"]')
    settle(page)
    check("going back leaves it unchecked", checked() is False and page.inner_text("#checked") == "Mark as checked")
    page.click("#checked")
    page.click("#checkedAnyway")
    settle(page)
    check("it can be marked anyway", checked() is True and page.inner_text("#checked") == "Checked ✓")
    check("and says so, with Undo", "Marked as checked" in page.inner_text("#toastText") and page.inner_text("#toastAction") == "Undo")
    page.click("#toastAction")
    settle(page)
    check("which un-marks it", checked() is False and page.inner_text("#checked") == "Mark as checked")
    page.click("#checked")
    page.click("#checkedAnyway")
    settle(page)
    check("the File menu says it's checked", menu_ticked(page, "File", "Checked, for retraining") == "true")
    page.click("#checked")
    settle(page)
    check("and it can be un-marked later with the same button", checked() is False and page.inner_text("#toastText") == "Not checked")


def test_chords_to_check_are_stepped_through(page, base: str, shots: Path | None, created: list[str]) -> None:
    """Every chord the reader wasn't sure of had a chip under the original, thirteen on a real
    handwritten page, as the bars that don't add up had above the score."""
    page.goto(base)
    page.set_input_files("#file", jazz_chart())
    page.wait_for_selector("#pages svg", timeout=120000)
    score_id = page.evaluate("() => scoreId")
    created.append(score_id)
    page.click('#modeSwitch [data-mode="write"]')
    unsure = [chord for chord in score_data(base, score_id)["chords"] if chord["confidence"] is not None and chord["confidence"] < 0.8]
    said = [text for text in page.locator("#checks .chip").all_inner_texts() if text not in ("‹", "›")]
    check("the chords to check are one line saying how many, not a chip each", len(unsure) >= 2 and said == [f"{len(unsure)} chords"], said)
    lit = """() => [document.querySelector('#pages g.harm.checkHere')?.dataset.index ?? null, document.querySelector('.box.checkHere')?.dataset.index ?? null,
        document.querySelector('.box.active')?.dataset.index ?? null, selectedChord, $('editor').hidden ? null : $('chordInput').value]"""
    here = lambda: page.inner_text('#checks [data-step="here"]')
    page.click('#checks [data-step="on"]')
    first = str(unsure[0]["index"])
    check("› goes to the first, lit in the score and on the original, chosen, and open to change", (page.evaluate(lit), here()) == ([first, first, first, unsure[0]["index"], unsure[0]["text"]], f"{unsure[0]['text']} · 1 of {len(unsure)}"), (page.evaluate(lit), here()))
    page.keyboard.press("Escape")
    page.click('#checks [data-step="on"]')
    second = str(unsure[1]["index"])
    check("and on to the next", (page.evaluate(lit)[:3], here()) == ([second, second, second], f"{unsure[1]['text']} · 2 of {len(unsure)}"), (page.evaluate(lit), here()))
    if shots:
        page.screenshot(path=str(shots / "chord_steps.png"))
    page.keyboard.press("Escape")
    page.click('#checks [data-step="back"]')
    check("‹ goes back", page.evaluate(lit)[0] == first, page.evaluate(lit))
    page.fill("#chordInput", "C7")
    page.keyboard.press("Enter")
    settle(page)
    left = [text for text in page.locator("#checks .chip").all_inner_texts() if text not in ("‹", "›")]
    expected = [unsure[1]["text"]] if len(unsure) == 2 else [f"{len(unsure) - 1} chords"]
    check("once it's put right, the line says what's left, and nothing is lit", (left, page.evaluate(lit)[:2]) == (expected, [None, None]), (left, page.evaluate(lit)))
    page.click('#checks [data-step="here"]')
    check("and goes on from where it was", page.evaluate(lit)[0] == second, page.evaluate(lit))
    page.keyboard.press("Escape")


def test_deleting_a_score(page, base: str, created: list[str]) -> None:
    """There was no way to delete a score: no menu on a tile, no right-click, nothing in the File menu."""
    keep = post_json(base, "/api/scores/blank", {"measures": 2, "title": "Keep me"})["id"]
    doomed = post_json(base, "/api/scores/blank", {"measures": 2, "title": "Delete me"})["id"]
    created.extend([keep, doomed])
    page.goto(base)
    tile = page.locator(f'#historyList a[data-score="{doomed}"]')
    tile.wait_for()
    there = lambda: doomed in listed(base)
    tile.hover()
    more = page.locator(f'.tileBox:has(a[data-score="{doomed}"]) .tileMenu')
    check("a tile has a menu", more.count() == 1 and more.is_visible())
    if not more.count():
        return
    more.click()
    page.locator(".menu button", has_text="Delete").click()
    page.wait_for_selector(f'#historyList a[data-score="{doomed}"]', state="detached")
    check("Delete there takes the score out of the library at once, asking nothing", not there() and page.is_hidden("dialog[open]") and page.locator(f'#historyList a[data-score="{keep}"]').count() == 1)
    check("and says so, with Undo", "“Delete me” deleted" in page.inner_text("#toastText") and page.inner_text("#toastAction") == "Undo", page.inner_text("#toastText"))
    page.click("#toastAction")
    tile.wait_for()
    check("Undo brings it back", there())
    tile.click(button="right")
    page.locator(".menu button", has_text="Delete").click()
    page.wait_for_selector(f'#historyList a[data-score="{doomed}"]', state="detached")
    check("so does a right-click on its tile", not there())
    page.click("#toastAction")
    tile.wait_for()
    tile.click()
    page.wait_for_selector("#pages svg")
    menu(page, "File", "Delete")
    page.wait_for_function("() => document.body.classList.contains('atHome')")
    check("File ▸ Delete deletes the open score and goes back to the library", not there() and page.locator(f'#historyList a[data-score="{doomed}"]').count() == 0)
    page.click("#toastAction")
    page.wait_for_function("id => scoreId === id && score !== null", arg=doomed)
    check("and Undo brings it back open", there() and page.is_visible("#pages svg") and page.inner_text("#scoreName") == "Delete me")


def test_recently_deleted(page, base: str, shots: Path | None, created: list[str]) -> None:
    """A deleted score came back only by the toast's Undo, which goes after 10 seconds, though the server kept it a week."""
    doomed = post_json(base, "/api/scores/blank", {"measures": 2, "title": "Bring Me Back"})["id"]
    created.append(doomed)
    page.goto(base)
    tile = page.locator(f'#historyList a[data-score="{doomed}"]')
    tile.wait_for()
    if page.get_attribute("#deletedToggle", "aria-expanded") == "true":
        page.click("#deletedToggle")
    tile.click(button="right")
    page.locator(".menu button", has_text="Delete").click()
    page.wait_for_selector(f'#historyList a[data-score="{doomed}"]', state="detached")
    page.click("#toastClose")  # As when the Undo has gone.
    row = page.locator(f'#deletedList li[data-deleted="{doomed}"]')
    row.wait_for(state="attached")
    count = page.inner_text("#deletedCount")
    check("the library ends with what was deleted, folded away, with how many", page.is_visible("#deletedToggle") and row.is_hidden() and count.isdigit() and int(count) >= 1, count)
    page.click("#deletedToggle")
    check("which opens to the score, with the days it has left", row.is_visible() and row.locator(".name").inner_text() == "Bring Me Back" and row.locator(".left").inner_text() == "7d", row.inner_text())
    if shots:
        page.screenshot(path=str(shots / "deleted.png"), full_page=True)
    page.fill("#homeSearch", "bring me back")
    page.wait_for_timeout(100)
    check("the library's search finds it there too", row.is_visible())
    page.fill("#homeSearch", "nothing is called this")
    page.wait_for_timeout(100)
    check("and leaves the list out when it finds nothing there", page.is_hidden("#deleted"))
    page.fill("#homeSearch", "")
    page.reload()
    row.wait_for(state="attached")
    check("the list stays open as it was left", page.get_attribute("#deletedToggle", "aria-expanded") == "true" and row.is_visible())
    page.click("#deletedToggle")
    check("a click folds it away again", page.get_attribute("#deletedToggle", "aria-expanded") == "false" and page.is_hidden("#deletedList"))
    page.click("#deletedToggle")
    row.locator("button", has_text="Restore").click()
    tile.wait_for()
    check("Restore puts it back in the library, and takes it off the list", doomed in listed(base) and row.count() == 0)
    check("and says so, with Open", page.inner_text("#toastText") == "“Bring Me Back” restored." and page.inner_text("#toastAction") == "Open", page.inner_text("#toastText"))
    page.click("#toastAction")
    page.wait_for_function("id => scoreId === id && score !== null", arg=doomed)
    check("which opens it", page.inner_text("#scoreName") == "Bring Me Back")
    page.evaluate("() => { keepSetting('deletedOpen', 'no'); $('deletedToggle').setAttribute('aria-expanded', 'false'); }")  # As the other checks found it.


def head_point(page, element_id: str) -> tuple[float, float]:
    """The middle of a note's head, where a mouse aims."""
    box = page.evaluate("""id => {
        const element = document.getElementById(id);
        element.scrollIntoView({ block: "center" });
        const box = headBox(element);
        return { x: (box.left + box.right) / 2, y: (box.top + box.bottom) / 2 };
    }""", element_id)
    return box["x"], box["y"]


def staff_point(page, element_id: str, step: int) -> tuple[float, float]:
    """Over a note or rest, at a place on its staff: 0 is the top line, and each step a line or space."""
    spot = page.evaluate("""([id, step]) => {
        const element = document.getElementById(id);
        const lines = staffLines(element.closest("g.staff"));
        const box = headBox(element);
        return { x: (box.left + box.right) / 2, y: lines.top + step * lines.step };
    }""", [element_id, step])
    return spot["x"], spot["y"]


def line_starts_shown(page) -> list[str]:
    return page.evaluate("() => [...document.querySelectorAll('#pages g.system')].map(system => system.querySelector('g.measure').id)")


def test_writing_with_the_mouse(page, base: str, shots: Path | None, created: list[str]) -> None:
    """Writing a tune for piano with the mouse alone: what a click will write shows before it does, a note
    already written is selected by a click, not written over, a drag moves it, a key below changes it, and
    every panel follows."""
    page.goto(base)
    page.click("#blankOpen")
    page.click('#quickStart [data-quick="piano"] .start')
    page.wait_for_selector("#pages svg")
    score_id = page.evaluate("() => scoreId")
    created.append(score_id)
    check("a new score is written in at once, and the button says so", page.get_attribute("#inputToggle", "aria-pressed") == "true" and page.inner_text("#inputToggle").strip() == "Writing")
    check("the library has folded away for it", page.is_hidden("#library"))
    space = page.evaluate("() => staffLines(document.querySelector('#pages g.staff')).step * 2")
    check("it opens fitted to the width, with room between the lines to aim at", page.input_value("#zoomChoice") == "width" and space > 9, space)
    starts = line_starts_shown(page)

    rest = page.evaluate("() => editor.cursor")
    x, y = staff_point(page, rest, 6)
    page.mouse.move(x, y)
    check("the ghost note says what a click will write, and when", page.is_visible("#ghost") and page.inner_text("#ghost .tag") == "G4 · bar 1, beat 1", page.inner_text("#ghost .tag") if page.is_visible("#ghost") else None)
    check("in the voice's colour, with the chosen length", page.get_attribute("#ghost", "data-voice") == "1" and page.locator("#ghost svg").count() == 1)
    page.mouse.click(x, y)
    settle(page)
    g4 = page.evaluate("() => editor.last")
    check("a click writes it", pitched(read_notes(base, score_id)) == ["G4"], pitched(read_notes(base, score_id)))
    above = page.evaluate("() => editor.cursor")
    x, y = staff_point(page, above, -3)
    page.mouse.move(x, y)
    check("above the staff the ghost has its ledger lines", page.locator("#ghost .ledger").count() == 1 and page.inner_text("#ghost .tag").startswith("B5 · bar 1, beat 2"), page.inner_text("#ghost .tag"))
    x, y = staff_point(page, above, 5)
    page.mouse.click(x, y)
    settle(page)
    check("and the next click the next note", pitched(read_notes(base, score_id)) == ["G4", "A4"], pitched(read_notes(base, score_id)))
    a4 = page.evaluate("() => editor.last")
    page.keyboard.press("ArrowLeft")
    settle(page)
    x, y = staff_point(page, a4, 3)
    page.mouse.move(x, y)
    check("over a note's place the ghost says what it replaces", page.inner_text("#ghost .tag") == "C5 · bar 1, beat 2 · replaces A4", page.inner_text("#ghost .tag"))
    page.keyboard.down("Shift")
    check("and with Shift that it's added to the chord", page.inner_text("#ghost .tag").startswith("+ C5 to the chord"), page.inner_text("#ghost .tag"))
    page.keyboard.up("Shift")
    page.keyboard.press("ArrowRight")
    settle(page)

    gx, gy = head_point(page, g4)
    page.mouse.move(gx, gy)
    check("over a note already written, no note is offered to write", page.is_hidden("#ghost") and page.evaluate("id => document.getElementById(id).classList.contains('picked')", g4))
    cursor = page.evaluate("() => editor.cursor")
    page.mouse.click(gx, gy)
    settle(page)
    check("clicking it selects it, while still writing", pitched(read_notes(base, score_id)) == ["G4", "A4"] and page.evaluate("() => [editor.on, editor.last]") == [True, g4], page.evaluate("() => [editor.on, editor.last]"))
    check("the inspector and the keyboard show it at once", page.inner_text("#propKind") == "G4" and lit_keys(page, "chosen") == [67], (page.inner_text("#propKind"), lit_keys(page, "chosen")))
    check("and writing goes on where it was", page.evaluate("() => editor.cursor") == cursor)

    page.mouse.move(gx, gy)
    page.mouse.down()
    page.mouse.move(gx, gy - 6, steps=4)
    step = page.evaluate("() => staffLines(document.querySelector('#pages g.staff')).step")
    page.mouse.move(gx, gy - step * 2, steps=4)
    check("dragging a note shows where it's going, and its name", page.is_visible("#ghost") and page.inner_text("#ghost .tag") == "B4", page.inner_text("#ghost .tag") if page.is_visible("#ghost") else None)
    desk = page.evaluate("() => [$('desk').scrollLeft, $('desk').scrollTop]")
    page.mouse.up()
    settle(page)
    check("and lets go of it there, without moving the page", pitched(read_notes(base, score_id)) == ["B4", "A4"] and page.evaluate("() => [$('desk').scrollLeft, $('desk').scrollTop]") == desk, pitched(read_notes(base, score_id)))
    check("it's still the selected one", page.evaluate("() => editor.last") == g4 and page.inner_text("#propKind") == "B4")
    if shots:
        page.screenshot(path=str(shots / "writing-with-the-mouse.png"))

    page.keyboard.press("Escape")
    settle(page)
    page.keyboard.press("Escape")
    settle(page)
    x, y = head_point(page, g4)
    page.mouse.click(x, y)
    settle(page)
    page.locator('#pianoKeys [data-midi="72"]').dispatch_event("pointerdown")
    settle(page)
    notes = read_notes(base, score_id)
    check("outside note input a key below makes the selected note that note, keeping its length", (notes[0][1:4]) == ("C", "5", "quarter"), notes[:2])
    check("and the inspector follows", page.inner_text("#propKind") == "C5")
    page.locator('#pianoKeys [data-midi="76"]').dispatch_event("pointerdown", {"shiftKey": True})
    settle(page)
    check("with Shift it adds that note to its chord", page.inner_text("#propKind") == "C5 E5" and lit_keys(page, "chosen") == [72], (page.inner_text("#propKind"), lit_keys(page, "chosen")))
    check("the toolbar shows the selected note's length and voice", page.get_attribute('#lengths [data-type="quarter"]', "aria-pressed") == "true" and page.get_attribute('#voices [data-voice="1"]', "aria-pressed") == "true")
    page.keyboard.press("Escape")
    settle(page)
    before = read_notes(base, score_id)
    page.locator('#pianoKeys [data-midi="65"]').dispatch_event("pointerdown")
    settle(page)
    check("with nothing selected a key is only heard", read_notes(base, score_id) == before)

    # The playback position stays with the selection through an edit and its undo.
    second = page.evaluate("() => [...document.querySelectorAll('#pages g.measure')][1].querySelector('g.mRest, g.rest').id")
    x, y = head_point(page, second)
    page.mouse.click(x, y)
    settle(page)
    page.wait_for_function("() => $('beatCounter').value === '2.1'")
    page.keyboard.press("Control+ArrowUp")  # Nothing to move on a rest, but a refused edit mustn't move it either.
    page.keyboard.press("e")
    settle(page)
    page.keyboard.press("Control+z")
    settle(page)
    page.wait_for_timeout(700)
    check("the position follows the selection through an edit and an undo", page.input_value("#beatCounter") == "2.1", page.input_value("#beatCounter"))
    check("and the lines keep their measures through it all", line_starts_shown(page) == starts, (line_starts_shown(page), starts))

    # Writing starts somewhere it can't undo work by surprise.
    a4 = page.evaluate("() => [...document.querySelectorAll('#pages g.note')].find(note => spelledName(note) === 'A4').id")
    x, y = head_point(page, a4)
    page.mouse.click(x, y)
    settle(page)
    page.click("#inputToggle")
    settle(page)
    check("writing from the last note written carries on after it", page.evaluate("id => ![id, 'after:' + id].includes(editor.cursor) && document.getElementById(editor.cursor).matches('g.rest, g.mRest')", a4) and not page.evaluate("() => $('caret').classList.contains('over')"), page.evaluate("() => editor.cursor"))
    page.keyboard.press("Escape")
    settle(page)
    x, y = head_point(page, g4)
    page.mouse.click(x, y)
    settle(page)
    page.click("#inputToggle")
    settle(page)
    check("from a note with music after it, it starts there, saying what it writes over", page.evaluate("() => editor.cursor") == g4 and page.get_attribute("#caret", "data-over") == "writes over C5 E5" and "Writing over C5 E5" in page.inner_text("#toolLabel"), (page.evaluate("() => editor.cursor"), page.get_attribute("#caret", "data-over")))
    page.keyboard.press("Escape")
    settle(page)
    page.keyboard.press("Escape")
    x, y = head_point(page, second)
    page.mouse.click(x, y)
    settle(page)
    page.keyboard.press("n")
    settle(page)
    check("and from a selected rest, on it", page.evaluate("() => editor.cursor") == second, page.evaluate("() => editor.cursor"))
    page.keyboard.press("Escape")
    settle(page)

    # The playhead moves through the bars, rests and all.
    page.click("#rewind")
    page.click("#play")
    page.wait_for_selector("#playhead:not([hidden])", timeout=4000)
    first_x = page.evaluate("() => parseFloat($('playhead').style.left)")
    page.wait_for_timeout(1400)
    later_x = page.evaluate("() => parseFloat($('playhead').style.left)")
    check("while it plays a playhead moves across the bars", later_x > first_x, (first_x, later_x))
    page.click("#play")
    check("and goes when it stops", page.is_hidden("#playhead"))

    # The library's picture follows the edits.
    page.click("#libraryToggle")
    picture = lambda: page.get_attribute(f'#historyList a[data-score="{score_id}"] img', "src")
    page.wait_for_selector(f'#historyList a[data-score="{score_id}"] img')
    was = picture()
    x, y = head_point(page, g4)
    page.mouse.click(x, y)
    page.keyboard.press("ArrowUp")
    settle(page)
    page.wait_for_function("([id, was]) => document.querySelector(`#historyList a[data-score=\"${id}\"] img`).getAttribute('src') !== was", arg=[score_id, was], timeout=4000)
    check("the library's picture of the score is drawn again after an edit", picture() != was)
    page.click("#libraryToggle")
    page.keyboard.press("Escape")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--port", type=int, default=8011)
    parser.add_argument("--shots", type=Path)
    parser.add_argument("--clean", action="store_true", help="delete the scores this test created")
    parser.add_argument("--browser", choices=["chromium", "firefox"], default="chromium")
    parser.add_argument("--no-reading", action="store_true", help="skip the checks that read a sheet, for a server without the readers and RapidOCR")
    arguments = parser.parse_args()
    base = f"http://127.0.0.1:{arguments.port}"
    if arguments.shots:
        arguments.shots.mkdir(parents=True, exist_ok=True)

    created: list[str] = []
    try:
        with sync_playwright() as driver:
            chosen = {"executable_path": os.environ.get("XRNSHEET_BROWSER")} if arguments.browser == "chromium" else {}
            browser = getattr(driver, arguments.browser).launch(**chosen)
            context = browser.new_context(viewport={"width": 1360, "height": 900})
            page = context.new_page()
            problems: list[str] = []
            page.on("pageerror", lambda error: problems.append(str(error)))
            # A refused edit or file is shown to the person, and these tests ask for some on purpose.
            refused = ("status of 415", "status of 422")
            page.on("console", lambda item: problems.append(item.text) if item.type == "error" and not any(code in item.text for code in refused) else None)
            test_writing(page, base, arguments.shots, created)
            test_clicking_notes(page, base, arguments.shots, created)
            test_writing_with_the_mouse(page, base, arguments.shots, created)
            test_the_ghost_keeps_up_with_the_page(page, base, created)
            test_a_click_writes_what_the_ghost_shows(page, base, created)
            test_end_of_score(page, base, created)
            test_quick_keys(page, base, created)
            test_triplets(page, base, created)
            test_selection(page, base, arguments.shots, created)
            test_musescore_keys(page, base, created)
            test_measure_selection(page, base, arguments.shots, created)
            test_desk(page, base, created)
            test_time_signs(page, base, arguments.shots, created)
            test_barlines(page, base, arguments.shots, created)
            test_context_menu(page, base, created)
            test_lyrics(page, base, arguments.shots, created)
            test_titles_and_repeats(page, base, arguments.shots, created)
            test_sound(page, base, created)
            test_note_marks(page, base, arguments.shots, created)
            test_octave_and_pedal_lines(page, base, arguments.shots, created)
            test_marks_over_a_line_break(page, base, created)
            test_placed_marks(page, base, arguments.shots, created)
            test_voices(page, base, arguments.shots, created)
            test_voice_key_waits_its_turn(page, base, created)
            test_transposing(page, base, created)
            test_instruments_and_layout(page, base, arguments.shots, created)
            test_concert_pitch(page, base, arguments.shots, created)
            test_boxes_go_with_their_score(page, base, created)
            test_a_play_pressed_as_the_score_closes(page, base, created)
            test_escape_puts_back_what_was_typed(page, base, created)
            test_continuous_view(page, base, arguments.shots, created)
            test_one_line_keeps_its_start_in_sight(page, base, arguments.shots, created)
            test_page_settings(page, base, arguments.shots, created)
            test_more_clefs_and_instruments(page, base, arguments.shots, created)
            test_quick_entry(page, base, created)
            test_tuplets_and_verses(page, base, arguments.shots, created)
            test_instrument_sounds(page, base, created)
            test_pickup(page, base, created)
            test_measures_numbered_as_the_page_numbers_them(page, base, created)
            test_audio_file(page, base, created)
            test_files_saved_are_named_after_the_score(page, base, created)
            test_piano_sound(context, base, created)
            test_guitar_sound(context, base, created)
            test_bowed_sound(context, base, created)
            test_pizzicato_sound(context, base, created)
            test_string_parts_by_their_names(page, base, created)
            test_held_keys(context, base, created)
            test_mixer(page, base, arguments.shots, created)
            test_piano_keyboard(page, base, arguments.shots, created)
            test_timeline(page, base, arguments.shots, created)
            test_midi_keyboard(context, base, created)
            test_opening_a_file(page, base, arguments.shots, created)
            test_enter_and_space_press_a_focused_button(page, base, created)
            test_bars_that_dont_add_up_are_stepped_through(page, base, arguments.shots, created)
            test_a_file_titled_only_on_its_page(page, base, created)
            test_sound_of_marks(page, base, created)
            test_playback_toolbar(page, base, arguments.shots, created)
            test_rewind_shows_where_play_starts(page, base, created)
            test_modes(page, base, arguments.shots, created)
            test_writing_starts_in_write(page, base, created)
            test_reading_on_a_laptop(page, base, created)
            test_reading_on_a_system_at_a_time(page, base, created)
            test_zooming_keeps_the_music_in_sight(page, base, created)
            test_pages_turned_back_to_are_the_ones_kept(page, base, created)
            test_the_zoom_menu_reads_in_full(page, base, created)
            test_top_bar_at_half_a_screen(page, base, created)
            test_library(page, base, created)
            test_back_and_forward_follow_the_address(page, base, created)
            test_a_score_that_is_gone_says_so(context, base)
            test_library_search_by_composer(page, base, created)
            test_deleting_a_score(page, base, created)
            test_recently_deleted(page, base, arguments.shots, created)
            test_another_score_opened_while_writing(page, base, created)
            test_a_score_opens_at_its_start(page, base, created)
            test_inspector(page, base, arguments.shots, created)
            test_a_rest_in_the_instrument_box(page, base, created)
            test_command_palette(page, base, created)
            test_go_to_bar(page, base, arguments.shots, created)
            test_change_instrument(page, base, arguments.shots, created)
            test_dynamics_found_by_name(page, base, created)
            test_fretboard(page, base, arguments.shots, created)
            test_fingerboard_and_switcher(page, base, arguments.shots, created)
            test_letters_for_a_bowed_string_stay_in_its_range(page, base, created)
            test_a_bowed_strings_notes_out_of_range_are_listed(page, base, created)
            test_cello_and_double_bass_fingerboards(page, base, arguments.shots, created)
            test_new_scores_for_players(page, base, arguments.shots, created)
            test_guitar_notation(page, base, arguments.shots, created)
            test_violin_notation(page, base, arguments.shots, created)
            test_piano_notation(page, base, arguments.shots, created)
            test_every_technique_mark(page, base, arguments.shots, created)
            test_techniques_at_concert_pitch(page, base, arguments.shots, created)
            test_techniques_copied_and_the_capo(page, base, arguments.shots, created)
            test_tablature_editing(page, base, arguments.shots, created)
            test_tablature_clicked_past_its_fret_numbers(page, base, created)
            test_marks_drawn_on_notes(page, base, arguments.shots, created)
            test_words_copied_with_a_passage(page, base, created)
            test_chord_diagram_editing(page, base, arguments.shots, created)
            test_practice(context, base, arguments.shots, created)
            test_a_practice_loop_plays_from_a(context, base, created)
            test_practice_details(context, base, arguments.shots, created)
            test_found_by_the_bug_hunt(context, base, created)
            test_phone(context, base, arguments.shots, created)
            test_reading_leaves_the_window_free(page, arguments.shots)
            test_photos_opened_together_are_one_score(page)
            test_failed_requests_say_so(context, base, created)
            if arguments.no_reading:
                print("skip the checks that read a sheet (--no-reading)", flush=True)
            else:
                test_the_original_sheet(page, base, arguments.shots, created)
                test_the_original_sheets_button(page, base, created)
                test_marking_checked_with_things_still_listed(page, base, created)
                test_chords_to_check_are_stepped_through(page, base, arguments.shots, created)
                test_recognized(page, base, arguments.shots, created)
            check("no errors in the page", not problems, problems[:4])
            browser.close()
    finally:
        print("scores created:", " ".join(created))
        if arguments.clean:
            for score_id in created:
                shutil.rmtree(ROOT / "data" / "jobs" / score_id, ignore_errors=True)
    print(f"{len(FAILURES)} failed: {FAILURES}" if FAILURES else "all passed")
    raise SystemExit(1 if FAILURES else 0)


if __name__ == "__main__":
    main()
