"""Tests for debussy.omr -- Audiveris CLI wiring, executable discovery, and
the OMR-output -> MusicXML conversion. Audiveris itself is mocked out (it's
a separate Java application, not something to depend on in the test suite);
`_find_audiveris`'s search logic and `transcribe`'s file handling are what's
under test here.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from debussy import omr
from debussy.score_io import load


def _fake_audiveris_mxl(tmp_path: Path, stem: str) -> None:
    """Write a real .mxl at the path Audiveris would produce, using the
    twinkle fixture as stand-in OMR output."""
    example = Path(__file__).parent.parent / "examples" / "twinkle.musicxml"
    score = load(example)
    (tmp_path / f"{stem}_omr").mkdir(exist_ok=True)
    score.write("mxl", fp=str(tmp_path / f"{stem}_omr" / f"{stem}.mxl"))


class TestFindAudiveris:
    def test_prefers_explicit_path(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("AUDIVERIS_PATH", raising=False)
        assert omr._find_audiveris("C:\\custom\\Audiveris.exe") == "C:\\custom\\Audiveris.exe"

    def test_falls_back_to_env_var(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("AUDIVERIS_PATH", "C:\\from\\env\\Audiveris.exe")
        assert omr._find_audiveris(None) == "C:\\from\\env\\Audiveris.exe"

    def test_falls_back_to_path_lookup(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("AUDIVERIS_PATH", raising=False)
        monkeypatch.setattr(omr.shutil, "which", lambda name: "/usr/bin/Audiveris" if name == "Audiveris" else None)
        assert omr._find_audiveris(None) == "/usr/bin/Audiveris"

    def test_raises_clear_error_when_not_found(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("AUDIVERIS_PATH", raising=False)
        monkeypatch.setattr(omr.shutil, "which", lambda name: None)
        monkeypatch.setattr(omr, "_WINDOWS_DEFAULT_PATH", "C:\\nonexistent\\Audiveris.exe")
        with pytest.raises(omr.OmrError, match="Audiveris not found"):
            omr._find_audiveris(None)


class TestTranscribe:
    def test_missing_input_file_raises(self) -> None:
        with pytest.raises(FileNotFoundError):
            omr.transcribe("/tmp/does-not-exist-123.pdf")

    def test_converts_audiveris_output_to_musicxml(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        src = tmp_path / "chart.pdf"
        src.write_bytes(b"%PDF-1.4 fake")

        def fake_run(cmd, capture_output, text):
            # cmd: [exe, -batch, -transcribe, -export, -output, workdir, --, src]
            work_dir = Path(cmd[cmd.index("-output") + 1])
            work_dir.mkdir(parents=True, exist_ok=True)
            example = Path(__file__).parent.parent / "examples" / "twinkle.musicxml"
            load(example).write("mxl", fp=str(work_dir / f"{src.stem}.mxl"))
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        monkeypatch.setattr(omr.subprocess, "run", fake_run)

        out = tmp_path / "chart.musicxml"
        msg = omr.transcribe(str(src), out=str(out), audiveris_path="fake-audiveris")
        assert "OMR'd" in msg
        assert out.exists()

        reloaded = load(out)
        assert len(list(reloaded.parts)) >= 1

    def test_missing_output_raises_omr_error_with_stderr(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        src = tmp_path / "chart.pdf"
        src.write_bytes(b"%PDF-1.4 fake")

        def fake_run(cmd, capture_output, text):
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="Bravura font could not be loaded.")

        monkeypatch.setattr(omr.subprocess, "run", fake_run)

        with pytest.raises(omr.OmrError, match="Bravura font"):
            omr.transcribe(str(src), audiveris_path="fake-audiveris")

    def test_cleans_up_intermediate_files_by_default(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        src = tmp_path / "chart.pdf"
        src.write_bytes(b"%PDF-1.4 fake")

        def fake_run(cmd, capture_output, text):
            work_dir = Path(cmd[cmd.index("-output") + 1])
            work_dir.mkdir(parents=True, exist_ok=True)
            example = Path(__file__).parent.parent / "examples" / "twinkle.musicxml"
            load(example).write("mxl", fp=str(work_dir / f"{src.stem}.mxl"))
            (work_dir / f"{src.stem}.omr").write_bytes(b"fake project file")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        monkeypatch.setattr(omr.subprocess, "run", fake_run)

        work_dir = tmp_path / "work"
        omr.transcribe(str(src), out=str(tmp_path / "chart.musicxml"), work_dir=str(work_dir), audiveris_path="fake-audiveris")
        assert not work_dir.exists()

    def test_keep_intermediate_preserves_work_dir(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        src = tmp_path / "chart.pdf"
        src.write_bytes(b"%PDF-1.4 fake")

        def fake_run(cmd, capture_output, text):
            work_dir = Path(cmd[cmd.index("-output") + 1])
            work_dir.mkdir(parents=True, exist_ok=True)
            example = Path(__file__).parent.parent / "examples" / "twinkle.musicxml"
            load(example).write("mxl", fp=str(work_dir / f"{src.stem}.mxl"))
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        monkeypatch.setattr(omr.subprocess, "run", fake_run)

        work_dir = tmp_path / "work"
        omr.transcribe(
            str(src), out=str(tmp_path / "chart.musicxml"), work_dir=str(work_dir),
            audiveris_path="fake-audiveris", keep_intermediate=True,
        )
        assert (work_dir / "chart.mxl").exists()
