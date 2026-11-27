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
        assert "root 2/2   maj/min 1/2" in report
        rows = out_csv.read_text(encoding="utf-8").splitlines()
        assert rows[0].startswith("position,bar,pass,section,reference,estimate")
        assert len(rows) == 3


def _with_tempo(score: stream.Score, marks: dict[int, float]) -> stream.Score:
    """Put playback-only tempo marks (number=None, numberSounding=bpm) at the
    start of the given 1-based bars of the first part, as Finale exports them."""
    from music21 import tempo
    part = score.parts[0]
    for bar, bpm in marks.items():
        mm = tempo.MetronomeMark(number=None)
        mm.numberSounding = bpm
        part.measure(bar).insert(0, mm)
    return score


class TestUnroll:
    def test_parse_order(self) -> None:
        assert chordscore.parse_order("0, 1-3,2-3 ,5") == [0, 1, 2, 3, 2, 3, 5]
        with pytest.raises(ValueError):
            chordscore.parse_order("5-3")

    def test_unrolled_reference_scores_each_pass(self) -> None:
        # written: | C | G |, played as 1,2,1,2 ; estimate plays C G C F
        ref = _reference(["C", "G"], marks={1: "A"})
        r = chordscore.compare_chords(ref, _estimate([C, G, C, F]), order="1-2,1-2")
        assert [(b.number, b.pass_no, b.position) for b in r.bars] == [(1, 1, 1), (2, 1, 2), (1, 2, 3), (2, 2, 4)]
        assert [b.root_ok for b in r.bars] == [8, 8, 8, 0]
        assert [b.section for b in r.bars] == ["A", "A", "A", "A"]

    def test_unknown_bar_in_order_raises(self) -> None:
        with pytest.raises(ValueError):
            chordscore.compare_chords(_reference(["C"]), _estimate([C]), order="1,9")


class TestSecondsTimeBase:
    def test_tempo_map_piecewise(self) -> None:
        tm = chordscore.TempoMap([(0.0, 60.0), (4.0, 120.0)])
        assert tm.seconds(4.0) == 4.0
        assert tm.seconds(8.0) == 6.0

    def test_tempo_map_reads_playback_only_marks_from_any_part(self) -> None:
        ref = _with_tempo(_reference(["C", "G"]), {1: 60, 2: 120})
        tm = chordscore.TempoMap.from_score(ref)
        assert tm.seconds(8.0) == 6.0

    def test_tempo_change_in_reference_scored_against_constant_tempo_estimate(self) -> None:
        # Reference: bar 1 at 60 bpm (4 s), bar 2 at 120 bpm (2 s).
        # Estimate at a constant 60 bpm: C for 4 quarters (4 s), then G for 2 quarters (2 s).
        ref = _with_tempo(_reference(["C", "G"]), {1: 60, 2: 120})
        p = stream.Part()
        p.insert(0, meter.TimeSignature("4/4"))
        p.insert(0, m21_chord.Chord(C, quarterLength=4.0))
        p.insert(4, m21_chord.Chord(G, quarterLength=2.0))
        est = stream.Score()
        m = p.makeNotation()
        _with_tempo_part = stream.Score([m])
        _with_tempo(_with_tempo_part, {1: 60})
        quarters = chordscore.compare_chords(ref, _with_tempo_part)
        seconds = chordscore.compare_chords(ref, _with_tempo_part, time_base="seconds")
        assert seconds.bar_totals() == (2, 2, 2)
        # on the quarter timeline the second bar's G only covers half the bar
        assert quarters.bars[1].root_ok == 4

    def test_auto_offset_recovers_a_lead_in(self) -> None:
        ref = _with_tempo(_reference(["C", "G", "Am", "F"]), {1: 60})
        # estimate (60 bpm) has 1.5 s of silence before the same chords
        est = _with_tempo(_estimate([C, G, AM, F], offset=1.5), {1: 60})
        r = chordscore.compare_chords(ref, est, time_base="seconds", offset="auto")
        assert r.offset_fitted and abs(r.offset - 1.5) < 0.06
        assert r.frame_accuracy()[0] == 1.0

    def test_fermata_hold_shifts_everything_after_the_fermata(self) -> None:
        # Reference: 60 bpm, fermata on bar 1's whole-bar note. Playback held it 2 s
        # longer, so the estimate's bar-2 chord starts at 6 s instead of 4 s.
        from music21 import expressions as ex
        ref = _with_tempo(_reference(["C", "G"]), {1: 60})
        rest = ref.parts[0].measure(1).getElementsByClass(note.Rest).first()
        held = note.Note("C4", quarterLength=4.0)
        held.expressions.append(ex.Fermata())
        m1 = ref.parts[0].measure(1)
        m1.replace(rest, held)
        assert chordscore.fermata_positions(ref) == [4.0]
        p = stream.Part()
        p.insert(0, meter.TimeSignature("4/4"))
        p.insert(0, m21_chord.Chord(C, quarterLength=6.0))
        p.insert(6, m21_chord.Chord(G, quarterLength=4.0))
        est = _with_tempo(stream.Score([p.makeNotation()]), {1: 60})
        plain = chordscore.compare_chords(ref, est, time_base="seconds")
        fixed = chordscore.compare_chords(ref, est, time_base="seconds", fermata_hold=2.0)
        fitted = chordscore.compare_chords(ref, est, time_base="seconds", fermata_hold="auto")
        assert plain.bars[1].root_ok == 4          # G only covers the second half of 4-8 s
        assert fixed.bar_totals() == (2, 2, 2)
        assert fitted.fermata_hold_fitted and fitted.bar_totals() == (2, 2, 2)

    def test_one_fermata_ended_differently_by_two_parts_counts_once(self) -> None:
        from music21 import expressions as ex
        s = stream.Score()
        for ql in (4.0, 3.75):                       # second part ends a sixteenth early
            p = stream.Part()
            n = note.Note("C4", quarterLength=ql)
            n.expressions.append(ex.Fermata())
            p.append(n)
            p.append(note.Note("D4", quarterLength=4.0))
            s.insert(0, p)
        assert chordscore.fermata_positions(s) == [4.0]

    def test_fermata_hold_requires_seconds(self) -> None:
        with pytest.raises(ValueError):
            chordscore.compare_chords(_reference(["C"]), _estimate([C]), fermata_hold=1.0)

    def test_cli_seconds_and_auto_offset(self, tmp_path: Path, capsys) -> None:
        ref, est = tmp_path / "ref.musicxml", tmp_path / "est.musicxml"
        save(_with_tempo(_reference(["C", "G"]), {1: 60}), ref)
        save(_with_tempo(_estimate([C, G], offset=1.0), {1: 60}), est)
        assert main(["score-chords", str(ref), str(est), "--time-base", "seconds", "--offset", "auto",
                     "--summary"]) == 0
        out = capsys.readouterr().out
        assert "time base: seconds" in out and "(fitted)" in out
        assert "root 2/2" in out
