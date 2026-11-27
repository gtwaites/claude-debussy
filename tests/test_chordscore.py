"""Tests for debussy.chordscore (bar-by-bar chord transcription scoring)."""

from __future__ import annotations

from pathlib import Path

import pytest
from music21 import chord as m21_chord, expressions, harmony, meter, note, stream

from debussy import chordscore
from debussy.cli import main
from debussy.score_io import save


def _reference(figures: list[str], marks: dict[int, str] | None = None) -> stream.Score:
    """One bar of 4/4 per figure: a chord symbol on beat 1 over a whole-bar rest."""
    p = stream.Part()
    p.partName = "Ref"
    p.insert(0, meter.TimeSignature("4/4"))
    for i, fig in enumerate(figures):
        p.insert(4.0 * i, harmony.ChordSymbol(fig))
        p.insert(4.0 * i, note.Rest(quarterLength=4.0))
    for bar, text in (marks or {}).items():
        p.insert(4.0 * (bar - 1), expressions.RehearsalMark(text))
    measured = p.makeMeasures()
    measured.partName = "Ref"
    s = stream.Score()
    s.insert(0, measured)
    return s


def _estimate(chords: list[list[str] | None], offset: float = 0.0) -> stream.Score:
    """One whole-bar block chord per entry (None = a bar of silence)."""
    p = stream.Part()
    p.partName = "Est"
    p.insert(0, meter.TimeSignature("4/4"))
    for i, pitches in enumerate(chords):
        start = 4.0 * i + offset
        if pitches is None:
            continue
        p.insert(start, m21_chord.Chord(pitches, quarterLength=4.0))
    measured = p.makeNotation()
    measured.partName = "Est"
    s = stream.Score()
    s.insert(0, measured)
    return s


C, G, AM, F = ["C3", "E3", "G3"], ["G2", "B2", "D3"], ["A2", "C3", "E3"], ["F2", "A2", "C3"]


class TestTriadQuality:
    def test_major_minor_other(self) -> None:
        assert chordscore.triad_quality({0, 4, 7}, 0) == "maj"
        assert chordscore.triad_quality({0, 3, 7}, 0) == "min"
        assert chordscore.triad_quality({0, 7}, 0) == "other"      # power chord


class TestCompareChords:
    def test_perfect_match(self) -> None:
        r = chordscore.compare_chords(_reference(["C", "G", "Am", "F"]), _estimate([C, G, AM, F]))
        assert r.frame_accuracy() == (1.0, 1.0)
        assert r.bar_totals() == (4, 4, 4)

    def test_wrong_quality_counts_for_root_only(self) -> None:
        # reference Am, estimate A major
        r = chordscore.compare_chords(_reference(["Am"]), _estimate([["A2", "C#3", "E3"]]))
        b = r.bars[0]
        assert (b.root_ok, b.majmin_ok, b.frames) == (8, 0, 8)

    def test_mediant_substitution_is_a_root_error(self) -> None:
        # reference Ab major, estimate C minor (shares C and Eb)
        r = chordscore.compare_chords(_reference(["A-"]), _estimate([["C3", "E-3", "G3"]]))
        assert r.bars[0].root_ok == 0

    def test_enharmonic_spellings_agree(self) -> None:
        r = chordscore.compare_chords(_reference(["A-"]), _estimate([["G#2", "B#2", "D#3"]]))
        assert r.bars[0].majmin_ok == 8

    def test_silence_in_estimate_is_wrong(self) -> None:
        r = chordscore.compare_chords(_reference(["C", "G"]), _estimate([C, None]))
        assert [b.root_ok for b in r.bars] == [8, 0]

    def test_lag_scan_finds_constant_offset(self) -> None:
        # estimate runs one eighth late; shifting it by +1 grid step realigns it
        ref = _reference(["C", "G", "Am", "F", "C"])
        est = _estimate([C, G, AM, F, C], offset=0.5)
        r = chordscore.compare_chords(ref, est)
        best = max(r.lag_scan, key=lambda k: r.lag_scan[k][0])
        assert best == 1
        assert r.lag_scan[1][0] > r.lag_scan[0][0]

    def test_frames_before_first_symbol_not_scored(self) -> None:
        ref = _reference(["C", "G"])
        # drop the first bar's chord symbol so scoring starts at bar 2
        first = ref.parts[0].recurse().getElementsByClass(harmony.ChordSymbol).first()
        first.activeSite.remove(first)
        r = chordscore.compare_chords(ref, _estimate([C, G]))
        assert r.bars[0].frames == 0 and r.bars[1].frames == 8

    def test_sections_from_rehearsal_marks(self) -> None:
        ref = _reference(["C", "G", "Am", "F"], marks={1: "A", 3: "B"})
        r = chordscore.compare_chords(ref, _estimate([C, G, C, F]))
        assert [b.section for b in r.bars] == ["A", "A", "B", "B"]
        assert r.bar_totals([b for b in r.bars if b.section == "B"]) == (1, 1, 2)

    def test_auto_part_picks_the_part_with_chord_symbols(self) -> None:
        ref = _reference(["C"])
        filler = stream.Part()
        filler.append(note.Note("C4", quarterLength=4.0))
        ref.insert(0, filler)
        r = chordscore.compare_chords(ref, _estimate([C]))
        assert r.ref_part_name == "Ref"

    def test_reference_without_chords_raises(self) -> None:
        empty = stream.Score()
        p = stream.Part()
        p.append(note.Rest(quarterLength=4.0))
        empty.insert(0, p)
        with pytest.raises(ValueError):
            chordscore.compare_chords(empty, _estimate([C]))


class TestCli:
    def test_score_chords_command_writes_report_and_csv(self, tmp_path: Path, capsys) -> None:
        ref, est, out_csv = tmp_path / "ref.musicxml", tmp_path / "est.musicxml", tmp_path / "s.csv"
        save(_reference(["C", "G"]), ref)
        save(_estimate([C, ["G2", "B-2", "D3"]]), est)   # second bar: Gm for G
        assert main(["score-chords", str(ref), str(est), "--csv", str(out_csv)]) == 0
        report = capsys.readouterr().out
        assert "bars:             root 2/2   maj/min 1/2" in report
        rows = out_csv.read_text(encoding="utf-8").splitlines()
        assert rows[0].startswith("bar,section,reference,estimate")
        assert len(rows) == 3
