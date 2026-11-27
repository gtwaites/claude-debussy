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
tempo octave with `debussy fadr --tempo-scale`. A reference with repeats,
endings or D.S./coda jumps must be unrolled into performance order first:
pass `order` (e.g. "0,1-21,8-19,22-34,8-17,35-71"), a list of measure
numbers / ranges, and the reference is rebuilt in that order. Bars are then
reported by performed position, with the written bar number alongside.
"""

from __future__ import annotations

import copy
import csv
from bisect import bisect_right
from dataclasses import dataclass, field
from pathlib import Path

from music21 import chord as m21_chord, expressions, harmony, stream, tempo as m21_tempo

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
    number: int                 # written bar number
    section: str | None
    reference: list[str]
    estimate: list[str]
    frames: int
    root_ok: int
    majmin_ok: int
    position: int = 0           # 1-based performed position (== order in the unrolled timeline)
    pass_no: int = 1            # how many times this written bar has been played so far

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
    time_base: str = "quarters"             # "quarters" | "seconds"
    offset: float = 0.0                     # estimate offset applied (time-base units)
    offset_fitted: bool = False
    lag_step: float = 0.5                   # one lag-scan step, in time-base units
    fermata_hold: float = 0.0               # extra seconds per reference fermata
    fermata_hold_fitted: bool = False
    fermatas: int = 0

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


def parse_order(spec: str) -> list[int]:
    """'0,1-21,8-19' -> [0, 1, 2, ..., 21, 8, ..., 19]."""
    out: list[int] = []
    for tok in spec.replace(" ", "").split(","):
        if not tok:
            continue
        if "-" in tok[1:]:
            i = tok.index("-", 1)
            a, b = int(tok[:i]), int(tok[i + 1:])
            if b < a:
                raise ValueError(f"descending range {tok!r} in order spec")
            out.extend(range(a, b + 1))
        else:
            out.append(int(tok))
    if not out:
        raise ValueError("empty order spec")
    return out


def unroll(score: stream.Score, order: list[int]) -> stream.Score:
    """Rebuild `score` with its measures in performance order `order`.

    Each part gets deep copies of its measures, appended in sequence, so the
    result has one linear timeline. Written measure numbers are kept, so a
    repeated bar appears more than once with the same number.
    """
    out = stream.Score()
    for part in score.parts:
        by_number: dict[int, stream.Measure] = {}
        for m in part.getElementsByClass(stream.Measure):
            by_number.setdefault(m.number, m)
        missing = sorted({n for n in order if n not in by_number})
        if missing:
            raise ValueError(f"order refers to bars not in part {part.partName!r}: {missing}")
        new = stream.Part()
        new.partName = part.partName
        inst = part.getInstrument(returnDefault=False)
        if inst is not None:
            new.insert(0, copy.deepcopy(inst))
        t = 0.0
        for n in order:
            m = copy.deepcopy(by_number[n])
            new.insert(t, m)
            t += float(m.duration.quarterLength)
        out.insert(0, new)
    return out


class TempoMap:
    """Piecewise-constant tempo: maps a quarter-note offset to seconds."""

    def __init__(self, marks: list[tuple[float, float]], default_bpm: float = 120.0,
                 holds: list[float] | None = None, hold_seconds: float = 0.0):
        # `holds`: quarter positions (e.g. the end of a fermata note) after which
        # playback pauses for an extra `hold_seconds`.
        self.holds = sorted(set(holds or []))
        self.hold_seconds = hold_seconds
        first: dict[float, float] = {}
        for o, b in marks:
            first.setdefault(o, b)                        # first mark found at an offset wins
        marks = sorted(first.items())
        if not marks:
            marks = [(0.0, default_bpm)]
        if marks[0][0] > 0:
            marks.insert(0, (0.0, marks[0][1]))          # extend the first tempo back to 0
        self.offsets = [o for o, _ in marks]
        self.bpms = [b for _, b in marks]
        self.cum = [0.0]
        for i in range(1, len(marks)):
            self.cum.append(self.cum[-1] + (self.offsets[i] - self.offsets[i - 1]) * 60.0 / self.bpms[i - 1])

    def seconds(self, q: float) -> float:
        i = max(bisect_right(self.offsets, q) - 1, 0)
        s = self.cum[i] + (q - self.offsets[i]) * 60.0 / self.bpms[i]
        if self.hold_seconds and self.holds:
            s += self.hold_seconds * bisect_right(self.holds, q + 1e-9)
        return s

    def with_holds(self, holds: list[float], hold_seconds: float) -> "TempoMap":
        tm = TempoMap.__new__(TempoMap)
        tm.offsets, tm.bpms, tm.cum = self.offsets, self.bpms, self.cum
        tm.holds, tm.hold_seconds = sorted(set(holds)), hold_seconds
        return tm

    @classmethod
    def from_score(cls, score: stream.Score) -> "TempoMap":
        """Collect metronome marks from every part (they often live on one staff only).
        Uses the written number, else the playback (<sound tempo>) number."""
        marks = []
        for part in score.parts:
            for mm in part.recurse().getElementsByClass(m21_tempo.MetronomeMark):
                bpm = mm.number if mm.number is not None else mm.numberSounding
                if not bpm:
                    continue
                ref_ql = float(mm.referent.quarterLength) if mm.referent is not None else 1.0
                marks.append((float(mm.getOffsetInHierarchy(part)), float(bpm) * ref_ql))
        return cls(marks)


def fermata_positions(score: stream.Score) -> list[float]:
    """Quarter positions where a fermata ends, one per fermata.

    Different parts often end the same fermata at slightly different points
    (e.g. one part's last note is a sixteenth shorter), so ends within
    `merge_window` quarters of each other are treated as a single fermata,
    placed at the latest end.
    """
    merge_window = 1.0
    pos: set[float] = set()
    for part in score.parts:
        for n in part.recurse().notes:
            if any(isinstance(x, expressions.Fermata) for x in n.expressions):
                pos.add(round(float(n.getOffsetInHierarchy(part)) + float(n.quarterLength), 6))
    merged: list[float] = []
    for q in sorted(pos):
        if merged and q - merged[-1] <= merge_window:
            merged[-1] = q
        else:
            merged.append(q)
    return merged


def _to_seconds(events: list[ChordEvent], tm: TempoMap) -> list[ChordEvent]:
    return [ChordEvent(tm.seconds(e.start), tm.seconds(e.end), e.root, e.quality, e.label) for e in events]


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
    order: str | list[int] | None = None,
    time_base: str = "quarters",
    offset: float | str = 0.0,
    fermata_hold: float | str = 0.0,
) -> ChordScore:
    """See the module docstring. `time_base="seconds"` maps each score through
    its own tempo marks before comparing, which is needed when the reference
    changes tempo but the estimate has one constant tempo (as Fadr's does).
    `offset` shifts the estimate (estimate time = reference time + offset, in
    the time base's units); "auto" fits it by maximising root agreement.
    `fermata_hold` (seconds time base only) adds that many seconds of pause
    after every fermata in the reference; "auto" fits it jointly with the
    offset."""
    if time_base not in ("quarters", "seconds"):
        raise ValueError(f"time_base must be 'quarters' or 'seconds', got {time_base!r}")
    ref_score = reference if isinstance(reference, stream.Score) else load(reference)
    est_score = estimate if isinstance(estimate, stream.Score) else load(estimate)
    if order:
        ref_score = unroll(ref_score, parse_order(order) if isinstance(order, str) else order)
    rp = _pick_part(ref_score, ref_part)
    ep = _pick_part(est_score, est_part)

    ref_tl = _Timeline(chord_events(rp))
    if not ref_tl.events:
        raise ValueError(f"reference part {rp.partName!r} has no chords to score against")
    first_ref = ref_tl.starts[0]

    holds: list[float] = []
    if time_base == "seconds":
        base_tm = TempoMap.from_score(ref_score)
        holds = fermata_positions(ref_score)
        est_tl = _Timeline(_to_seconds(chord_events(ep), TempoMap.from_score(est_score)))
        lag_step = 0.25
    else:
        if fermata_hold not in (0, 0.0, "0"):
            raise ValueError("fermata_hold needs time_base='seconds'")
        est_tl = _Timeline(chord_events(ep))
        lag_step = grid

    # Section marks may live in any part (often only the top staff).
    marks = sorted({mk for p in ref_score.parts for mk in _sections(p)})
    mark_starts = [o for o, _ in marks]

    def section_at(t: float) -> str | None:
        i = bisect_right(mark_starts, t) - 1
        return marks[i][1] if i >= 0 else None

    measures = list(rp.getElementsByClass(stream.Measure))
    end = float(rp.highestTime)
    frames: list[float] = []
    t = grid / 2
    while t < end:
        frames.append(t)
        t += grid
    ref_frames = [(t, ref_tl.at(t)) for t in frames if t >= first_ref]
    ref_frames = [(t, r) for t, r in ref_frames if r is not None]

    def mapper(hold: float):
        if time_base == "seconds":
            return base_tm.with_holds(holds, hold).seconds
        return float

    def accuracy(shift: float, to_est) -> tuple[float, float]:
        if not ref_frames:
            return 0.0, 0.0
        rok = mok = 0
        for t, r in ref_frames:
            e = est_tl.at(to_est(t) + shift)
            if e and e.root == r.root:
                rok += 1
                mok += e.quality == r.quality
        return rok / len(ref_frames), mok / len(ref_frames)

    def fit_offset(to_est, lo: float, hi: float, step: float) -> tuple[float, tuple[float, float]]:
        cands = [lo + i * step for i in range(int(round((hi - lo) / step)) + 1)]
        accs = [accuracy(c, to_est) for c in cands]
        best = max(accs)
        # Frames are discrete, so accuracy is flat over a window of offsets;
        # take the middle of the optimal window, not its edge.
        tops = [c for c, a in zip(cands, accs) if a == best]
        return tops[len(tops) // 2], best

    hold_fitted = fermata_hold == "auto"
    fitted = offset == "auto"
    span = 10.0 if time_base == "seconds" else 32.0
    fine = lag_step / 5
    if hold_fitted and not holds:
        hold_fitted, fermata_hold = False, 0.0
    if hold_fitted:
        # coarse grid over (hold, offset), then refine both
        best = (-1.0, 0.0, 0.0)
        for h in [i * 0.25 for i in range(0, 17)]:            # 0 .. 4 s
            to_est = mapper(h)
            if fitted:
                o, a = fit_offset(to_est, -span, span, 0.25)
            else:
                o, a = float(offset), accuracy(float(offset), to_est)
            if a[0] > best[0]:
                best = (a[0], h, o)
        _, h0, o0 = best
        best = (-1.0, h0, o0)
        for h in [max(0.0, h0 - 0.25 + i * 0.05) for i in range(11)]:
            to_est = mapper(h)
            if fitted:
                o, a = fit_offset(to_est, o0 - 0.5, o0 + 0.5, fine)
            else:
                o, a = float(offset), accuracy(float(offset), to_est)
            if a[0] > best[0]:
                best = (a[0], h, o)
        _, hold, off = best
    else:
        hold = float(fermata_hold)
        if fitted:
            off, _ = fit_offset(mapper(hold), -span, span, fine)
        else:
            off = float(offset)
    to_est_time = mapper(hold)

    lag = {k: accuracy(off + k * lag_step, to_est_time) for k in range(-max_shift, max_shift + 1)}

    bars: list[BarScore] = []
    seen: dict[int, int] = {}
    for pos, m in enumerate(measures, start=1):
        seen[m.number] = seen.get(m.number, 0) + 1
        m_start = float(m.offset)
        m_end = m_start + float(m.duration.quarterLength)
        refs: list[str] = []
        ests: list[str] = []
        n = rok = mok = 0
        for t in frames:
            if not m_start <= t < m_end:
                continue
            e = est_tl.at(to_est_time(t) + off)
            el = e.label if e else "-"
            if not ests or ests[-1] != el:
                ests.append(el)
            r = ref_tl.at(t) if t >= first_ref else None
            if r is None:
                continue
            if not refs or refs[-1] != r.label:
                refs.append(r.label)
            n += 1
            if e and e.root == r.root:
                rok += 1
                mok += e.quality == r.quality
        bars.append(BarScore(m.number, section_at(m_start), refs, ests, n, rok, mok,
                             position=pos, pass_no=seen[m.number]))

    return ChordScore(
        bars=bars, lag_scan=lag, threshold=threshold, grid=grid,
        ref_part_name=rp.partName or "?", est_part_name=ep.partName or "?",
        sections=[name for _, name in marks],
        time_base=time_base, offset=off, offset_fitted=fitted, lag_step=lag_step,
        fermata_hold=hold, fermata_hold_fitted=hold_fitted, fermatas=len(holds),
    )


def _runs(bars: list[BarScore]) -> list[list[BarScore]]:
    """Split bars into contiguous runs of the same section, in performed order."""
    runs: list[list[BarScore]] = []
    for b in bars:
        if runs and runs[-1][-1].section == b.section and runs[-1][-1].position == b.position - 1:
            runs[-1].append(b)
        else:
            runs.append([b])
    return runs


def _bar_label(b: BarScore) -> str:
    return f"{b.number}" if b.pass_no == 1 else f"{b.number}({b.pass_no})"


def write_csv(result: ChordScore, path: str | Path) -> None:
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["position", "bar", "pass", "section", "reference", "estimate", "frames",
                    "root_ok", "majmin_ok", "bar_root_correct", "bar_majmin_correct"])
        for b in result.bars:
            rc, mc = b.root_correct(result.threshold), b.majmin_correct(result.threshold)
            w.writerow([b.position, b.number, b.pass_no, b.section or "", " ".join(b.reference),
                        " ".join(b.estimate), b.frames, b.root_ok, b.majmin_ok,
                        "" if rc is None else rc, "" if mc is None else mc])


def format_report(result: ChordScore, show_bars: bool = True) -> str:
    th = result.threshold
    repeated = any(b.pass_no > 1 for b in result.bars)
    unit = "s" if result.time_base == "seconds" else "quarters"
    lines = [
        "# chord score",
        f"reference part: {result.ref_part_name}   estimate part: {result.est_part_name}",
        f"grid: {result.grid} quarters   bar correct if >= {th:.0%} of frames",
        f"time base: {result.time_base}   estimate offset: {result.offset:+.2f} {unit}"
        + ("  (fitted)" if result.offset_fitted else "")
        + (f"\nfermata hold: {result.fermata_hold:.2f} s x {result.fermatas} fermatas"
           + ("  (fitted)" if result.fermata_hold_fitted else "")
           if result.time_base == "seconds" and (result.fermata_hold or result.fermata_hold_fitted) else ""),
        "",
        f"lag scan (estimate shifted by steps of {result.lag_step:g} {unit} around the offset; "
        "+ = estimate read later):",
    ]
    best = max(result.lag_scan, key=lambda k: result.lag_scan[k][0])
    for k, (r, m) in sorted(result.lag_scan.items()):
        flag = "  <- best" if k == best else ""
        lines.append(f"  {k:+d}: root {r:6.1%}   maj/min {m:6.1%}{flag}")

    r_ok, m_ok, n = result.bar_totals()
    fr, fm = result.frame_accuracy()
    lines += ["", f"frames (at offset): root {fr:.1%}   maj/min {fm:.1%}",
              f"bars:               root {r_ok}/{n}   maj/min {m_ok}/{n}"]

    if result.sections:
        lines += ["", "by section (in performed order):"]
        for run in _runs(result.scored_bars):
            r_ok, m_ok, n = result.bar_totals(run)
            name = run[0].section or "(before first mark)"
            if repeated and run[0].pass_no > 1:
                name += f" pass {run[0].pass_no}"
            lines.append(f"  {name:<12} bars {run[0].number}-{run[-1].number}: "
                         f"root {r_ok}/{n}   maj/min {m_ok}/{n}")

    if show_bars:
        head = "pos  bar     " if repeated else "bar  "
        lines += ["", head + "sect  reference      estimate             root  maj/min"]
        for b in result.bars:
            rf = f"{b.root_ok}/{b.frames}" if b.frames else ""
            mf = f"{b.majmin_ok}/{b.frames}" if b.frames else ""
            mark = "" if not b.frames else ("  " if b.majmin_correct(th) else (" ~" if b.root_correct(th) else " x"))
            lead = f"{b.position:3d}  {_bar_label(b):<6}  " if repeated else f"{b.number:3d}  "
            lines.append(f"{lead}{(b.section or ''):<4}  {' '.join(b.reference) or '(none)':<13}  "
                         f"{' '.join(b.estimate):<19}  {rf:>4}  {mf:>5}{mark}")
        lines.append("  (x = root wrong, ~ = root right but maj/min wrong"
                     + ("; 8(2) = second time through bar 8)" if repeated else ")"))
    return "\n".join(lines)


def score_chords(
    reference: str, estimate: str, ref_part: int | None = None, est_part: int | None = None,
    grid: float = 0.5, threshold: float = 0.75, csv_out: str | None = None, show_bars: bool = True,
    order: str | None = None, max_shift: int = 2, time_base: str = "quarters",
    offset: float | str = 0.0, fermata_hold: float | str = 0.0,
) -> str:
    result = compare_chords(reference, estimate, ref_part=ref_part, est_part=est_part,
                            grid=grid, threshold=threshold, order=order, max_shift=max_shift,
                            time_base=time_base, offset=offset, fermata_hold=fermata_hold)
    if csv_out:
        write_csv(result, csv_out)
    return format_report(result, show_bars=show_bars)
