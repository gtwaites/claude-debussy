"""Fadr API integration — stem/MIDI extraction, merged into a MusicXML score.

Fadr's (fadr.com) "main" stem task, from a single audio upload, produces 5
stems (vocals/bass/drums/melodies/instrumental), a MIDI transcription of the
melody/vocal/bass/drum stems, a MIDI + CSV chord progression, and key/tempo
detection. This module drives that pipeline end-to-end (upload -> stem task
-> poll -> download) and merges the resulting melody MIDI + chord MIDI into
one two-part MusicXML score, with chord symbols guessed from the chord MIDI
and inserted above the melody.

Requires a Fadr Plus subscription and an API key (fadr.com account -> API
tab -> Create New API Key), passed via FADR_API_KEY or --api-key.
API docs: https://fadr.com/docs/api
"""

from __future__ import annotations

import copy
import os
import re
import sys
import time
from pathlib import Path

import requests
from music21 import converter, harmony, metadata as m21_metadata
from music21 import pitch as m21_pitch, stream, tempo as m21_tempo
from music21 import key as m21_key, meter
from music21.chord import Chord

from debussy.score_io import save

_BASE_URL = "https://api.fadr.com"
_POLL_INTERVAL_SECONDS = 5
_POLL_TIMEOUT_SECONDS = 300
_CONTENT_TYPES = {"mp3": "audio/mp3", "wav": "audio/wave", "m4a": "audio/mp4", "flac": "audio/flac"}


class FadrError(RuntimeError):
    pass


class FadrClient:
    """Thin wrapper around the Fadr REST API (https://fadr.com/docs/api)."""

    def __init__(self, api_key: str | None = None, base_url: str = _BASE_URL):
        self.api_key = api_key or os.environ.get("FADR_API_KEY")
        if not self.api_key:
            raise FadrError(
                "no Fadr API key found. Set FADR_API_KEY in the environment, "
                "or pass --api-key. Get a key from fadr.com -> account -> "
                "API tab -> Create New API Key (requires Fadr Plus)."
            )
        self.base_url = base_url
        self._session = requests.Session()
        self._session.headers["Authorization"] = f"Bearer {self.api_key}"

    def _post(self, path: str, json: dict) -> dict:
        r = self._session.post(f"{self.base_url}{path}", json=json)
        r.raise_for_status()
        return r.json()

    def _get(self, path: str) -> dict:
        r = self._session.get(f"{self.base_url}{path}")
        r.raise_for_status()
        return r.json()

    def upload(self, path: Path) -> str:
        """Upload an audio file, returning the new source asset's _id."""
        ext = path.suffix.lstrip(".").lower()
        resp = self._post("/assets/upload2", {"name": path.name, "extension": ext})
        upload_url, s3_path = resp["url"], resp["s3Path"]

        put_resp = requests.put(
            upload_url,
            data=path.read_bytes(),
            headers={"Content-Type": _CONTENT_TYPES.get(ext, "application/octet-stream")},
        )
        put_resp.raise_for_status()

        resp = self._post("/assets", {
            "name": path.stem,
            "extension": ext,
            "group": f"{path.name}-debussy",
            "s3Path": s3_path,
        })
        return resp["asset"]["_id"]

    def create_stem_task(self, asset_id: str, stem_type: str = "main") -> str:
        resp = self._post("/assets/analyze/stem", {"_id": asset_id, "stemType": stem_type})
        return resp["task"]["_id"]

    def get_task(self, task_id: str) -> dict:
        return self._get(f"/tasks/{task_id}")["task"]

    def get_asset(self, asset_id: str) -> dict:
        return self._get(f"/assets/{asset_id}")["asset"]

    def download(self, asset_id: str, dest: Path, quality: str = "download") -> Path:
        url = self._get(f"/assets/download/{asset_id}/{quality}")["url"]
        r = requests.get(url)
        r.raise_for_status()
        dest.write_bytes(r.content)
        return dest

    def wait_for_completion(self, task_id: str, timeout: float = _POLL_TIMEOUT_SECONDS) -> dict:
        start = time.monotonic()
        while True:
            task = self.get_task(task_id)
            if task["status"].get("complete"):
                return task
            if task["status"].get("error"):
                raise FadrError(f"Fadr task failed: {task['status']}")
            if time.monotonic() - start > timeout:
                raise FadrError(f"timed out waiting for Fadr task {task_id} to complete")
            time.sleep(_POLL_INTERVAL_SECONDS)


# Observed naming from a real 'main' stem task response (not documented by
# Fadr): "<track>-midi" (chord-progression MIDI), "<track>-chord_csv" (same
# progression as CSV), "<track>-midi-vocals", "<track>-midi-bass",
# "<track>-midi-other" (the "melodies" stem's MIDI, minus vocals/bass/drums).
# No drum MIDI is produced. metaData.stemType is empty on all of these, so
# matching has to happen on the name suffix.
_MIDI_NAME_RE = re.compile(r"-midi(?:-(?P<suffix>[a-z]+))?$", re.IGNORECASE)
_SUFFIX_TO_ROLE = {"vocals": "vocals", "bass": "bass", "drums": "drums", "other": "melody"}


def _collect_midi_roles(client: FadrClient, midi_ids: list[str]) -> dict[str, dict]:
    """Fetch each midi asset produced by a 'main' stem task and bucket it by
    role: 'chords', 'vocals', 'bass', 'melody' (Fadr's non-vocal "melodies"
    stem), etc. Unrecognized names are kept under their raw name so callers
    can still see everything Fadr returned.
    """
    roles: dict[str, dict] = {}
    for mid in midi_ids:
        asset = client.get_asset(mid)
        name = str(asset.get("name", ""))
        m = _MIDI_NAME_RE.search(name)
        if m is None:
            roles[name] = asset
            continue
        suffix = m.group("suffix")
        role = "chords" if suffix is None else _SUFFIX_TO_ROLE.get(suffix.lower(), suffix.lower())
        roles[role] = asset
    return roles


def _pick_melody(roles: dict[str, dict], melody_source: str) -> dict:
    """Choose which extracted MIDI stands in for 'the melody'.

    Fadr's own 'melody' stem explicitly excludes vocals, but for a track
    with singing, the vocal line is usually what a musician means by "the
    melody" — so 'auto' prefers vocals and falls back to Fadr's melody stem.
    """
    if melody_source == "vocals":
        candidates = ["vocals"]
    elif melody_source == "melody":
        candidates = ["melody"]
    else:
        candidates = ["vocals", "melody"]
    for role in candidates:
        if role in roles:
            return roles[role]
    raise FadrError(
        f"no {melody_source!r} MIDI found among Fadr's output. "
        f"Roles available: {sorted(roles)}"
    )


def _first_part(parsed: stream.Score | stream.Part | stream.Stream) -> stream.Part:
    """Coerce whatever music21 parsed a MIDI file into into a single Part."""
    if isinstance(parsed, stream.Part):
        return parsed
    if isinstance(parsed, stream.Score):
        parts = list(parsed.parts)
        if not parts:
            raise FadrError("MIDI file contained no parts")
        if len(parts) == 1:
            return parts[0]
        merged = stream.Part()
        for p in parts:
            for n in p.flatten().notesAndRests:
                merged.insert(n.offset, n)
        return merged
    merged = stream.Part()
    for n in parsed.flatten().notesAndRests:
        merged.insert(n.offset, n)
    return merged


def _rescale_time(part: stream.Part, tempo_scale: float) -> stream.Part:
    """Re-time a part for a tempo multiplied by `tempo_scale`, keeping
    clock time fixed.

    Fadr's beat tracker can lock onto half (or double) the true tempo, which
    puts two real bars into every transcribed bar. Since
    seconds = quarterLength * 60 / bpm, multiplying bpm by `tempo_scale`
    means multiplying every offset and duration by `tempo_scale` too.
    The MIDI importer's Measures are invalid once durations change, so the
    part is flattened, rescaled, and handed to makeNotation for fresh
    measures, rests and ties. Time signature and instrument are kept; tempo
    marks are dropped (the caller writes a corrected one).
    """
    flat = part.flatten()
    ts = flat.getElementsByClass(meter.TimeSignature).first()
    inst = flat.getElementsByClass("Instrument").first()
    out = stream.Part()
    out.insert(0, copy.deepcopy(ts) if ts is not None else meter.TimeSignature("4/4"))
    if inst is not None:
        out.insert(0, copy.deepcopy(inst))
    factor = tempo_scale
    for n in flat.notes:
        n2 = copy.deepcopy(n)
        n2.quarterLength = float(n.quarterLength) * factor
        out.insert(float(n.offset) * factor, n2)
    return out.makeNotation()


_UNIDENTIFIED = "Chord Symbol Cannot Be Identified"


def _guess_chord_figure(c: Chord) -> str | None:
    """Guess a chord symbol (e.g. 'F#m7') for a chord parsed from MIDI.

    MIDI carries no accidental info, so music21's importer sometimes spells
    a chord inconsistently (e.g. F#-C#-Bb instead of F#-C#-A#), which makes
    chordSymbolFigureFromChord fail even though the chord itself is a plain
    triad. Retry with music21's enharmonic-respelling before giving up.
    """
    for candidate in (c, Chord(m21_pitch.simplifyMultipleEnharmonics(list(c.pitches)))):
        try:
            figure = harmony.chordSymbolFigureFromChord(candidate, includeChordType=False)
        except Exception:
            continue
        if not figure or figure == _UNIDENTIFIED:
            continue
        # chordSymbolFigureFromChord can emit figures (e.g. altered/added-tone
        # chords) that ChordSymbol's own parser then rejects — verify it
        # actually round-trips before handing it back, since build_score
        # constructs a real ChordSymbol from whatever this returns.
        try:
            harmony.ChordSymbol(figure)
        except Exception:
            continue
        return figure
    return None


def _parse_fadr_key(key_str: str) -> m21_key.Key | None:
    """Fadr reports keys like 'B:min' / 'C:maj'; convert to a music21 Key."""
    if not key_str or ":" not in key_str:
        return None
    tonic, mode = key_str.split(":", 1)
    mode = "minor" if mode.lower().startswith("min") else "major"
    try:
        return m21_key.Key(tonic, mode)
    except Exception:
        return None


def build_score(
    melody_midi: str | Path,
    chords_midi: str | Path,
    key: str | None = None,
    tempo: float | None = None,
    title: str | None = None,
    tempo_scale: float = 1.0,
) -> stream.Score:
    """Merge a monophonic melody MIDI and a block-chord MIDI into one score:
    a Melody part (with guessed chord symbols above it) and a Chords part.

    `tempo_scale` corrects a tempo-octave error in Fadr's beat tracking:
    2.0 doubles the tempo and every note value (clock time unchanged, twice
    as many bars); 0.5 halves both. The written tempo mark is scaled to match.
    """
    if tempo_scale <= 0:
        raise ValueError(f"tempo_scale must be positive, got {tempo_scale}")

    melody_part = _first_part(converter.parse(str(melody_midi)))
    chord_src = _first_part(converter.parse(str(chords_midi)))
    if tempo_scale != 1.0:
        melody_part = _rescale_time(melody_part, tempo_scale)
        chord_src = _rescale_time(chord_src, tempo_scale)
    melody_part.partName = "Melody"
    melody_part.id = "melody"

    chord_part = chord_src.chordify()
    chord_part.partName = "Chords"
    chord_part.id = "chords"

    # Insert each chord symbol into the matching Measure object (by number),
    # not at a raw offset on the Part: melody_midi and chords_midi already
    # have Measure sub-streams (from music21's MIDI import), and inserting
    # loose elements alongside those Measures at the Part level is silently
    # dropped by the MusicXML writer instead of being folded into a Measure.
    melody_measures = {m.number: m for m in melody_part.getElementsByClass(stream.Measure)}
    chord_measures = {m.number: m for m in chord_part.getElementsByClass(stream.Measure)}
    for number, chord_measure in chord_measures.items():
        melody_measure = melody_measures.get(number)
        if melody_measure is None:
            continue
        for c in chord_measure.getElementsByClass("Chord"):
            figure = _guess_chord_figure(c)
            if figure:
                melody_measure.insert(c.offset, harmony.ChordSymbol(figure))

    # Key/tempo go inside the first Measure, for the same reason chord
    # symbols do: loose Part-level elements beside Measures can be dropped.
    first = melody_part.getElementsByClass(stream.Measure).first() or melody_part
    if key:
        k = _parse_fadr_key(key)
        if k is not None:
            first.insert(0, k)

    if tempo:
        for old in list(first.getElementsByClass(m21_tempo.MetronomeMark)):
            first.remove(old)
        first.insert(0, m21_tempo.MetronomeMark(number=round(float(tempo) * tempo_scale, 2)))

    score = stream.Score()
    score.metadata = m21_metadata.Metadata()
    score.metadata.title = title or "Fadr Transcription"
    score.insert(0, melody_part)
    score.insert(0, chord_part)
    return score


def transcribe(
    audio_path: str,
    out: str | None = None,
    work_dir: str | None = None,
    api_key: str | None = None,
    keep_downloads: bool = False,
    melody_source: str = "auto",
    resume_asset_id: str | None = None,
    tempo_scale: float = 1.0,
) -> str:
    """Full pipeline: upload audio to Fadr, extract melody + chords, write MusicXML.

    Pass `resume_asset_id` (printed to stderr on every run) to skip the
    upload + stem task and reuse a previously completed Fadr asset — avoids
    re-uploading and re-paying for the same track while iterating.
    """
    audio = Path(audio_path)
    if not audio.exists():
        raise FileNotFoundError(audio)

    client = FadrClient(api_key)
    work = Path(work_dir) if work_dir else audio.parent / f"{audio.stem}_fadr"
    work.mkdir(parents=True, exist_ok=True)

    if resume_asset_id:
        asset_id = resume_asset_id
        print(f"[fadr] resuming from asset {asset_id}", file=sys.stderr)
    else:
        asset_id = client.upload(audio)
        print(f"[fadr] uploaded -> asset {asset_id}", file=sys.stderr)
        task_id = client.create_stem_task(asset_id, stem_type="main")
        print(f"[fadr] stem task {task_id} started; polling...", file=sys.stderr)
        client.wait_for_completion(task_id)
        print("[fadr] stem task complete", file=sys.stderr)

    source = client.get_asset(asset_id)
    roles = _collect_midi_roles(client, source.get("midi", []))
    if "chords" not in roles:
        raise FadrError(f"no chord-progression MIDI found. Roles available: {sorted(roles)}")
    melody_meta = _pick_melody(roles, melody_source)
    chords_meta = roles["chords"]

    melody_path = work / "melody.mid"
    chords_path = work / "chords.mid"
    client.download(melody_meta["_id"], melody_path)
    client.download(chords_meta["_id"], chords_path)

    meta = source.get("metaData") or {}
    score = build_score(
        melody_path, chords_path,
        key=meta.get("key"), tempo=meta.get("tempo"), title=audio.stem,
        tempo_scale=tempo_scale,
    )

    out_path = Path(out) if out else audio.with_suffix(".musicxml")
    save(score, out_path)

    if not keep_downloads:
        for f in (melody_path, chords_path):
            try:
                f.unlink()
            except OSError:
                pass
        try:
            work.rmdir()
        except OSError:
            pass

    return f"transcribed {audio.name} via Fadr (melody + chords) -> {out_path}"
