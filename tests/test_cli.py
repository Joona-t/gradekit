import os

import make_test_frame as mtf
import pytest

from gradekit import frameio
from gradekit import lut
from gradekit import cli
from gradekit.cli import main


def test_cli_analyze_image_end_to_end(tmp_path, capsys):
    frame = tmp_path / "frame.png"
    info = mtf.make(str(frame))
    out_cube = tmp_path / "out.cube"
    preview = tmp_path / "before_after.png"
    nx, ny, nw, nh = info["neutral"]

    rc = main([
        "analyze", str(frame),
        "--neutral", f"{nx},{ny},{nw},{nh}",
        "--lut", str(out_cube),
        "--preview", str(preview),
        "--size", "17",
    ])

    assert rc == 0
    assert out_cube.exists()
    ok, size_seen, rows_seen, problems = lut.validate_cube(str(out_cube))
    assert ok, problems
    assert size_seen == 17
    assert rows_seen == 17 ** 3
    assert preview.exists()

    out = capsys.readouterr().out
    assert "WHITE BALANCE" in out
    assert "EXPOSURE" in out
    assert ".cube" in out or "out.cube" in out


def test_cli_missing_file_is_friendly(capsys):
    rc = main(["analyze", "/no/such/file.mov"])
    assert rc == 2
    err = capsys.readouterr().err
    assert "gradekit:" in err


def _make_frame(tmp_path):
    frame = tmp_path / "frame.png"
    mtf.make(str(frame))
    return frame


def test_cli_refuses_lut_path_matching_input(tmp_path, capsys):
    frame = _make_frame(tmp_path)
    original = frame.read_bytes()

    rc = main(["analyze", str(frame), "--lut", str(frame), "--force"])

    assert rc == 2
    assert frame.read_bytes() == original
    assert "resolves to the input" in capsys.readouterr().err


def test_cli_refuses_preview_path_matching_input(tmp_path, capsys):
    frame = _make_frame(tmp_path)
    original = frame.read_bytes()
    out_cube = tmp_path / "look.cube"

    rc = main([
        "analyze", str(frame), "--lut", str(out_cube),
        "--preview", str(frame), "--force",
    ])

    assert rc == 2
    assert frame.read_bytes() == original
    assert not out_cube.exists()
    assert "resolves to the input" in capsys.readouterr().err


def test_cli_refuses_colliding_lut_and_preview_paths(tmp_path, capsys):
    frame = _make_frame(tmp_path)
    shared = tmp_path / "shared.output"

    rc = main([
        "analyze", str(frame), "--lut", str(shared), "--preview", str(shared),
    ])

    assert rc == 2
    assert not shared.exists()
    assert "output" in capsys.readouterr().err


def test_cli_refuses_existing_output_without_force(tmp_path, capsys):
    frame = _make_frame(tmp_path)
    out_cube = tmp_path / "look.cube"
    out_cube.write_text("previous LUT")

    rc = main(["analyze", str(frame), "--lut", str(out_cube)])

    assert rc == 2
    assert out_cube.read_text() == "previous LUT"
    assert "already exists" in capsys.readouterr().err


def test_cli_force_replaces_existing_output_atomically_and_retains_backup(tmp_path, capsys):
    frame = _make_frame(tmp_path)
    out_cube = tmp_path / "look.cube"
    out_cube.write_text("previous LUT")

    rc = main([
        "analyze", str(frame), "--lut", str(out_cube), "--size", "5", "--force",
    ])

    assert rc == 0
    ok, size_seen, rows_seen, problems = lut.validate_cube(str(out_cube))
    assert ok, problems
    assert size_seen == 5
    assert rows_seen == 5 ** 3
    backups = list(tmp_path.glob(".look.cube.gradekit-stage-*"))
    assert len(backups) == 1
    assert backups[0].read_text() == "previous LUT"
    assert "prior output retained after --force" in capsys.readouterr().err


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="symlinks unavailable")
def test_cli_refuses_symlink_output_resolving_to_input(tmp_path, capsys):
    frame = _make_frame(tmp_path)
    original = frame.read_bytes()
    output_link = tmp_path / "look.cube"
    output_link.symlink_to(frame)

    rc = main(["analyze", str(frame), "--lut", str(output_link), "--force"])

    assert rc == 2
    assert output_link.is_symlink()
    assert frame.read_bytes() == original
    assert "resolves to the input" in capsys.readouterr().err


def test_preview_staging_failure_preserves_existing_forced_lut(tmp_path, monkeypatch, capsys):
    frame = _make_frame(tmp_path)
    out_cube = tmp_path / "look.cube"
    preview = tmp_path / "preview.png"
    out_cube.write_text("previous LUT")

    def fail_preview(*_args, **_kwargs):
        raise OSError("simulated preview write failure")

    monkeypatch.setattr(frameio, "save_side_by_side_file", fail_preview)
    rc = main([
        "analyze", str(frame), "--lut", str(out_cube), "--preview", str(preview),
        "--size", "5", "--force",
    ])

    assert rc == 2
    assert out_cube.read_text() == "previous LUT"
    assert not preview.exists()
    assert "simulated preview write failure" in capsys.readouterr().err


def test_lut_validation_failure_preserves_existing_forced_output(tmp_path, monkeypatch):
    frame = _make_frame(tmp_path)
    out_cube = tmp_path / "look.cube"
    out_cube.write_text("previous LUT")
    monkeypatch.setattr(
        lut,
        "validate_cube_file",
        lambda _handle: (False, 5, 0, ["simulated invalid LUT"]),
    )

    rc = main([
        "analyze", str(frame), "--lut", str(out_cube), "--size", "5", "--force",
    ])

    assert rc == 1
    assert out_cube.read_text() == "previous LUT"


def test_report_only_writes_nothing_and_skips_decision_log(tmp_path, monkeypatch, capsys):
    frame = _make_frame(tmp_path)
    monkeypatch.chdir(tmp_path)

    def unexpected_log(*_args, **_kwargs):
        raise AssertionError("report-only must not call the decision logger")

    monkeypatch.setattr(cli, "_log_decision", unexpected_log)
    rc = main(["analyze", str(frame), "--report-only"])

    assert rc == 0
    assert not (tmp_path / "frame.cube").exists()
    assert list(tmp_path.glob("*.cube")) == []
    assert "no files written" in capsys.readouterr().out


@pytest.mark.parametrize("extra", [
    ["--lut", "look.cube"],
    ["--preview", "preview.png"],
    ["--force"],
])
def test_report_only_rejects_output_flags(tmp_path, capsys, extra):
    frame = _make_frame(tmp_path)

    rc = main(["analyze", str(frame), "--report-only", *extra])

    assert rc == 2
    assert "cannot be combined" in capsys.readouterr().err
