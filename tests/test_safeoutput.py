import errno
import os
import stat
import unicodedata

import pytest

from gradekit import safeoutput


def _source(tmp_path, content="SOURCE"):
    path = tmp_path / "source.mov"
    path.write_text(content)
    return path


def _transaction(source, outputs, *, force=False):
    specs = [safeoutput.OutputSpec(label, str(path)) for label, path in outputs]
    return safeoutput.OutputTransaction(str(source), specs, force=force)


def _stage_text(transaction, target, content):
    artifact = transaction.stage(target)
    with transaction.open_staged(artifact, "w") as handle:
        handle.write(content)
    return artifact


def _private_files(tmp_path):
    return list(tmp_path.glob(".*.gradekit-*-*"))


def _texts(paths):
    return {path.read_text() for path in paths if path.is_file()}


def test_no_clobber_rolls_back_first_output_if_second_publish_fails(tmp_path, monkeypatch):
    source = _source(tmp_path)
    first = tmp_path / "first.cube"
    second = tmp_path / "second.png"
    real_noreplace = safeoutput._rename_noreplace

    with _transaction(source, [("LUT", first), ("preview", second)]) as transaction:
        _stage_text(transaction, transaction.targets[0], "new first")
        _stage_text(transaction, transaction.targets[1], "new second")

        def fail_second(src_fd, src, dst_fd, dst):
            if dst == second.name and "gradekit-stage" in src:
                raise OSError("simulated second publish failure")
            return real_noreplace(src_fd, src, dst_fd, dst)

        monkeypatch.setattr(safeoutput, "_rename_noreplace", fail_second)
        with pytest.raises(OSError, match="simulated second publish failure"):
            transaction.publish()

    assert not first.exists()
    assert not second.exists()
    assert source.read_text() == "SOURCE"
    assert "new first" in _texts(_private_files(tmp_path))


def test_publish_success_then_keyboard_interrupt_is_discovered_and_rolled_back(
    tmp_path, monkeypatch
):
    source = _source(tmp_path)
    destination = tmp_path / "look.cube"
    real_noreplace = safeoutput._rename_noreplace

    with _transaction(source, [("LUT", destination)]) as transaction:
        _stage_text(transaction, transaction.targets[0], "generated")

        def rename_then_interrupt(*args):
            real_noreplace(*args)
            raise KeyboardInterrupt()

        monkeypatch.setattr(safeoutput, "_rename_noreplace", rename_then_interrupt)
        with pytest.raises(KeyboardInterrupt):
            transaction.publish()

    assert not destination.exists()
    assert source.read_text() == "SOURCE"
    assert "generated" in _texts(_private_files(tmp_path))


def test_forced_failure_restores_exact_previous_entries(tmp_path, monkeypatch):
    source = _source(tmp_path)
    first = tmp_path / "first.cube"
    second = tmp_path / "second.png"
    first.write_text("old first")
    second.write_text("old second")
    first.chmod(0o640)
    before = {
        first: (first.stat().st_ino, stat.S_IMODE(first.stat().st_mode)),
        second: (second.stat().st_ino, stat.S_IMODE(second.stat().st_mode)),
    }
    real_exchange = safeoutput._rename_exchange

    with _transaction(source, [("LUT", first), ("preview", second)], force=True) as transaction:
        _stage_text(transaction, transaction.targets[0], "new first")
        _stage_text(transaction, transaction.targets[1], "new second")

        def fail_second(src_fd, src, dst_fd, dst):
            if dst == second.name and "gradekit-stage" in src:
                raise OSError("simulated second publish failure")
            return real_exchange(src_fd, src, dst_fd, dst)

        monkeypatch.setattr(safeoutput, "_rename_exchange", fail_second)
        with pytest.raises(OSError, match="simulated second publish failure"):
            transaction.publish()

    assert first.read_text() == "old first"
    assert second.read_text() == "old second"
    assert (first.stat().st_ino, stat.S_IMODE(first.stat().st_mode)) == before[first]
    assert (second.stat().st_ino, stat.S_IMODE(second.stat().st_mode)) == before[second]


def test_concurrent_destination_is_preserved_during_forced_rollback(tmp_path, monkeypatch):
    source = _source(tmp_path)
    first = tmp_path / "first.cube"
    second = tmp_path / "second.png"
    first.write_text("old first")
    second.write_text("old second")
    intruder = tmp_path / "intruder.tmp"
    intruder.write_text("THIRD PARTY")
    real_exchange = safeoutput._rename_exchange

    with _transaction(source, [("LUT", first), ("preview", second)], force=True) as transaction:
        _stage_text(transaction, transaction.targets[0], "new first")
        _stage_text(transaction, transaction.targets[1], "new second")

        def replace_first_then_fail_second(src_fd, src, dst_fd, dst):
            if dst == second.name and "gradekit-stage" in src:
                os.replace(intruder, first)
                raise OSError("simulated second publish failure")
            return real_exchange(src_fd, src, dst_fd, dst)

        monkeypatch.setattr(safeoutput, "_rename_exchange", replace_first_then_fail_second)
        with pytest.raises(RuntimeError, match="manual recovery"):
            transaction.publish()

    assert first.read_text() == "old first"
    assert second.read_text() == "old second"
    assert "THIRD PARTY" in _texts(_private_files(tmp_path))
    assert source.read_text() == "SOURCE"


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="symlinks unavailable")
def test_retargeted_output_parent_never_redirects_stage_or_publication(tmp_path):
    source_dir = tmp_path / "source-dir"
    output_dir = tmp_path / "output-dir"
    source_dir.mkdir()
    output_dir.mkdir()
    source = source_dir / "source.mov"
    source.write_text("ORIGINAL")
    parent_link = tmp_path / "output-parent"
    parent_link.symlink_to(output_dir, target_is_directory=True)
    requested = parent_link / "source.mov"

    with _transaction(source, [("LUT", requested)], force=True) as transaction:
        _stage_text(transaction, transaction.targets[0], "REPLACEMENT")
        parent_link.unlink()
        parent_link.symlink_to(source_dir, target_is_directory=True)
        with pytest.raises(RuntimeError, match="output directory changed"):
            transaction.publish()

    assert source.read_text() == "ORIGINAL"
    assert not (output_dir / "source.mov").exists()


def test_case_only_nonexistent_outputs_are_rejected_conservatively(tmp_path):
    source = _source(tmp_path)
    with pytest.raises(ValueError, match="case-insensitive"):
        _transaction(
            source,
            [("LUT", tmp_path / "artifact.png"), ("preview", tmp_path / "ARTIFACT.PNG")],
            force=True,
        )


def test_unicode_equivalent_nonexistent_outputs_are_rejected(tmp_path):
    source = _source(tmp_path)
    composed = "caf\N{LATIN SMALL LETTER E WITH ACUTE}.cube"
    decomposed = unicodedata.normalize("NFD", composed)
    with pytest.raises(ValueError, match="case-insensitive"):
        _transaction(
            source,
            [("LUT", tmp_path / composed), ("preview", tmp_path / decomposed)],
            force=True,
        )


def test_substituted_private_stage_is_never_published_or_deleted(tmp_path):
    source = _source(tmp_path)
    destination = tmp_path / "look.cube"

    with _transaction(source, [("LUT", destination)]) as transaction:
        artifact = _stage_text(transaction, transaction.targets[0], "GENERATED")
        stolen = tmp_path / "stolen-stage"
        os.rename(
            artifact.name,
            stolen.name,
            src_dir_fd=artifact.target.parent_fd,
            dst_dir_fd=artifact.target.parent_fd,
        )
        substituted = tmp_path / artifact.name
        substituted.write_text("SUBSTITUTED")

        with pytest.raises(RuntimeError, match="private staged output changed"):
            transaction.publish()

    assert not destination.exists()
    assert substituted.read_text() == "SUBSTITUTED"
    assert stolen.read_text() == "GENERATED"


def test_stage_substitution_inside_forced_swap_preserves_every_inode(tmp_path, monkeypatch):
    source = _source(tmp_path)
    destination = tmp_path / "look.cube"
    destination.write_text("OLD")
    real_exchange = safeoutput._rename_exchange

    with _transaction(source, [("LUT", destination)], force=True) as transaction:
        artifact = _stage_text(transaction, transaction.targets[0], "GENERATED")
        stolen = tmp_path / "stolen-generated"
        substituted = False

        def substitute_then_swap(src_fd, src, dst_fd, dst):
            nonlocal substituted
            if not substituted and dst == destination.name and "gradekit-stage" in src:
                substituted = True
                os.rename(src, stolen.name, src_dir_fd=src_fd, dst_dir_fd=src_fd)
                (tmp_path / src).write_text("THIRD PARTY")
            return real_exchange(src_fd, src, dst_fd, dst)

        monkeypatch.setattr(safeoutput, "_rename_exchange", substitute_then_swap)
        with pytest.raises(RuntimeError, match="manual recovery"):
            transaction.publish()

    assert destination.read_text() == "OLD"
    assert stolen.read_text() == "GENERATED"
    assert "THIRD PARTY" in _texts(_private_files(tmp_path))


def test_postcommit_sync_failure_is_only_a_warning(tmp_path, monkeypatch):
    source = _source(tmp_path)
    destination = tmp_path / "look.cube"
    real_fsync = os.fsync

    with _transaction(source, [("LUT", destination)]) as transaction:
        _stage_text(transaction, transaction.targets[0], "GENERATED")
        parent_fd = transaction.targets[0].parent_fd

        def deny_directory_sync(fd):
            if fd == parent_fd:
                raise PermissionError("simulated directory sync denial")
            return real_fsync(fd)

        monkeypatch.setattr(safeoutput.os, "fsync", deny_directory_sync)
        warnings = transaction.publish()

    assert destination.read_text() == "GENERATED"
    assert any("directory sync was incomplete" in warning for warning in warnings)


def test_unsupported_atomic_rename_fails_safely_with_clear_error(tmp_path, monkeypatch):
    source = _source(tmp_path)
    destination = tmp_path / "look.cube"

    with _transaction(source, [("LUT", destination)]) as transaction:
        _stage_text(transaction, transaction.targets[0], "GENERATED")

        def unsupported(*_args):
            raise OSError(errno.ENOTSUP, "atomic rename unsupported")

        monkeypatch.setattr(safeoutput, "_rename_noreplace", unsupported)
        with pytest.raises(OSError, match="atomic rename unsupported"):
            transaction.publish()

    assert not destination.exists()
    assert source.read_text() == "SOURCE"


def test_force_preserves_exact_existing_mode_despite_umask(tmp_path):
    source = _source(tmp_path)
    destination = tmp_path / "look.cube"
    destination.write_text("OLD")
    destination.chmod(0o640)
    previous_umask = os.umask(0o077)
    try:
        with _transaction(source, [("LUT", destination)], force=True) as transaction:
            _stage_text(transaction, transaction.targets[0], "NEW")
            warnings = transaction.publish()
    finally:
        os.umask(previous_umask)

    assert destination.read_text() == "NEW"
    assert stat.S_IMODE(destination.stat().st_mode) == 0o640
    assert any("prior output retained" in warning for warning in warnings)
    assert "OLD" in _texts(_private_files(tmp_path))


def test_source_moved_into_empty_destination_during_publish_is_never_replaced(
    tmp_path, monkeypatch
):
    source = _source(tmp_path, "ORIGINAL")
    destination = tmp_path / "look.cube"
    real_noreplace = safeoutput._rename_noreplace

    with _transaction(source, [("LUT", destination)], force=True) as transaction:
        _stage_text(transaction, transaction.targets[0], "GENERATED")

        def move_source_then_publish(*args):
            os.rename(source, destination)
            return real_noreplace(*args)

        monkeypatch.setattr(safeoutput, "_rename_noreplace", move_source_then_publish)
        with pytest.raises(FileExistsError):
            transaction.publish()

    assert not source.exists()
    assert destination.read_text() == "ORIGINAL"


def test_source_moved_into_destination_during_forced_rollback_is_preserved(
    tmp_path, monkeypatch
):
    source = _source(tmp_path, "SOURCE_BYTES")
    first = tmp_path / "first.cube"
    second = tmp_path / "second.png"
    first.write_text("OLD1")
    second.write_text("OLD2")
    real_exchange = safeoutput._rename_exchange
    first_calls = 0

    with _transaction(source, [("LUT", first), ("preview", second)], force=True) as transaction:
        _stage_text(transaction, transaction.targets[0], "NEW1")
        _stage_text(transaction, transaction.targets[1], "NEW2")

        def attack_rollback(src_fd, src, dst_fd, dst):
            nonlocal first_calls
            if dst == first.name:
                first_calls += 1
                if first_calls == 2:
                    os.replace(source, first)
            if dst == second.name and "gradekit-stage" in src:
                raise OSError("trigger rollback")
            return real_exchange(src_fd, src, dst_fd, dst)

        monkeypatch.setattr(safeoutput, "_rename_exchange", attack_rollback)
        with pytest.raises(RuntimeError, match="manual recovery"):
            transaction.publish()

    assert not source.exists()
    assert first.read_text() == "OLD1"
    assert second.read_text() == "OLD2"
    assert "SOURCE_BYTES" in _texts(_private_files(tmp_path))


def test_source_moved_into_destination_during_noforce_rollback_is_preserved(
    tmp_path, monkeypatch
):
    source = _source(tmp_path, "SOURCE_BYTES")
    first = tmp_path / "first.cube"
    second = tmp_path / "second.png"
    real_noreplace = safeoutput._rename_noreplace

    with _transaction(source, [("LUT", first), ("preview", second)]) as transaction:
        _stage_text(transaction, transaction.targets[0], "NEW1")
        _stage_text(transaction, transaction.targets[1], "NEW2")

        def attack_rollback(src_fd, src, dst_fd, dst):
            if dst == second.name and "gradekit-stage" in src:
                raise OSError("trigger rollback")
            if src == first.name and "gradekit-rollback" in dst:
                os.replace(source, first)
            return real_noreplace(src_fd, src, dst_fd, dst)

        monkeypatch.setattr(safeoutput, "_rename_noreplace", attack_rollback)
        with pytest.raises(RuntimeError, match="manual recovery"):
            transaction.publish()

    assert not source.exists()
    assert not first.exists()
    assert not second.exists()
    assert "SOURCE_BYTES" in _texts(_private_files(tmp_path))


def test_one_rollback_error_does_not_prevent_other_output_restore(tmp_path, monkeypatch):
    source = _source(tmp_path)
    first = tmp_path / "first.cube"
    second = tmp_path / "second.png"
    third = tmp_path / "third.txt"
    for path, value in ((first, "old first"), (second, "old second"), (third, "old third")):
        path.write_text(value)
    real_exchange = safeoutput._rename_exchange
    pair_calls = {first.name: 0, second.name: 0, third.name: 0}

    with _transaction(
        source,
        [("LUT", first), ("preview", second), ("extra", third)],
        force=True,
    ) as transaction:
        for index, target in enumerate(transaction.targets, start=1):
            _stage_text(transaction, target, f"new {index}")

        def inject_failures(src_fd, src, dst_fd, dst):
            pair_calls[dst] += 1
            if dst == third.name and pair_calls[dst] == 1:
                raise OSError("publication failure")
            if dst == second.name and pair_calls[dst] == 2:
                raise OSError("rollback failure")
            return real_exchange(src_fd, src, dst_fd, dst)

        monkeypatch.setattr(safeoutput, "_rename_exchange", inject_failures)
        with pytest.raises(RuntimeError, match="manual recovery"):
            transaction.publish()

    assert first.read_text() == "old first"
    assert second.read_text() == "new 2"
    assert third.read_text() == "old third"
    assert "old second" in _texts(_private_files(tmp_path))
