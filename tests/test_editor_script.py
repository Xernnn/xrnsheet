"""The page's own script, run in Node against a stand-in server.

Only its functions are loaded, not the page, so each test sets up what the code it calls reads.
These are skipped where Node isn't installed. The browser tests in e2e_editor.py cover the rest.
"""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from pipeline.engrave import glyph_script

STATIC = Path(__file__).resolve().parent.parent / "app" / "static"
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="Node isn't installed")

SETUP = """
let queue = Promise.resolve();
let scoreId = "s", score = null, selected = "note1", editing = null, hint = "", opened = 0;
let range = { first: "note1", last: "note2", ids: ["note1", "note2"] };
let clipboard = [{ type: "whole" }];
const AFTER = "after:";
const GROUP_ACTIONS = new Set(["delete"]);
const editor = { on: false, type: "quarter", dots: 0, voice: 1, cursor: null, last: null, trail: [], future: [] };
const sessionStorage = { setItem() {} };
const asked = [], shown = [];
"""

# These come after the page's own functions, so they take the place of those that draw.
STAND_INS = """
function message(text) { if (text) shown.push(text); }
function updateTools() {}
function receive() {}
async function fetch(url) {
  asked.push(url.split("/").pop());
  const failed = COPY_FAILS && url.endsWith("/copy");
  return { ok: !failed, json: async () => (failed ? { detail: "The copy didn't work." } : { events: [{ type: "quarter" }] }) };
}
"""


def page_scripts() -> list[str]:
    """Return the page's own scripts, in the order the page loads them."""
    page = (STATIC / "index.html").read_text(encoding="utf-8")
    return [name for name in re.findall(r'<script src="([\w.]+)"></script>', page) if (STATIC / name).exists()]


def page_functions() -> str:
    """Return every top-level function of the page, in the order the page loads them."""
    source = "\n".join((STATIC / name).read_text(encoding="utf-8") for name in page_scripts())
    return "\n\n".join(re.findall(r"^(?:async )?function \w+\(.*?^\}$", source, re.S | re.M))


def run(action: str, copy_fails: bool) -> dict:
    program = (
        SETUP + page_functions() + STAND_INS + f"const COPY_FAILS = {json.dumps(copy_fails)};\n"
        + f"{action}();\nqueue.then(() => console.log(JSON.stringify({{ asked, shown, clipboard }})));\n"
    )
    done = subprocess.run([NODE, "-"], input=program, capture_output=True, text=True, timeout=30, check=True)
    return json.loads(done.stdout)


def test_a_cut_whose_copy_fails_deletes_nothing():
    """Otherwise the notes are gone, and pasting brings back whatever was copied before."""
    done = run("cutSelection", copy_fails=True)
    assert done == {"asked": ["copy"], "shown": ["The copy didn't work."], "clipboard": [{"type": "whole"}]}


def test_a_cut_copies_and_then_deletes():
    done = run("cutSelection", copy_fails=False)
    assert done == {"asked": ["copy", "group"], "shown": [], "clipboard": [{"type": "quarter"}]}


def test_a_copy_still_copies_on_its_own():
    assert run("copySelection", copy_fails=False) == {"asked": ["copy"], "shown": [], "clipboard": [{"type": "quarter"}]}


def test_edits_asked_for_in_one_score_go_nowhere_else_once_another_is_opened():
    """Edits run one at a time, and each read which score was open only when its turn came. So edits
    still waiting when another score was opened were made to that one, on its notes of the same ids,
    note0, note1 and so on; and an edit's answer that came back after it was opened drew the old
    score's music under the new one's name, for the next edit to go astray from there."""
    program = SETUP + page_functions() + STAND_INS + """
        const received = [];
        function receive(data) { received.push(data); }
        async function fetch(url) {
          asked.push(url);
          await new Promise(resolve => setTimeout(resolve, 30));
          return { ok: true, json: async () => ({ title: "Song" }) };
        }
        (async () => {
          enqueue(() => send("title", { title: "Song" }));
          enqueue(() => send("notes/note1", { action: "up" }));
          enqueue(() => send("notes/note1", { action: "up" }));
          await new Promise(resolve => setTimeout(resolve, 0)); // The first is on its way, the others wait.
          opened++;
          scoreId = "t";
          await new Promise(resolve => setTimeout(resolve, 150));
          await queue;
          enqueue(() => send("notes/note1", { action: "down" })); // One asked for in the score now open.
          await queue;
          console.log(JSON.stringify({ asked, shown, received }));
        })();
    """
    assert run_script(program) == {
        "asked": ["/api/scores/s/title", "/api/scores/t/notes/note1"],
        "shown": [],
        "received": [{"title": "Song"}],
    }


def run_script(program: str) -> object:
    done = subprocess.run([NODE, "-"], input=program, capture_output=True, text=True, timeout=30, check=True)
    return json.loads(done.stdout)


def test_the_page_loads_the_scripts_these_tests_read():
    assert page_scripts() == ["page.js", "palettes.js", "shell.js", "playback.js", "dock.js", "instruments.js", "technique.js", "inspector.js", "practice.js", "workspace.js", "editor.js"]


def playback_program(body: str) -> str:
    """The playback script's functions and the constants they read, then a test that prints JSON."""
    source = (STATIC / "playback.js").read_text(encoding="utf-8")
    constants = "\n".join(re.findall(r"^const (?:EARLY|TICK|SLOWEST_SPEED|FASTEST_SPEED) = [^;]*;", source, re.M))
    return constants + "\n" + page_functions() + "\n" + body


def test_the_metronome_counts_a_pickup_as_the_end_of_a_bar_and_six_eight_in_two():
    bars = [
        {"start": 0, "length": 1, "full": 4, "index": 0, "beats": 4, "beatType": 4},
        {"start": 1, "length": 4, "full": 4, "index": 1, "beats": 4, "beatType": 4},
        {"start": 5, "length": 3, "full": 3, "index": 2, "beats": 6, "beatType": 8},
    ]
    found = run_script(playback_program(f"console.log(JSON.stringify(beatsBetween({{ bars: {json.dumps(bars)} }}, 0, 8)));"))
    places = [[beat["place"], beat["strong"]] for beat in found]
    assert places == [[0, False], [1, True], [2, False], [3, False], [4, False], [5, True], [6.5, False]]


def test_the_counters_read_and_write_a_time_and_a_measure_and_beat():
    bars = [{"start": 0, "length": 2, "full": 4, "index": 0, "beats": 4, "beatType": 4}, {"start": 2, "length": 4, "full": 4, "index": 1, "beats": 4, "beatType": 4}]
    body = f"""
        let score = {{ timeline: {{ measures: [{{ number: "0" }}, {{ number: "1" }}] }} }};
        const data = {{ bars: {json.dumps(bars)}, tempo: 120, tempos: [{{ start: 0, bpm: 120 }}, {{ start: 2, bpm: 60 }}] }};
        const clock = clockFor(data, 1);
        const numbered = [beatAt(data, 0), beatAt(data, 1), beatAt(data, 3.5), placeAtBeat(data, 1, 3), placeAtBeat(data, 0, 1), placeAtBeat(data, 9, 1)];
        score = null;
        console.log(JSON.stringify([
            timeText(0), timeText(3725.43), secondsIn("01:02:05.5"), secondsIn("1:30"), secondsIn("x"),
            ...numbered,
            clock(4), clock.place(clock(4)), clock.place(2.5),
            beatAt(data, 3.5), placeAtBeat(data, 2, 3),
        ]));
    """
    found = run_script(playback_program(body))
    assert found[:5] == ["00:00:00.0", "01:02:05.4", 3725.5, 90, None]
    assert found[5:8] == [{"measure": "0", "beat": 3}, {"measure": "0", "beat": 4}, {"measure": "1", "beat": 2}], "a pickup of two beats starts on the third, in measure 0 as the page numbers it"
    assert found[8:11] == [4, 0, None], "a pickup's first beat is where it starts, not before"
    assert found[11:14] == [3, 4, 3.5], "two beats at 120 take a second, and a beat and a half at 60 the rest"
    assert found[14:] == [{"measure": "2", "beat": 2}, 4], "with no numbers from the score, measures are counted from 1"


def test_a_long_scores_notes_are_made_shortly_before_they_sound():
    """All of them waiting from the start, a score of a few thousand notes took the browser longer than it lasts."""
    body = """
        const DATA = {
          tempo: 60, total: 600, bars: [{ index: 0, start: 0, length: 600, full: 600, beats: 4, beatType: 4 }],
          notes: Array.from({ length: 600 }, (_, start) => ({ start: 599 - start, length: 1, midi: 60, volume: 0.5, part: 0 })),
          chords: [{ start: 2, length: 4, midi: [48] }, { start: 300, length: 4, midi: [48, 52] }],
        };
        const MADE_AHEAD = 10, CHORD_SOUND = {}, CHORD_VOLUME = 0.1, PAN_LAW = 1, QUIETEST_DB = -60;
        const playState = { metronome: true, chords: true }, page = { dataset: {} };
        let made = [], player = null, later = [];
        const $ = () => page;
        function soundOf() { return {}; }
        function play(audio, sound, midi, at, length) { made.push([at, midi, length]); }
        function tick(audio, at) { made.push([at, "tick", 0]); }
        function hearing() { return null; }
        function restRecordingsLater() {}
        const strip = () => ({ gain: {} });
        const nodes = () => ({ part: strip, chords: strip(), metronome: strip() });
        const sorted = list => list.toSorted((a, b) => a[0] - b[0] || String(a).localeCompare(String(b)));
        const setTimeout = (then, wait) => { later.push({ at: player.audio.currentTime + wait / 1000, then }); return later.length; };

        schedule({}, DATA, 100, 7, 1, 500, { metronome: true, nodes: nodes() });
        const atOnce = sorted(made);
        made = [];
        player = { audio: { currentTime: 0 }, data: DATA, nodes: nodes(), speed: 1, timers: [], cycles: [], loop: null };
        function showSounding() {}
        function stopPlaying() {}
        playCycle(100, 500, 7);
        const first = made.length;
        let late = 0, most = 0;
        while (later.length) { // The clock goes from one timer to the next.
          later.sort((a, b) => a.at - b.at);
          const due = later.shift(), before = made.length;
          player.audio.currentTime = Math.max(player.audio.currentTime, due.at);
          due.then();
          for (const [at] of made.slice(before)) late += at < player.audio.currentTime + 5;
          most = Math.max(most, made.filter(([at]) => at > player.audio.currentTime).length);
        }
        console.log(JSON.stringify({ first, most, late, all: atOnce.length, same: JSON.stringify(sorted(made)) === JSON.stringify(atOnce), notes: page.dataset.notes }));
    """
    found = run_script(playback_program(body))
    assert found == {"first": 6, "most": found["most"], "late": 0, "all": 802, "same": True, "notes": 400}
    assert found["most"] <= 24, "ten seconds of a note and a tick a second, and a chord"


def test_audio_saved_to_a_file_is_made_a_stretch_at_a_time_with_every_note_in_it():
    body = """
        const DATA = { tempo: 60, total: 95, notes: Array.from({ length: 95 }, (_, start) => ({ start, length: 1, midi: 60, volume: 0.5, part: 0 })), chords: [] };
        const MADE_AHEAD = 10;
        let made = [], most = 0;
        function soundOf() { return {}; }
        function play(audio, sound, midi, at) { made.push(at); }
        function restRecordingsLater() {}
        const nodes = { part: () => ({ gain: {} }), chords: {}, metronome: {} };
        // Stops where it's asked to, as a browser's does, and refuses a place it has passed.
        class Rendering {
          stops = []; now = 0;
          suspend(time) { if (time <= this.now) throw new Error("passed"); return new Promise(stopped => this.stops.push({ time, stopped })); }
          resume() { this.resumed(); }
          async startRendering() {
            while (this.stops.length) {
              const { time, stopped } = this.stops.shift();
              this.now = time;
              most = Math.max(most, made.filter(at => at > time).length);
              await new Promise(resumed => { this.resumed = resumed; stopped(); });
            }
            return "sound";
          }
        }
        (async () => {
          const seen = [];
          for (const audio of [new Rendering(), Object.assign(new Rendering(), { suspend: undefined })]) { // Firefox's can't stop.
            made = []; most = 0;
            const { upTo } = schedule(audio, DATA, 0, 0, 1, Infinity, { chords: false, nodes, ahead: true });
            seen.push([await renderAhead(audio, upTo), most <= 20, made.length, made.every((at, index) => at === index)]);
          }
          console.log(JSON.stringify(seen));
        })();
    """
    assert run_script(playback_program(body)) == [["sound", True, 95, True], ["sound", True, 95, True]]


def test_a_loop_goes_round_the_selection_wherever_it_is_first_played():
    bars = [{"start": 0, "length": 4, "index": 0}, {"start": 4, "length": 4, "index": 1}, {"start": 8, "length": 4, "index": 0}, {"start": 12, "length": 4, "index": 1}]
    events = {"a": [0, 1, 1], "b": [1, 2, 2], "c": [0, 3, 1]}
    body = f"""
        const playState = {{ loop: null }};
        const data = {{ bars: {json.dumps(bars)}, events: {json.dumps(events)}, total: 16 }};
        const windows = [];
        for (const loop of [null, {{ first: "a", last: "b" }}, {{ first: "b", last: "a" }}, {{ first: "c", last: "c" }}, {{ first: "a", last: "gone" }}]) {{
            playState.loop = loop;
            windows.push(loopWindow(data));
        }}
        console.log(JSON.stringify([...windows, placeOf(data, "a", 5)]));
    """
    found = run_script(playback_program(body))
    assert found[:5] == [{"start": 0, "end": 16}, {"start": 1, "end": 8}, {"start": 1, "end": 8}, {"start": 3, "end": 4}, {"start": 0, "end": 16}]
    assert found[5] == {"start": 9, "end": 10}, "the second time it's played"


def palettes() -> list[dict]:
    """Build the palettes as the page does, with the engraver's own symbols and icons to draw from.

    The players' own cells are built in technique.js, which only defines things when it loads.
    """
    functions = page_functions()
    drawing = "\n".join(re.findall(r"^function (?:setGlyphs|glyphIcon|icon)\(.*?^\}$", functions, re.S | re.M))
    icons = re.search(r"^const ICONS = \{.*?^\};", (STATIC / "shell.js").read_text(encoding="utf-8"), re.S | re.M).group(0)
    program = (
        glyph_script() + "const UNITS_PER_SPACE = 250;\n" + icons + "\n" + drawing + (STATIC / "palettes.js").read_text(encoding="utf-8")
        + (STATIC / "technique.js").read_text(encoding="utf-8")
        + "console.log(JSON.stringify(buildPalettes().map(palette => ({ ...palette, cells: palette.cells.map(cell => ({ ...cell, runs: typeof cell.run === 'function' })) }))));\n"
    )
    return run_script(program)


def test_the_inspector_shows_each_group_of_marks_where_it_applies():
    """A note's marks with a note, a measure's with a measure, and the key and time with the score too."""
    where = {palette["name"]: palette["contexts"] for palette in palettes()}
    assert [name for name, shown in where.items() if "note" in shown] == ["Dynamics", "Articulations", "Text", "Ornaments", "Breaths & pauses", "Arpeggios & glissandos", "Lines"]
    assert [name for name, shown in where.items() if "measure" in shown] == ["Clefs", "Key signatures", "Time signatures", "Tempo", "Repeats & jumps", "Barlines"]
    assert [name for name, shown in where.items() if "score" in shown] == ["Key signatures", "Time signatures"]
    # The rest have buttons of their own beside the note, and the command palette finds every cell.
    assert [name for name, shown in where.items() if not shown] == ["Accidentals", "Layout", "Grace notes", "Guitar techniques", "Fingers and strings", "Bowed strings", "Piano hands"]


def test_every_palette_cell_is_named_drawn_and_does_something():
    cells = [cell for palette in palettes() for cell in palette["cells"]]
    assert len(cells) > 90
    assert len({cell["key"] for cell in cells}) == len(cells)
    for cell in cells:
        assert cell["label"] and cell["runs"] and ("<svg" in cell["html"] or "<span" in cell["html"]), cell["key"]


def test_key_signature_cells_run_from_one_sharp_round_to_no_sharps_or_flats():
    keys = next(palette for palette in palettes() if palette["id"] == "keys")
    assert [cell["key"] for cell in keys["cells"]] == [f"key:{fifths}" for fifths in [1, 2, 3, 4, 5, 6, 7, -7, -6, -5, -4, -3, -2, -1, 0]]
    assert keys["cells"][0]["label"] == "G major, E minor" and keys["cells"][-1]["label"] == "C major, A minor"
    # A cell shows as many signs as its key has.
    assert [cell["html"].count("<path") for cell in keys["cells"][:3]] == [1, 2, 3]


def test_shortcuts_are_listed_as_keys_with_their_joining_words_left_plain():
    functions = page_functions()
    wanted = re.search(r"^function keysHtml\(.*?^\}$", functions, re.S | re.M).group(0)
    shown = run_script(wanted + 'console.log(JSON.stringify(["Ctrl+Shift+Z", "+  -  =", "A to G", "Ins, Ctrl+B", "<  >"].map(keysHtml)));')
    assert shown == [
        "<kbd>Ctrl</kbd>+<kbd>Shift</kbd>+<kbd>Z</kbd>",
        "<kbd>+</kbd> <kbd>-</kbd> <kbd>=</kbd>",
        "<kbd>A</kbd> to <kbd>G</kbd>",
        "<kbd>Ins</kbd>, <kbd>Ctrl</kbd>+<kbd>B</kbd>",
        "<kbd>&lt;</kbd> <kbd>&gt;</kbd>",
    ]


def test_time_signature_cells_follow_musescores_order_with_the_two_signs():
    times = next(palette for palette in palettes() if palette["id"] == "times")
    assert [cell["key"].removeprefix("time:") for cell in times["cells"]] == ["2/4", "3/4", "4/4", "5/4", "6/4", "3/8", "4/8", "5/8", "6/8", "7/8", "9/8", "12/8", "common", "cut", "2/2", "3/2"]
    assert [cell["label"] for cell in times["cells"][12:14]] == ["Common time", "Cut time"]


def test_barline_cells_follow_musescores_order():
    barlines = next(palette for palette in palettes() if palette["id"] == "barlines")
    assert [cell["key"].removeprefix("barline:") for cell in barlines["cells"]] == ["single", "double", "forward", "backward", "dashed", "final", "heavy", "heavyDouble", "dotted"]


def test_a_lit_fret_names_its_note_as_the_score_spells_it():
    """A G♯ on the fretboard is G♯, not A♭. A pitch the score doesn't spell goes by the key there."""
    source = "\n".join((STATIC / name).read_text(encoding="utf-8") for name in page_scripts())
    names = "SHARP_NAMES|NAMES_IN_SHARP_KEYS|NAMES_IN_FLAT_KEYS|STEP_LETTERS|SHARPS_IN_ORDER|STEP_SEMITONES|ALTERATIONS"
    constants = "\n".join(re.findall(rf"^const (?:{names}) = [^;]*;", source, re.M))
    body = """
        let chosenPart = null;
        // E flat major in the first bar, E major in the second; a trill's upper note shares its note's id.
        const score = {
            notes: { sharp: ["G", 1, 3], flat: ["A", -1, 3], high: ["G", 1, 4], eSharp: ["E", 1, 4], trill: ["G", 1, 3] },
            places: { sharp: [1], flat: [1], high: [1], eSharp: [1], trill: [1] },
            timeline: { keys: [[-3, 4]] },
        };
        const at = midi => ({ dataset: { midi: String(midi), stop: "4" } });
        console.log(JSON.stringify([
            spotLabel("guitar", { id: "sharp" }, at(56)),
            spotLabel("guitar", { id: "flat" }, at(56)),
            spotLabel("guitar", { id: "high" }, at(56)),
            spotLabel("guitar", { id: "eSharp" }, at(65)),
            spotLabel("guitar", { id: "trill" }, at(58)),
            spotLabel("guitar", {}, at(56)),
            spotLabel("guitar", {}, at(61)),
        ]));
    """
    shown = run_script(constants + "\n" + page_functions() + "\n" + body)
    assert shown[:4] == ["G♯", "A♭", "G♯", "E♯"], "as the score spells each note, a guitar's written an octave up included"
    assert shown[4] == "A♯", "a trill's upper note in E major is sharp"
    assert shown[5:] == ["A♭", "D♭"], "with no note behind it, a pitch goes by the opening key, E flat major"


def test_a_lit_key_or_fret_is_titled_with_its_note_as_the_score_spells_it():
    """Hovering a lit key or fret says G♯, as the score does; an unlit one keeps its pitch's plain name."""
    source = "\n".join((STATIC / name).read_text(encoding="utf-8") for name in page_scripts())
    names = "SHARP_NAMES|NAMES_IN_SHARP_KEYS|NAMES_IN_FLAT_KEYS|STEP_LETTERS|SHARPS_IN_ORDER|STEP_SEMITONES|ALTERATIONS"
    constants = "\n".join(re.findall(rf"^const (?:{names}) = [^;]*;", source, re.M))
    # Stand-ins for the page around the keys: which panel shows, what's selected, and the elements.
    stand_ins = """
        function instrumentShown() { return true; }
        function activeKind() { return kind; }
        function activePart() { return 0; }
        function chosenNotes() { return chosen; }
        function neckOf() { return {}; }
        function placeOnNeck(neck, kind, notes) { return notes.map(note => ({ string: 3, stop: note.midi - 55, midi: note.midi, id: note.id })); }
        function showChosenSpot() {}
        function $() { return { querySelectorAll: () => spots }; }
    """
    body = """
        const playState = { data: null };
        const keyboard = { sounding: new Map(), soundingNotes: new Map(), expected: new Set(), expectedNotes: [] };
        // E major, with a B♯ and a D♭ outside it; a guitar is written an octave above where it sounds.
        const score = {
            notes: { sharp: ["G", 1, 4], bSharp: ["B", 1, 3], flat: ["D", -1, 4], fretted: ["G", 1, 4] },
            places: { sharp: [0], bSharp: [0], flat: [0], fretted: [0] },
            timeline: { keys: [[4]] },
        };
        const element = (dataset, title) => ({ dataset, title, classList: { toggle() {} }, setAttribute() {} });
        const keys = [60, 61, 68, 70].map(midi => element({ midi: String(midi) }, noteName(midi)));
        const spots = [
            element({ string: "3", stop: "1", midi: "56", where: "G string, fret 1" }, "G string, fret 1: A♭3"),
            element({ string: "3", stop: "3", midi: "58", where: "G string, fret 3" }, "G string, fret 3: B♭3"),
            element({ string: "2", stop: "0", midi: "59" }, "B string, fret 0: behind the capo"),
        ];
        const document = { querySelectorAll: () => keys };
        const titles = () => [...keys, ...spots].map(element => element.title);
        const seen = [];

        let kind = "piano";
        let chosen = [{ id: "sharp", midi: 68 }, { id: "bSharp", midi: 60 }];
        keyboard.soundingNotes.set("flat:61", { id: "flat", midi: 61, count: 1 });
        lightKeys();
        seen.push(titles().slice(0, 4));
        chosen = [];
        keyboard.soundingNotes.clear();
        lightKeys();
        seen.push(titles().slice(0, 4));

        kind = "guitar";
        chosen = [{ id: "fretted", midi: 56 }];
        lightKeys();
        seen.push(titles().slice(4));
        chosen = [];
        lightKeys();
        seen.push(titles().slice(4));
        console.log(JSON.stringify(seen));
    """
    lit_keys, unlit_keys, lit_frets, unlit_frets = run_script(constants + "\n" + page_functions() + "\n" + stand_ins + body)
    assert lit_keys == ["B♯3", "D♭4", "G♯4", "B♭4"], "chosen and sounding keys as the score spells them, B♯ in its own octave"
    assert unlit_keys == ["C4", "C♯4", "A♭4", "B♭4"], "and back to the plain names once they go out"
    assert lit_frets == ["G string, fret 1: G♯3", "G string, fret 3: B♭3", "B string, fret 0: behind the capo"]
    assert unlit_frets == ["G string, fret 1: A♭3", "G string, fret 3: B♭3", "B string, fret 0: behind the capo"]


def test_the_recordings_leave_the_memory_once_nothing_has_played_for_a_while():
    """A piano's 30 take 150 MB decoded, and stayed for as long as the window was open."""
    stand_ins = """
        const RECORDINGS_REST_AFTER = 60, AUDIO_RATE = 44100;
        const recordings = { buffers: new Map(), loading: new Map(), decoder: { decodeAudioData: async data => data }, warned: false, resting: null };
        const held = { voices: new Map() }, practice = { follower: null }, playState = { starting: null };
        let player = null, fetched = 0;
        async function fetch() { fetched++; return { ok: true, arrayBuffer: async () => ({}) }; }
        function shapeRecording() {}
        const wait = time => new Promise(resolve => setTimeout(resolve, time));
    """
    body = """
        (async () => {
          const seen = [];
          const kept = () => seen.push([recordings.buffers.size, fetched]);
          player = {};
          await Promise.all([loadRecording("a", null), loadRecording("b", null), loadRecording("a", null)]);
          await wait(200);
          kept(); // Still playing: the next time round a loop needs them.
          player = null;
          await wait(200);
          kept();
          await loadRecording("a", null);
          kept(); // Played again, it's fetched again.
          clearTimeout(recordings.resting);
          console.log(JSON.stringify(seen));
        })();
    """
    assert run_script(page_functions() + "\n" + stand_ins + body) == [[2, 2], [0, 2], [1, 3]]


def test_nothing_asks_how_a_score_plays_once_it_has_been_left():
    """A sheet still being read, opened just after a score, was asked for its notes, and the server failed on it."""
    stand_ins = """
        const playState = { wanted: 0 }, practice = {}, page = {}, asked = [];
        let player = null, scoreId = null, score = null, sheets = [], refuses = false;
        const $ = () => page;
        function stopPlaying() {}
        function timeText() { return ""; }
        function drawPracticeState() {}
        function message() {}
        function drawHistory() {}
        function drawTiles() {}
        function toast() {}
        function closeScore() { forgetPlayback(); scoreId = null; }
        async function fetchPlayback() { asked.push(scoreId); return null; }
        async function request() {
          await wait(600); // Longer than the position waits to be asked for.
          if (refuses) throw new Error("The server didn't answer.");
          return {};
        }
        const wait = time => new Promise(resolve => setTimeout(resolve, time));
        const open = id => { scoreId = id; score = { title: id }; refreshPosition(); };
    """
    body = """
        (async () => {
          open("first");
          forgetPlayback();
          scoreId = "a sheet being read"; score = null;
          await wait(500);
          open("deleted");
          await removeSheet("deleted");
          refuses = true;
          open("kept");
          await removeSheet("kept");
          await wait(500);
          console.log(JSON.stringify(asked));
        })();
    """
    assert run_script(page_functions() + "\n" + stand_ins + body) == ["kept"]


def test_the_keys_sound_rests_a_while_after_the_last_key_and_wakes_with_the_next():
    """Left open, it kept the sound card and a thread busy with silence for as long as the window was open."""
    stand_ins = """
        const KEYS_REST_AFTER = 40, USUAL_SOUND = {};
        const held = { voices: new Map(), pedal: false, pedalled: new Set() };
        const window = { AudioContext: class { state = "running"; suspend() { this.state = "suspended"; } resume() { this.state = "running"; } } };
        let keyPreview = null;
        function activePart() { return 0; }
        function keySound() { return {}; }
        function heldVoice() { return () => {}; }
        function play() {}
        const wait = time => new Promise(resolve => setTimeout(resolve, time));
    """
    body = """
        (async () => {
          const seen = [];
          holdKey("pointer", 60, 0, 0.3);
          await wait(150);
          seen.push(keyPreview.state); // Still held down.
          letGo("pointer");
          seen.push(keyPreview.state);
          await wait(150);
          seen.push(keyPreview.state);
          hearKey(62, 0);
          seen.push(keyPreview.state);
          await wait(150);
          seen.push(keyPreview.state);
          console.log(JSON.stringify(seen));
        })();
    """
    # The stand-ins come last, so they take the place of the page's functions of the same names.
    assert run_script(page_functions() + "\n" + stand_ins + body) == ["running", "running", "suspended", "running", "suspended"]


def test_two_drawings_of_a_page_are_the_same_whatever_names_were_made_up():
    # One made-up name in some tens of thousands is an m and digits, like a measure's. Taken for one,
    # it had a page nothing changed on drawn again.
    source = (STATIC / "page.js").read_text(encoding="utf-8")
    pattern = re.search(r"^const MADE_UP_NAMES = .*$", source, re.M)[0]
    page = '<g id="{0}" class="layer"><g id="{1}" class="measure"><g id="note7" class="note id-{0} spanning id-note7"/></g></g>'
    program = pattern + f"""
const key = svg => svg.replace(MADE_UP_NAMES, "");
const drawn = {json.dumps([page.format(name, "m12") for name in ("m411670", "q1x8dk3", "m41167a", "m93205")])};
console.log(JSON.stringify([new Set(drawn.map(key)).size, key(drawn[0]), key({json.dumps(page.format("m411670", "m13"))}) !== key(drawn[0])]));
"""
    done = subprocess.run([NODE, "-e", program], capture_output=True, text=True, timeout=20)
    assert done.returncode == 0, done.stderr
    same, key, another = json.loads(done.stdout)
    assert (same, another) == (1, True)
    assert key == '<g class="layer"><g id="m12" class="measure"><g id="note7" class="note  spanning id-note7"/></g></g>'
