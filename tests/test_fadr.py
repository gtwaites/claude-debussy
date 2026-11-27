"""Tests for debussy.fadr — MIDI merge logic + error handling, no network calls."""

from __future__ import annotations

from pathlib import Path

import pytest
from music21 import chord as m21_chord, harmony, note, stream

from debussy import fadr
from debussy.score_io import load, save


def _write_melody_midi(path: Path) -> None:
    p = stream.Part()
    for pitch, ql in [("C5", 1.0), ("D5", 1.0), ("E5", 1.0), ("C5", 1.0)]:
        p.append(note.Note(pitch, quarterLength=ql))
    s = stream.Score()
    s.insert(0, p)
    s.write("midi", fp=str(path))


def _write_chords_midi(path: Path) -> None:
    p = stream.Part()
    p.insert(0.0, m21_chord.Chord(["C4", "E4", "G4"], quarterLength=2.0))
    p.insert(2.0, m21_chord.Chord(["G3", "B3", "D4"], quarterLength=2.0))
    s = stream.Score()
    s.insert(0, p)
    s.write("midi", fp=str(path))


class TestBuildScore:
    def test_merges_melody_and_chords_into_two_parts(self, tmp_path: Path) -> None:
        melody, chords = tmp_path / "melody.mid", tmp_path / "chords.mid"
        _write_melody_midi(melody)
        _write_chords_midi(chords)

        score = fadr.build_score(melody, chords, key="C:maj", tempo=120, title="Test Song")

        parts = list(score.parts)
        assert len(parts) == 2
        assert parts[0].partName == "Melody"
        assert parts[1].partName == "Chords"
        assert score.metadata.title == "Test Song"

    def test_chord_symbols_guessed_and_attached_to_melody(self, tmp_path: Path) -> None:
        melody, chords = tmp_path / "melody.mid", tmp_path / "chords.mid"
        _write_melody_midi(melody)
        _write_chords_midi(chords)

        score = fadr.build_score(melody, chords)
        symbols = list(score.parts[0].recurse().getElementsByClass("ChordSymbol"))
        figures = {s.figure for s in symbols}
        assert figures == {"C", "G"}

    def test_writes_valid_musicxml(self, tmp_path: Path) -> None:
        melody, chords = tmp_path / "melody.mid", tmp_path / "chords.mid"
        _write_melody_midi(melody)
        _write_chords_midi(chords)

        score = fadr.build_score(melody, chords)
        out = tmp_path / "out.musicxml"
        save(score, out)
        assert out.exists()
        assert "<score-partwise" in out.read_text(encoding="utf-8")

    def test_chord_symbols_survive_the_musicxml_round_trip(self, tmp_path: Path) -> None:
        # Regression test: inserting a ChordSymbol at a raw offset on a Part
        # that already has Measure sub-streams (as MIDI-parsed parts do) gets
        # silently dropped by the MusicXML writer instead of erroring — this
        # only shows up after an actual write + reload, not on the in-memory
        # score, so the in-memory-only assertion above isn't enough on its own.
        melody, chords = tmp_path / "melody.mid", tmp_path / "chords.mid"
        _write_melody_midi(melody)
        _write_chords_midi(chords)

        score = fadr.build_score(melody, chords)
        out = tmp_path / "out.musicxml"
        save(score, out)

        reloaded = load(out)
        figures = {s.figure for s in reloaded.parts[0].recurse().getElementsByClass("ChordSymbol")}
        assert figures == {"C", "G"}


class TestTempoScale:
    def _build(self, tmp_path: Path, scale: float) -> stream.Score:
        melody, chords = tmp_path / "melody.mid", tmp_path / "chords.mid"
        _write_melody_midi(melody)
        _write_chords_midi(chords)
        return fadr.build_score(melody, chords, tempo=60, tempo_scale=scale)

    def test_default_scale_leaves_timing_unchanged(self, tmp_path: Path) -> None:
        score = self._build(tmp_path, 1.0)
        mel = [n for n in score.parts[0].recurse().notes if not isinstance(n, harmony.ChordSymbol)]
        assert [float(n.quarterLength) for n in mel] == [1.0] * 4

    def test_doubling_doubles_note_values_bars_and_tempo_mark(self, tmp_path: Path) -> None:
        # Clock time is preserved: 4 quarters at 60 bpm == 4 halves at 120 bpm,
        # so one 4/4 bar becomes two.
        score = self._build(tmp_path, 2.0)
        mel = [n for n in score.parts[0].recurse().notes if not isinstance(n, harmony.ChordSymbol)]
        assert [n.nameWithOctave for n in mel] == ["C5", "D5", "E5", "C5"]
        assert [float(n.quarterLength) for n in mel] == [2.0] * 4
        assert [float(n.getOffsetInHierarchy(score.parts[0])) for n in mel] == [0.0, 2.0, 4.0, 6.0]
        assert len(score.parts[0].getElementsByClass(stream.Measure)) == 2
        chords = list(score.parts[1].recurse().getElementsByClass("Chord"))
        assert [float(c.getOffsetInHierarchy(score.parts[1])) for c in chords] == [0.0, 4.0]
        marks = list(score.parts[0].recurse().getElementsByClass("MetronomeMark"))
        assert [m.number for m in marks] == [120]

    def test_halving_halves_note_values(self, tmp_path: Path) -> None:
        score = self._build(tmp_path, 0.5)
        mel = [n for n in score.parts[0].recurse().notes if not isinstance(n, harmony.ChordSymbol)]
        assert [float(n.quarterLength) for n in mel] == [0.5] * 4
        assert len(score.parts[0].getElementsByClass(stream.Measure)) == 1

    def test_tempo_and_symbols_survive_round_trip_after_rescale(self, tmp_path: Path) -> None:
        score = self._build(tmp_path, 2.0)
        out = tmp_path / "out.musicxml"
        save(score, out)
        reloaded = load(out)
        figures = [s.figure for s in reloaded.parts[0].recurse().getElementsByClass("ChordSymbol")]
        assert figures == ["C", "G"]
        marks = list(reloaded.parts[0].recurse().getElementsByClass("MetronomeMark"))
        assert [m.number for m in marks] == [120]

    def test_rejects_non_positive_scale(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError):
            self._build(tmp_path, 0)


class TestGuessChordFigure:
    def test_correctly_spelled_triad(self) -> None:
        assert fadr._guess_chord_figure(m21_chord.Chord(["C4", "E4", "G4"])) == "C"

    def test_misspelled_triad_from_raw_midi_import_still_resolves(self) -> None:
        # MIDI carries no accidental info; music21's default MIDI spelling
        # picked F#-C#-Bb here instead of F#-C#-A#, which is a real F# major
        # triad. Observed live from a Fadr-extracted chord MIDI file.
        c = m21_chord.Chord(["F#2", "C#3", "B-3"])
        assert harmony.chordSymbolFigureFromChord(c) == fadr._UNIDENTIFIED
        assert fadr._guess_chord_figure(c) == "F#"

    def test_unidentifiable_cluster_returns_none(self) -> None:
        assert fadr._guess_chord_figure(m21_chord.Chord(["C4", "C#4"])) is None

    def test_never_returns_a_figure_chordsymbol_itself_rejects(self) -> None:
        # Observed live from a Fadr chord MIDI: chordSymbolFigureFromChord's
        # first guess for this voicing was 'Bm/F#addC#,B-', which
        # harmony.ChordSymbol then fails to parse ("m/f#addc# is not a
        # supported accidental type") — an asymmetry between music21's own
        # guesser and parser. _guess_chord_figure must never hand back a
        # figure it can't reconstruct; here it falls through to the
        # enharmonic-respelled candidate and finds a constructible one instead.
        c = m21_chord.Chord(["F#2", "B2", "C#3", "F#3", "B-3", "D4"])
        with pytest.raises(Exception):
            harmony.ChordSymbol(harmony.chordSymbolFigureFromChord(c, includeChordType=False))

        figure = fadr._guess_chord_figure(c)
        assert figure is not None
        harmony.ChordSymbol(figure)  # must not raise


class TestParseFadrKey:
    def test_minor_key(self) -> None:
        k = fadr._parse_fadr_key("B:min")
        assert k is not None
        assert k.mode == "minor"
        assert k.tonic.name == "B"

    def test_major_key(self) -> None:
        k = fadr._parse_fadr_key("C:maj")
        assert k is not None
        assert k.mode == "major"

    def test_malformed_key_returns_none(self) -> None:
        assert fadr._parse_fadr_key("nonsense") is None
        assert fadr._parse_fadr_key("") is None


class _StubClient:
    def __init__(self, assets_by_id: dict) -> None:
        self._assets = assets_by_id

    def get_asset(self, asset_id: str) -> dict:
        return self._assets[asset_id]


def _real_world_assets() -> dict:
    # Matches actual naming observed from a live Fadr 'main' stem task:
    # plain "-midi" is the chord-progression MIDI, "-chord_csv" its CSV
    # twin, and per-stem transcriptions suffix with vocals/bass/other.
    return {
        "k1": {"_id": "k1", "name": "song-midi", "metaData": {}},
        "k2": {"_id": "k2", "name": "song-chord_csv", "metaData": {}},
        "k3": {"_id": "k3", "name": "song-midi-vocals", "metaData": {}},
        "k4": {"_id": "k4", "name": "song-midi-bass", "metaData": {}},
        "k5": {"_id": "k5", "name": "song-midi-other", "metaData": {}},
    }


class TestCollectMidiRoles:
    def test_buckets_real_world_names_by_role(self) -> None:
        assets = _real_world_assets()
        client = _StubClient(assets)
        roles = fadr._collect_midi_roles(client, list(assets.keys()))
        assert roles["chords"]["_id"] == "k1"
        assert roles["vocals"]["_id"] == "k3"
        assert roles["bass"]["_id"] == "k4"
        assert roles["melody"]["_id"] == "k5"  # Fadr's "-other" == its melodies stem
        # the CSV twin doesn't match the -midi suffix pattern; kept under its raw name
        assert "song-chord_csv" in roles


class TestPickMelody:
    def test_auto_prefers_vocals_over_melody(self) -> None:
        assets = _real_world_assets()
        roles = fadr._collect_midi_roles(_StubClient(assets), list(assets.keys()))
        picked = fadr._pick_melody(roles, "auto")
        assert picked["_id"] == "k3"  # vocals

    def test_auto_falls_back_to_melody_when_no_vocals(self) -> None:
        assets = {k: v for k, v in _real_world_assets().items() if v["name"] != "song-midi-vocals"}
        roles = fadr._collect_midi_roles(_StubClient(assets), list(assets.keys()))
        picked = fadr._pick_melody(roles, "auto")
        assert picked["_id"] == "k5"  # melody ("-other")

    def test_explicit_source_overrides_auto_preference(self) -> None:
        assets = _real_world_assets()
        roles = fadr._collect_midi_roles(_StubClient(assets), list(assets.keys()))
        assert fadr._pick_melody(roles, "melody")["_id"] == "k5"
        assert fadr._pick_melody(roles, "vocals")["_id"] == "k3"

    def test_raises_with_available_roles_when_not_found(self) -> None:
        with pytest.raises(fadr.FadrError, match="Roles available"):
            fadr._pick_melody({"bass": {}}, "vocals")


class TestFadrClient:
    def test_missing_api_key_raises_clear_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("FADR_API_KEY", raising=False)
        with pytest.raises(fadr.FadrError, match="FADR_API_KEY"):
            fadr.FadrClient(api_key=None)
