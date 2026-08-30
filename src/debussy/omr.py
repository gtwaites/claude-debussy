"""Optical music recognition (OMR) via Audiveris -- scanned/typeset PDF or
image -> MusicXML.

Audiveris (https://github.com/Audiveris/audiveris) is a separate Java
application, not a Python package -- it must be installed independently
(needs a Java 17+ runtime) and is driven here through its batch CLI:
`Audiveris -batch -transcribe -export -output DIR -- input.pdf`. The
resulting .mxl is then loaded and re-saved through music21 like any other
import, so the rest of the debussy CLI can work with it normally.

Note: Audiveris ships with no OCR language data by default, so chord-symbol
and lyric text on the page won't be recognized until an English tessdata
file is installed into its config/tessdata folder (see the Audiveris docs).
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

from debussy.score_io import load, save

_WINDOWS_DEFAULT_PATH = r"C:\Program Files\Audiveris\Audiveris.exe"


class OmrError(RuntimeError):
    pass


def _find_audiveris(explicit: str | None) -> str:
    if explicit:
        return explicit
    env = os.environ.get("AUDIVERIS_PATH")
    if env:
        return env
    found = shutil.which("Audiveris") or shutil.which("audiveris")
    if found:
        return found
    if os.name == "nt" and Path(_WINDOWS_DEFAULT_PATH).exists():
        return _WINDOWS_DEFAULT_PATH
    raise OmrError(
        "Audiveris not found. Install it from "
        "https://github.com/Audiveris/audiveris/releases (requires a Java "
        "17+ runtime), then pass --audiveris-path or set AUDIVERIS_PATH."
    )


def transcribe(
    input_path: str,
    out: str | None = None,
    work_dir: str | None = None,
    audiveris_path: str | None = None,
    keep_intermediate: bool = False,
) -> str:
    """Run Audiveris OMR on a PDF/image and write the result as MusicXML."""
    src = Path(input_path)
    if not src.exists():
        raise FileNotFoundError(src)

    exe = _find_audiveris(audiveris_path)
    work = Path(work_dir) if work_dir else src.parent / f"{src.stem}_omr"
    work.mkdir(parents=True, exist_ok=True)

    result = subprocess.run(
        [exe, "-batch", "-transcribe", "-export", "-output", str(work), "--", str(src)],
        capture_output=True, text=True,
    )
    mxl_path = work / f"{src.stem}.mxl"
    if not mxl_path.exists():
        raise OmrError(
            f"Audiveris did not produce {mxl_path.name} (exit {result.returncode}). "
            f"stderr tail:\n{result.stderr[-2000:]}"
        )

    score = load(mxl_path)
    out_path = Path(out) if out else src.with_suffix(".musicxml")
    save(score, out_path)

    if not keep_intermediate:
        for f in work.iterdir():
            if f.suffix in (".mxl", ".omr") or f.name.endswith(".log"):
                try:
                    f.unlink()
                except OSError:
                    pass
        try:
            work.rmdir()
        except OSError:
            pass

    return f"OMR'd {src.name} -> {out_path}"
