"""Fail-closed publication for generated GradeKit artifacts.

Every source and output directory is held by file descriptor from preflight through commit. Final
path changes use native atomic rename operations with either *no replace* or *swap* semantics. The
module never unlinks or overwrites a pathname during publication or rollback: if another process
changes an entry at the last instant, both inodes survive and GradeKit reports the recovery path.
"""
from __future__ import annotations

import ctypes
from dataclasses import dataclass, field
import errno
import os
import secrets
import stat
import sys
import unicodedata


@dataclass(frozen=True)
class OutputSpec:
    """One requested user-visible destination."""

    label: str
    path: str


@dataclass(frozen=True)
class EntryState:
    """Identity and change-detection fields for one directory entry."""

    device: int
    inode: int
    mode: int
    size: int
    modified_ns: int


@dataclass
class OutputTarget:
    """A destination anchored to an already-open parent directory."""

    label: str
    path: str
    parent_path: str
    resolved_parent_path: str
    name: str
    parent_fd: int
    parent_identity: tuple[int, int]
    initial_state: EntryState | None
    initial_mode: int | None


@dataclass
class StagedArtifact:
    """A generated artifact and the state of its atomic publication."""

    target: OutputTarget
    name: str
    fd: int
    identity: tuple[int, int]
    moved: bool = False
    swapped: bool = False
    published: bool = False
    closed: bool = False
    retained_names: list[str] = field(default_factory=list)


_RENAME_NOREPLACE = 0x00000001  # Linux renameat2
_RENAME_EXCHANGE = 0x00000002   # Linux renameat2 and macOS renameatx_np RENAME_SWAP
_RENAME_EXCL = 0x00000004       # macOS renameatx_np
_LIBC = ctypes.CDLL(None, use_errno=True)


def _native_rename(
    src_dir_fd: int,
    src_name: str,
    dst_dir_fd: int,
    dst_name: str,
    *,
    exchange: bool,
) -> None:
    """Call the platform's atomic no-replace/swap rename primitive."""
    src = os.fsencode(src_name)
    dst = os.fsencode(dst_name)
    if sys.platform == "darwin":
        function = getattr(_LIBC, "renameatx_np", None)
        flag = _RENAME_EXCHANGE if exchange else _RENAME_EXCL
    elif sys.platform.startswith("linux"):
        function = getattr(_LIBC, "renameat2", None)
        flag = _RENAME_EXCHANGE if exchange else _RENAME_NOREPLACE
    else:
        function = None
        flag = 0
    if function is None:
        raise OSError(
            errno.ENOTSUP,
            "safe atomic output publication is unavailable on this platform",
            dst_name,
        )

    function.argtypes = [
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_uint,
    ]
    function.restype = ctypes.c_int
    ctypes.set_errno(0)
    result = function(src_dir_fd, src, dst_dir_fd, dst, flag)
    if result != 0:
        error_number = ctypes.get_errno() or errno.EIO
        raise OSError(error_number, os.strerror(error_number), dst_name)


def _rename_noreplace(src_fd: int, src: str, dst_fd: int, dst: str) -> None:
    _native_rename(src_fd, src, dst_fd, dst, exchange=False)


def _rename_exchange(first_fd: int, first: str, second_fd: int, second: str) -> None:
    _native_rename(first_fd, first, second_fd, second, exchange=True)


def absolute_path(path: str) -> str:
    """Expand `~` and return an absolute lexical path."""
    return os.path.abspath(os.path.expanduser(path))


def _identity(st_result) -> tuple[int, int]:
    return (int(st_result.st_dev), int(st_result.st_ino))


def _state(st_result) -> EntryState:
    return EntryState(
        device=int(st_result.st_dev),
        inode=int(st_result.st_ino),
        mode=int(st_result.st_mode),
        size=int(st_result.st_size),
        modified_ns=int(st_result.st_mtime_ns),
    )


def _entry_state_at(parent_fd: int, name: str) -> EntryState | None:
    try:
        return _state(os.stat(name, dir_fd=parent_fd, follow_symlinks=False))
    except FileNotFoundError:
        return None


def _followed_stat(target: OutputTarget):
    try:
        return os.stat(target.name, dir_fd=target.parent_fd, follow_symlinks=True)
    except FileNotFoundError:
        return None


def _normalized_name(name: str) -> str:
    """Conservatively fold case and Unicode aliases on every filesystem."""
    return unicodedata.normalize(
        "NFC", unicodedata.normalize("NFC", name).casefold()
    )


def _random_name(target: OutputTarget, purpose: str) -> str:
    suffix = os.path.splitext(target.name)[1]
    return f".{target.name}.gradekit-{purpose}-{secrets.token_hex(12)}{suffix}"


def _open_target(spec: OutputSpec) -> OutputTarget:
    path = absolute_path(spec.path)
    parent_path = os.path.dirname(path)
    resolved_parent_path = os.path.realpath(parent_path)
    name = os.path.basename(path)
    if not name:
        raise ValueError(f"{spec.label} output has no filename: {path}")

    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        parent_fd = os.open(parent_path, flags)
    except OSError as error:
        raise OSError(f"cannot open {spec.label} output directory {parent_path}: {error}") from error

    parent_identity = _identity(os.fstat(parent_fd))
    try:
        if _identity(os.stat(parent_path, follow_symlinks=True)) != parent_identity:
            raise RuntimeError(f"{spec.label} output directory changed during preflight: {parent_path}")
        if _identity(os.stat(resolved_parent_path, follow_symlinks=True)) != parent_identity:
            raise RuntimeError(f"{spec.label} output directory changed during preflight: {parent_path}")
    except BaseException:
        os.close(parent_fd)
        raise

    initial = _entry_state_at(parent_fd, name)
    initial_mode = None
    if initial is not None and stat.S_ISREG(initial.mode):
        initial_mode = stat.S_IMODE(initial.mode)
    return OutputTarget(
        label=spec.label,
        path=path,
        parent_path=parent_path,
        resolved_parent_path=resolved_parent_path,
        name=name,
        parent_fd=parent_fd,
        parent_identity=parent_identity,
        initial_state=initial,
        initial_mode=initial_mode,
    )


def _validate_entry_type(target: OutputTarget, current: EntryState | None) -> None:
    if current is None:
        return
    if stat.S_ISDIR(current.mode):
        raise IsADirectoryError(f"{target.label} output is a directory: {target.path}")
    if not (stat.S_ISREG(current.mode) or stat.S_ISLNK(current.mode)):
        raise OSError(f"{target.label} output is not a regular file or symlink: {target.path}")


class OutputTransaction:
    """Hold stable source/output identities from preflight through commit."""

    def __init__(self, input_path: str, outputs: list[OutputSpec], force: bool):
        if not outputs:
            raise ValueError("at least one output is required")
        self.input_path = absolute_path(input_path)
        self.source_path = os.path.realpath(self.input_path)
        self.force = bool(force)
        self.targets: list[OutputTarget] = []
        self.staged: list[StagedArtifact] = []
        self._closed = False
        self._committed = False
        self._source_fd: int | None = None
        self._source_identity: tuple[int, int] | None = None
        self._source_name_keys: set[tuple[int, int, str]] = set()
        self._retained_messages: list[str] = []
        try:
            source_flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)
            self._source_fd = os.open(self.source_path, source_flags)
            source_stat = os.fstat(self._source_fd)
            if not stat.S_ISREG(source_stat.st_mode):
                raise ValueError(f"input is not a regular file: {self.input_path}")
            self._source_identity = _identity(source_stat)
            self._record_source_name(self.input_path)
            self._record_source_name(self.source_path)
            self.targets = [_open_target(spec) for spec in outputs]
            self._preflight()
        except BaseException:
            self.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, _exc_type, _exc, _traceback):
        self.close()
        return False

    def _record_source_name(self, path: str) -> None:
        parent = os.path.dirname(path)
        try:
            parent_identity = _identity(os.stat(parent, follow_symlinks=True))
        except OSError:
            return
        self._source_name_keys.add(
            (parent_identity[0], parent_identity[1], _normalized_name(os.path.basename(path)))
        )

    def _source_identities(self) -> set[tuple[int, int]]:
        identities: set[tuple[int, int]] = set()
        if self._source_identity is not None:
            identities.add(self._source_identity)
        if self._source_fd is not None:
            try:
                identities.add(_identity(os.fstat(self._source_fd)))
            except OSError:
                pass
        for path in (self.input_path, self.source_path):
            try:
                identities.add(_identity(os.stat(path, follow_symlinks=True)))
            except FileNotFoundError:
                pass
        return identities

    def assert_source_unchanged(self) -> None:
        """Fail if the resolved input pathname no longer names the file opened at preflight."""
        try:
            current = _identity(os.stat(self.source_path, follow_symlinks=True))
        except FileNotFoundError as error:
            raise RuntimeError(f"input changed or moved during analysis: {self.input_path}") from error
        if current != self._source_identity:
            raise RuntimeError(f"input changed or moved during analysis: {self.input_path}")

    def _validate_source_collisions(self) -> None:
        source_ids = self._source_identities()
        for target in self.targets:
            followed = _followed_stat(target)
            if followed is not None and _identity(followed) in source_ids:
                raise ValueError(f"{target.label} output resolves to the input file: {target.path}")
            name_key = (
                target.parent_identity[0],
                target.parent_identity[1],
                _normalized_name(target.name),
            )
            if name_key in self._source_name_keys:
                raise ValueError(f"{target.label} output aliases the input filename: {target.path}")

    def _validate_output_aliases(self) -> None:
        seen_names: set[tuple[int, int, str]] = set()
        seen_entries: set[tuple[int, int]] = set()
        for target in self.targets:
            key = (
                target.parent_identity[0],
                target.parent_identity[1],
                _normalized_name(target.name),
            )
            if key in seen_names:
                raise ValueError(
                    "output names may alias on a case-insensitive filesystem: "
                    f"{target.path}"
                )
            seen_names.add(key)
            followed = _followed_stat(target)
            if followed is not None:
                identity = _identity(followed)
                if identity in seen_entries:
                    raise ValueError(f"multiple outputs resolve to the same file: {target.path}")
                seen_entries.add(identity)

    def _preflight(self) -> None:
        self.assert_source_unchanged()
        self._validate_source_collisions()
        self._validate_output_aliases()
        for target in self.targets:
            current = _entry_state_at(target.parent_fd, target.name)
            _validate_entry_type(target, current)
            if current is not None and not self.force:
                raise FileExistsError(
                    f"{target.label} output already exists: {target.path} "
                    "(pass --force to replace it)"
                )

    def _revalidate_parent(self, target: OutputTarget) -> None:
        try:
            current_parent = _identity(os.stat(target.parent_path, follow_symlinks=True))
        except OSError as error:
            raise RuntimeError(
                f"{target.label} output directory changed during analysis: {target.parent_path}"
            ) from error
        if current_parent != target.parent_identity:
            raise RuntimeError(
                f"{target.label} output directory changed during analysis: {target.parent_path}"
            )

    def _revalidate_for_commit(self) -> None:
        self.assert_source_unchanged()
        for target in self.targets:
            self._revalidate_parent(target)
            current = _entry_state_at(target.parent_fd, target.name)
            _validate_entry_type(target, current)
            if current != target.initial_state:
                raise RuntimeError(
                    f"{target.label} output changed during analysis; refusing to replace it: "
                    f"{target.path}"
                )
            if current is not None and not self.force:
                raise FileExistsError(
                    f"{target.label} output appeared during analysis: {target.path}"
                )
        self._validate_source_collisions()
        self._validate_output_aliases()

    def stage(self, target: OutputTarget) -> StagedArtifact:
        """Create a uniquely named sibling file through the anchored directory descriptor."""
        if target not in self.targets:
            raise ValueError("output target does not belong to this transaction")
        if any(item.target is target for item in self.staged):
            raise ValueError(f"{target.label} output has already been staged")
        mode = target.initial_mode if target.initial_mode is not None else 0o666
        flags = os.O_CREAT | os.O_EXCL | os.O_RDWR | getattr(os, "O_CLOEXEC", 0)
        for _attempt in range(32):
            name = _random_name(target, "stage")
            try:
                fd = os.open(name, flags, mode, dir_fd=target.parent_fd)
                artifact = StagedArtifact(
                    target=target,
                    name=name,
                    fd=fd,
                    identity=_identity(os.fstat(fd)),
                )
                # Register ownership before further setup so close() can release the descriptor and
                # report the retained path even if an exact-mode adjustment fails.
                self.staged.append(artifact)
                if target.initial_mode is not None:
                    os.fchmod(fd, target.initial_mode)
                return artifact
            except FileExistsError:
                continue
        raise RuntimeError(f"could not reserve a temporary output beside {target.path}")

    @staticmethod
    def open_staged(artifact: StagedArtifact, mode: str):
        """Open a duplicate staged-file descriptor without resolving any pathname."""
        if artifact.closed:
            raise ValueError("staged artifact is closed")
        if "w" in mode:
            os.ftruncate(artifact.fd, 0)
        os.lseek(artifact.fd, 0, os.SEEK_SET)
        return os.fdopen(os.dup(artifact.fd), mode)

    def _assert_stage_owned(self, artifact: StagedArtifact) -> EntryState:
        if artifact.closed:
            raise RuntimeError(f"staged output was closed before publication: {artifact.target.path}")
        fd_state = _state(os.fstat(artifact.fd))
        path_state = _entry_state_at(artifact.target.parent_fd, artifact.name)
        if (
            (fd_state.device, fd_state.inode) != artifact.identity
            or path_state is None
            or (path_state.device, path_state.inode) != artifact.identity
            or path_state != fd_state
        ):
            raise RuntimeError(
                f"private staged output changed before publication: {artifact.target.path}"
            )
        return fd_state

    def _artifacts_by_target(self) -> dict[int, StagedArtifact]:
        artifacts = {id(item.target): item for item in self.staged}
        if len(artifacts) != len(self.targets) or any(id(t) not in artifacts for t in self.targets):
            raise RuntimeError("every requested output must be staged exactly once before publication")
        return artifacts

    @staticmethod
    def _has_identity(state: EntryState | None, identity: tuple[int, int]) -> bool:
        return state is not None and (state.device, state.inode) == identity

    def _display_private(self, artifact: StagedArtifact, name: str) -> str:
        path = os.path.join(artifact.target.resolved_parent_path, name)
        dev, ino = artifact.target.parent_identity
        return f"{path} (directory dev={dev}, inode={ino})"

    def _remember_retained(self, artifact: StagedArtifact, name: str, reason: str) -> None:
        if name not in artifact.retained_names:
            artifact.retained_names.append(name)
        message = f"{reason}: {self._display_private(artifact, name)}"
        if message not in self._retained_messages:
            self._retained_messages.append(message)

    def _discover_publication(self, artifact: StagedArtifact) -> None:
        target = artifact.target
        stage_state = _entry_state_at(target.parent_fd, artifact.name)
        target_state = _entry_state_at(target.parent_fd, target.name)
        if self.force and target.initial_state is not None:
            if stage_state == target.initial_state:
                artifact.swapped = True
            if self._has_identity(target_state, artifact.identity):
                artifact.published = True
        else:
            if stage_state is None and target_state is not None:
                artifact.moved = True
            if self._has_identity(target_state, artifact.identity):
                artifact.published = True

    def _publish_one(self, artifact: StagedArtifact) -> None:
        target = artifact.target
        self.assert_source_unchanged()
        self._revalidate_parent(target)
        self._assert_stage_owned(artifact)
        current = _entry_state_at(target.parent_fd, target.name)
        if current != target.initial_state:
            raise RuntimeError(f"{target.label} output changed before publication: {target.path}")

        try:
            if self.force and target.initial_state is not None:
                _rename_exchange(target.parent_fd, artifact.name, target.parent_fd, target.name)
            else:
                _rename_noreplace(target.parent_fd, artifact.name, target.parent_fd, target.name)
        except BaseException:
            self._discover_publication(artifact)
            raise
        self._discover_publication(artifact)

        stage_state = _entry_state_at(target.parent_fd, artifact.name)
        target_state = _entry_state_at(target.parent_fd, target.name)
        if self.force and target.initial_state is not None:
            if not artifact.swapped or not artifact.published or stage_state != target.initial_state:
                raise RuntimeError(f"could not verify atomic replacement of {target.path}")
        elif not artifact.moved or not artifact.published or stage_state is not None:
            raise RuntimeError(f"could not verify atomic publication of {target.path}")

    def _rollback_swapped(self, artifact: StagedArtifact, recovery: list[str]) -> None:
        target = artifact.target
        try:
            _rename_exchange(target.parent_fd, artifact.name, target.parent_fd, target.name)
        except BaseException:
            target_state = _entry_state_at(target.parent_fd, target.name)
            stage_state = _entry_state_at(target.parent_fd, artifact.name)
            if target_state != target.initial_state:
                recovery.append(target.path)
                if stage_state is not None:
                    recovery.append(self._display_private(artifact, artifact.name))
                return

        target_state = _entry_state_at(target.parent_fd, target.name)
        stage_state = _entry_state_at(target.parent_fd, artifact.name)
        if target_state != target.initial_state:
            recovery.append(target.path)
        if stage_state is not None:
            if self._has_identity(stage_state, artifact.identity):
                self._remember_retained(
                    artifact, artifact.name, "rolled-back generated artifact retained"
                )
            else:
                recovery.append(self._display_private(artifact, artifact.name))
        artifact.swapped = False
        artifact.published = False

    def _move_failed_publication_to_recovery(
        self, artifact: StagedArtifact, recovery: list[str]
    ) -> None:
        target = artifact.target
        moved_name = None
        for _attempt in range(32):
            candidate = _random_name(target, "rollback")
            try:
                _rename_noreplace(target.parent_fd, target.name, target.parent_fd, candidate)
            except FileExistsError:
                continue
            except FileNotFoundError:
                artifact.moved = False
                artifact.published = False
                return
            except BaseException:
                candidate_state = _entry_state_at(target.parent_fd, candidate)
                if candidate_state is None:
                    recovery.append(target.path)
                    return
            moved_name = candidate
            break
        if moved_name is None:
            recovery.append(target.path)
            return

        moved_state = _entry_state_at(target.parent_fd, moved_name)
        if self._has_identity(moved_state, artifact.identity):
            self._remember_retained(
                artifact, moved_name, "rolled-back generated artifact retained"
            )
        else:
            recovery.append(self._display_private(artifact, moved_name))
        artifact.moved = False
        artifact.published = False

    def _rollback(self, artifacts: dict[int, StagedArtifact]) -> list[str]:
        """Rollback with swap/no-replace only; never unlink or overwrite a pathname."""
        recovery: list[str] = []
        for target in reversed(self.targets):
            artifact = artifacts[id(target)]
            self._discover_publication(artifact)
            try:
                if artifact.swapped:
                    self._rollback_swapped(artifact, recovery)
                elif artifact.moved or artifact.published:
                    self._move_failed_publication_to_recovery(artifact, recovery)
            except BaseException:
                recovery.append(target.path)
                stage_state = _entry_state_at(target.parent_fd, artifact.name)
                if stage_state is not None:
                    recovery.append(self._display_private(artifact, artifact.name))
        return list(dict.fromkeys(recovery))

    def publish(self) -> list[str]:
        """Commit every staged artifact and return non-fatal retention/durability warnings."""
        if self._committed:
            raise RuntimeError("output transaction has already committed")
        artifacts = self._artifacts_by_target()
        self._revalidate_for_commit()
        for artifact in artifacts.values():
            self._assert_stage_owned(artifact)
            os.fsync(artifact.fd)

        try:
            for target in self.targets:
                self._publish_one(artifacts[id(target)])
            self._committed = True
        except BaseException as error:
            recovery = self._rollback(artifacts)
            if recovery:
                raise RuntimeError(
                    "output publication failed; all entries were preserved but manual recovery "
                    "is required at: " + ", ".join(recovery)
                ) from error
            raise

        warnings: list[str] = []
        for artifact in artifacts.values():
            if artifact.swapped:
                self._remember_retained(
                    artifact, artifact.name, "prior output retained after --force"
                )
        warnings.extend(self._retained_messages)
        try:
            for target in self.targets:
                os.fsync(target.parent_fd)
        except BaseException as error:
            warnings.append(f"post-commit directory sync was incomplete: {error}")
        return list(dict.fromkeys(warnings))

    def close(self) -> list[str]:
        """Close descriptors without deleting any possibly raced pathname."""
        if self._closed:
            return []
        # Successful publication already returned its retention warnings from publish().
        warnings = [] if self._committed else list(self._retained_messages)
        for artifact in self.staged:
            if not artifact.closed:
                try:
                    os.close(artifact.fd)
                except BaseException as error:
                    warnings.append(f"could not close staged output for {artifact.target.path}: {error}")
                artifact.closed = True
            stage_state = _entry_state_at(artifact.target.parent_fd, artifact.name)
            if stage_state is not None and not (self._committed and artifact.swapped):
                self._remember_retained(
                    artifact, artifact.name, "unpublished private artifact retained"
                )
        if not self._committed:
            warnings.extend(self._retained_messages)
        for target in self.targets:
            try:
                os.close(target.parent_fd)
            except BaseException:
                pass
        if self._source_fd is not None:
            try:
                os.close(self._source_fd)
            except BaseException:
                pass
            self._source_fd = None
        self._closed = True
        return list(dict.fromkeys(warnings))
