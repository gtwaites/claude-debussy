"""Score an estimated chord transcription against a reference, bar by bar.

Typical use: compare `debussy fadr` output against an engraved arrangement
of the same recording.

Each side is read from one part of its score:
  * a part that has chord symbols contributes those symbols, each held until
    the next one;
  * a part without chord symbols contributes its sounding notes (concert
    pitch), chordified; time where nothing sounds counts as "no chord".

Both are sampled on a regular grid (default: the midpoint of every eighth
note). At each frame, two comparisons are made, both at pitch-class level so
enharmonic spellings (G#/Ab) agree:
  * root     — root pitch classes match;
  * maj/min  — roots match and the triad quality (major / minor, from the
               third above the root) matches.
A frame in which the estimate has no chord is wrong. Frames before the
reference's first chord symbol are not scored. A bar is "correct" when at
least `threshold` of its scored frames are correct.

A lag scan re-scores with the estimate shifted by whole grid steps, to expose
any constant misalignment between the two scores.

Assumptions: both scores start at the same musical instant and share a
quarter-note timeline (same tempo mapping) — e.g. after correcting Fadr's
tempo octave with `debussy fadr --tempo-scale`.
"""

from __future__ import annotations

import csv
from bisect import bisect_right
from dataclasses import dataclass, field
from pathlib import Path

from music21 import chord as m21_chord, expressions, harmony, stream

from debussy.score_io import load

PC_NAMES = ["C", "C#", "D", "Eb", "E", "F", "F#", "G", "Ab", "A", "Bb", "B"]


@dataclass(frozen=True)
class ChordEvent:
    start: float
    end: float
    root: int
    quality: str          # "maj" | "min" | "other"
    label: str


@dataclass
class BarScore:
    number: int
    section: str | None
    reference: list[str]
    estimate: list[str]
    frames: int
    root_ok: int
    majmin_ok: int

    def root_correct(self, threshold: float) -> bool | None:
        return None if not self.frames else self.root_ok >= threshold * self.frames

    def majmin_correct(self, threshold: float) -> bool | None:
        return None if not self.frames else self.majmin_ok >= threshold * self.frames


@dataclass
class ChordScore:
    bars: list[BarScore]
    lag_scan: dict[int, tuple[float, float]]   # shift (grid steps) -> (root, majmin) frame accuracy
    threshold: float
    grid: float
    ref_part_name: str
    est_part_name: str
    sections: list[str] = field(default_factory=list)

    @property
    def scored_bars(self) -> list[BarScore]:
        return [b for b in self.bars if b.frames]

    def frame_accuracy(self) -> tuple[float, float]:
        return self.lag_scan[0]

    def bar_totals(self, bars: list[BarScore] | None = None) -> tuple[int, int, int]:
        bars = self.scored_bars if bars is None else [b for b in bars if b.frames]
        return (
            sum(bool(b.root_correct(self.threshold)) for b in bars),
            sum(bool(b.majmin_correct(self.threshold)) for b in bars),
            len(bars),
        )


def triad_quality(pcs: set[int], root: int) -> str:
    """'maj' / 'min' from the third above the root; 'other' if there is none."""
    iv = {(p - root) % 12 for p in pcs}
    if 4 in iv and 3 not in iv:
        return "maj"
    if 3 in iv and 4 not in iv:
        return "min"
    if 4 in iv and 3 in iv:
        return "maj" if 7 in iv and 8 not in iv else "other"
    return "other"


def _label(root: int, quality: str) -> str:
    return PC_NAMES[root] + {"maj": "", "min": "m"}.get(quality, "?")


def _chord_symbol_count(part: stream.Part) -> int:
    return len(part.recurse().getElementsByClass(harmony.ChordSymbol))


def _pick_part(score: stream.Score, index: int | None) -> stream.Part:
    parts = list(score.parts)
    if not parts:
        raise ValueError("score has no parts")
    if index is not None:
        if not 0 <= index < len(parts):
            raise ValueError(f"part index {index} out of range (score has {len(parts)} parts)")
        return parts[index]
    best = max(parts, key=_chord_symbol_count)
    return best if _chord_symbol_count(best) else parts[0]


def chord_events(part: stream.Part) -> list[ChordEvent]:
    """Chord events from a part: its chord symbols if it has any, else its sounding notes."""
    flat = part.flatten()
    symbols = sorted(flat.getElementsByClass(harmony.ChordSymbol), key=lambda c: float(c.offset))
    events: list[ChordEvent] = []
    if symbols:
        end_of_part = float(flat.highestTime)
        for i, cs in enumerate(symbols):
            if not cs.pitches:          # N.C. / no-chord symbols
                continue
            root = cs.root().pitchClass
            q = triad_quality({p.pitchClass for p in cs.pitches}, root)
            end = float(symbols[i + 1].offset) if i + 1 < len(symbols) else end_of_part
            events.append(ChordEvent(float(cs.offset), end, root, q, cs.figure))
        return events

    sounding = part.toSoundingPitch() if part.atSoundingPitch is False else part
    for c in sounding.chordify().flatten().notes:
        if isinstance(c, harmony.ChordSymbol):
            continue
        pitches = list(c.pitches)
        if not pitches:
            continue
        try:
            root = m21_chord.Chord(pitches).root().pitchClass
        except Exception:
            continue
        q = triad_quality({p.pitchClass for p in pitches}, root)
        start = float(c.offset)
        events.append(ChordEvent(start, start + float(c.quarterLength), root, q, _label(root, q)))
    events.sort(key=lambda e: e.start)
    return events


class _Timeline:
    def __init__(self, events: list[ChordEvent]):
        self.events = events
        self.starts = [e.start for e in events]

    def at(self, t: float) -> ChordEvent | None:
        i = bisect_right(self.starts, t) - 1
        if i >= 0 and self.events[i].end > t:
            return self.events[i]
        return None


def _sections(part: stream.Part) -> list[tuple[float, str]]:
    marks = []
    for m in part.recurse().getElementsByClass(expressions.RehearsalMark):
        marks.append((float(m.getOffsetInHierarchy(part)), str(m.content)))
    return sorted(set(marks))


def compare_chords(
    reference: str | Path | stream.Score,
    estimate: str | Path | stream.Score,
    ref_part: int | None = None,
    est_part: int | None = None,
    grid: float = 0.5,
    threshold: float = 0.75,
    max_shift: int = 2,
) -> ChordScore:
    ref_score = reference if isinstance(reference, stream.Score) else load(reference)
    est_score = estimate if isinstance(estimate, stream.Score) else load(estimate)
    rp = _pick_part(ref_score, ref_part)
    ep = _pick_part(est_score, est_part)

    ref_tl = _Timeline(chord_events(rp))
    est_tl = _Timeline(chord_events(ep))
    if not ref_tl.events:
        raise ValueError(f"reference part {rp.partName!r} has no chords to score against")
    first_ref = ref_tl.starts[0]

    # Section marks may live in any part (often only the top staff).
    marks = sorted({mk for p in ref_score.parts for mk in _sections(p)})
    mark_starts = [o for o, _ in marks]

    def section_at(t: float) -> str | None:
        i = bisect_right(mark_starts, t) - 1
        return marks[i][1] if i >= 0 else None

    measures = list(rp.getElementsByClass(stream.Measure))
    end = max(float(rp.highestTime), float(ep.highestTime))
    frames = []
    t = grid / 2
    while t < end:
        frames.append(t)
        t += grid

    def frame_hits(t: float, shift: float) -> tuple[bool, bool, ChordEvent | None, ChordEvent | None]:
        r = ref_tl.at(t) if t >= first_ref else None
        e = est_tl.at(t + shift)
        root_ok = bool(r and e and e.root == r.root)
        return root_ok, bool(root_ok and e.quality == r.quality), r, e

    lag: dict[int, tuple[float, float]] = {}
    for k in range(-max_shift, max_shift + 1):
        n = rok = mok = 0
        for t in frames:
            hit_r, hit_m, r, _ = frame_hits(t, k * grid)
            if r is None:
                continue
            n += 1
            rok += hit_r
            mok += hit_m
        lag[k] = (rok / n, mok / n) if n else (0.0, 0.0)

    bars: list[BarScore] = []
    for m in measures:
        m_start = float(m.offset)
        m_end = m_start + float(m.duration.quarterLength)
        refs: list[str] = []
        ests: list[str] = []
        n = rok = mok = 0
        for t in frames:
            if not m_start <= t < m_end:
                continue
            hit_r, hit_m, r, e = frame_hits(t, 0.0)
            el = e.label if e else "-"
            if not ests or ests[-1] != el:
                ests.append(el)
            if r is None:
                continue
            if not refs or refs[-1] != r.label:
                refs.append(r.label)
            n += 1
            rok += hit_r
            mok += hit_m
        bars.append(BarScore(m.number, section_at(m_start), refs, ests, n, rok, mok))

    return ChordScore(
        bars=bars, lag_scan=lag, threshold=threshold, grid=grid,
        ref_part_name=rp.partName or "?", est_part_name=ep.partName or "?",
        sections=[name for _, name in marks],
    )


def write_csv(result: ChordScore, path: str | Path) -> None:
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["bar", "section", "reference", "estimate", "frames", "root_ok", "majmin_ok",
                    "bar_root_correct", "bar_majmin_correct"])
        for b in result.bars:
            w.writerow([b.number, b.section or "", " ".join(b.reference), " ".join(b.estimate),
                        b.frames, b.root_ok, b.majmin_ok,
                        "" if b.root_correct(result.threshold) is None else b.root_correct(result.threshold),
                        "" if b.majmin_correct(result.threshold) is None else b.majmin_correct(result.threshold)])


def format_report(result: ChordScore, show_bars: bool = True) -> str:
    th = result.threshold
    lines = [
        "# chord score",
        f"reference part: {result.ref_part_name}   estimate part: {result.est_part_name}",
        f"grid: {result.grid} quarters   bar correct if >= {th:.0%} of frames",
        "",
        "lag scan (estimate shifted by grid steps; + = estimate read later):",
    ]
    best = max(result.lag_scan, key=lambda k: result.lag_scan[k][0])
    for k, (r, m) in sorted(result.lag_scan.items()):
        flag = "  <- best" if k == best else ""
        lines.append(f"  {k:+d}: root {r:6.1%}   maj/min {m:6.1%}{flag}")

    r_ok, m_ok, n = result.bar_totals()
    fr, fm = result.frame_accuracy()
    lines += ["", f"frames (shift 0): root {fr:.1%}   maj/min {fm:.1%}",
              f"bars:             root {r_ok}/{n}   maj/min {m_ok}/{n}"]

    if result.sections:
        lines += ["", "by section:"]
        order: list[str | None] = []
        for b in result.scored_bars:
            if b.section not in order:
                order.append(b.section)
        for sec in order:
            sb = [b for b in result.scored_bars if b.section == sec]
            r_ok, m_ok, n = result.bar_totals(sb)
            lines.append(f"  {sec or '(before first mark)':<6} bars {sb[0].number}-{sb[-1].number}: "
                         f"root {r_ok}/{n}   maj/min {m_ok}/{n}")

    if show_bars:
        lines += ["", "bar  sect  reference      estimate             root  maj/min"]
        for b in result.bars:
            rf = f"{b.root_ok}/{b.frames}" if b.frames else ""
            mf = f"{b.majmin_ok}/{b.frames}" if b.frames else ""
            mark = "" if not b.frames else ("  " if b.majmin_correct(th) else (" ~" if b.root_correct(th) else " x"))
            lines.append(f"{b.number:3d}  {(b.section or ''):<4}  {' '.join(b.reference) or '(none)':<13}  "
                         f"{' '.join(b.estimate):<19}  {rf:>4}  {mf:>5}{mark}")
        lines.append("  (x = root wrong, ~ = root right but maj/min wrong)")
    return "\n".join(lines)


def score_chords(
    reference: str, estimate: str, ref_part: int | None = None, est_part: int | None = None,
    grid: float = 0.5, threshold: float = 0.75, csv_out: str | None = None, show_bars: bool = True,
) -> str:
    result = compare_chords(reference, estimate, ref_part=ref_part, est_part=est_part,
                            grid=grid, threshold=threshold)
    if csv_out:
        write_csv(result, csv_out)
    return format_report(result, show_bars=show_bars)
