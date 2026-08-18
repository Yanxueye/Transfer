from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from .errors import GitError, RepoBeamError, SessionError


BUFFER_SIZE = 4 * 1024 * 1024
DEFAULT_MAX_BUNDLE_SIZE = 16 * 1024**3
MAX_MANIFEST_SIZE = 2 * 1024 * 1024
MAX_CHUNKS = 512
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
SNAPSHOT_PREFIX = "repobeam-snapshot-"


@dataclass(frozen=True)
class RepositoryInfo:
    repository: str
    branch: str
    head: str
    staged_changes: int
    unstaged_changes: int
    untracked_files: int
    dirty: bool
    submodules: tuple[str, ...]
    lfs_configured: bool


@dataclass(frozen=True)
class PrepareSummary:
    repository: str
    output: str
    size: int
    sha256: str
    snapshot: bool
    snapshot_branch: str | None
    source_head: str
    dirty_entries: int
    submodules: tuple[str, ...]
    lfs_configured: bool
    verified: bool


@dataclass(frozen=True)
class VerifySummary:
    bundle: str
    size: int
    sha256: str
    heads: tuple[str, ...]
    prerequisites_satisfied: bool


@dataclass(frozen=True)
class RestoreSummary:
    bundle: str
    destination: str
    branch: str
    head: str
    fsck: bool


@dataclass(frozen=True)
class AssembleSummary:
    received_directory: str
    output: str
    filename: str
    chunks: int
    total_size: int
    sha256: str


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while data := stream.read(BUFFER_SIZE):
            digest.update(data)
    return digest.hexdigest()


def _git(
    repository: Path,
    *arguments: str,
    env: dict[str, str] | None = None,
    text: bool = True,
) -> subprocess.CompletedProcess:
    command = ["git", "-C", str(repository), *arguments]
    try:
        return subprocess.run(
            command,
            check=True,
            capture_output=True,
            text=text,
            encoding="utf-8" if text else None,
            errors="replace" if text else None,
            env=env,
        )
    except FileNotFoundError as exc:
        raise GitError("Git is not installed or is not available on PATH") from exc
    except subprocess.CalledProcessError as exc:
        stderr = exc.stderr.strip() if isinstance(exc.stderr, str) else ""
        stdout = exc.stdout.strip() if isinstance(exc.stdout, str) else ""
        detail = stderr or stdout or f"exit code {exc.returncode}"
        raise GitError(f"git {' '.join(arguments)} failed: {detail}") from exc


def repository_root(path: Path) -> Path:
    candidate = path.resolve()
    if candidate.is_file():
        candidate = candidate.parent
    try:
        result = _git(candidate, "rev-parse", "--show-toplevel")
    except GitError as exc:
        raise GitError(f"not a Git working tree: {candidate}") from exc
    return Path(result.stdout.strip()).resolve()


def _status_counts(repository: Path) -> tuple[int, int, int]:
    result = _git(repository, "status", "--porcelain=v1", "--untracked-files=all")
    staged = unstaged = untracked = 0
    for line in result.stdout.splitlines():
        if len(line) < 2:
            continue
        index, worktree = line[0], line[1]
        if index == "?" and worktree == "?":
            untracked += 1
            continue
        if index not in (" ", "?"):
            staged += 1
        if worktree not in (" ", "?"):
            unstaged += 1
    return staged, unstaged, untracked


def _submodule_paths(repository: Path) -> tuple[str, ...]:
    file = repository / ".gitmodules"
    if not file.is_file():
        return ()
    try:
        result = _git(
            repository,
            "config",
            "--file",
            str(file),
            "--get-regexp",
            r"^submodule\..*\.path$",
        )
    except GitError:
        return ()
    paths = []
    for line in result.stdout.splitlines():
        _key, separator, value = line.partition(" ")
        if separator and value:
            paths.append(value.strip())
    return tuple(sorted(paths))


def _lfs_configured(repository: Path) -> bool:
    try:
        listed = _git(
            repository,
            "ls-files",
            ".gitattributes",
            ":(glob)**/.gitattributes",
        ).stdout.splitlines()
    except GitError:
        listed = []
    untracked_root = repository / ".gitattributes"
    paths = {repository / item for item in listed}
    if untracked_root.is_file():
        paths.add(untracked_root)
    for attributes in paths:
        try:
            if "filter=lfs" in attributes.read_text(encoding="utf-8", errors="replace"):
                return True
        except OSError:
            continue
    return False


def _run_git_command(command: list[str], *, cwd: Path | None = None) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            command,
            cwd=cwd,
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except FileNotFoundError as exc:
        raise GitError("Git is not installed or is not available on PATH") from exc
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or exc.stdout or f"exit code {exc.returncode}").strip()
        raise GitError(f"{' '.join(command)} failed: {detail}") from exc


def inspect_repository(path: Path) -> RepositoryInfo:
    repository = repository_root(path)
    try:
        branch = _git(repository, "symbolic-ref", "--quiet", "--short", "HEAD").stdout.strip()
    except GitError:
        branch = "(detached)"
    try:
        head = _git(repository, "rev-parse", "HEAD").stdout.strip()
    except GitError as exc:
        raise GitError("repository has no commits; create an initial commit first") from exc
    staged, unstaged, untracked = _status_counts(repository)
    return RepositoryInfo(
        repository=str(repository),
        branch=branch,
        head=head,
        staged_changes=staged,
        unstaged_changes=unstaged,
        untracked_files=untracked,
        dirty=bool(staged or unstaged or untracked),
        submodules=_submodule_paths(repository),
        lfs_configured=_lfs_configured(repository),
    )


def _identity_env(repository: Path, extra: dict[str, str]) -> dict[str, str]:
    env = os.environ.copy()
    env.update(extra)
    try:
        name = _git(repository, "config", "user.name").stdout.strip()
    except GitError:
        name = "RepoBeam Snapshot"
    try:
        email = _git(repository, "config", "user.email").stdout.strip()
    except GitError:
        email = "snapshot@repobeam.invalid"
    env.setdefault("GIT_AUTHOR_NAME", name)
    env.setdefault("GIT_AUTHOR_EMAIL", email)
    env.setdefault("GIT_COMMITTER_NAME", name)
    env.setdefault("GIT_COMMITTER_EMAIL", email)
    return env


def _create_snapshot_ref(repository: Path, index_file: Path) -> tuple[str, str]:
    env = _identity_env(repository, {"GIT_INDEX_FILE": str(index_file)})
    _git(repository, "read-tree", "HEAD", env=env)
    _git(repository, "add", "-A", "--", ".", env=env)
    tree = _git(repository, "write-tree", env=env).stdout.strip()
    parent = _git(repository, "rev-parse", "HEAD").stdout.strip()
    commit = _git(
        repository,
        "commit-tree",
        tree,
        "-p",
        parent,
        "-m",
        "RepoBeam working-tree snapshot",
        env=env,
    ).stdout.strip()
    branch = (
        f"{SNAPSHOT_PREFIX}{time.strftime('%Y%m%d-%H%M%S')}-"
        f"{os.getpid()}-{commit[:8]}"
    )
    ref = f"refs/heads/{branch}"
    _git(repository, "update-ref", ref, commit)
    return ref, branch


def bundle_heads(bundle: Path) -> tuple[str, ...]:
    bundle = bundle.resolve()
    try:
        process = _run_git_command(["git", "bundle", "list-heads", str(bundle)])
    except GitError:
        raise
    return tuple(
        line.split(maxsplit=1)[1]
        for line in process.stdout.splitlines()
        if len(line.split(maxsplit=1)) == 2
    )


def verify_bundle(bundle: Path, repository: Path | None = None) -> VerifySummary:
    bundle = bundle.resolve()
    if not bundle.is_file():
        raise GitError(f"bundle is not a file: {bundle}")
    if repository is not None:
        cwd = repository_root(repository)
        _git(cwd, "bundle", "verify", str(bundle))
    else:
        with tempfile.TemporaryDirectory(prefix="repobeam-verify-") as temporary:
            bare = Path(temporary) / "verify.git"
            _run_git_command(
                ["git", "init", "--bare", "--quiet", str(bare)],
            )
            _git(bare, "bundle", "verify", str(bundle))
    return VerifySummary(
        bundle=str(bundle),
        size=bundle.stat().st_size,
        sha256=sha256_file(bundle),
        heads=bundle_heads(bundle),
        prerequisites_satisfied=True,
    )


def prepare_bundle(
    repository_path: Path,
    output: Path,
    *,
    snapshot: bool = False,
    allow_lfs_pointers: bool = False,
    allow_submodules: bool = False,
) -> PrepareSummary:
    info = inspect_repository(repository_path)
    repository = Path(info.repository)
    output = output.resolve()
    if output.exists():
        raise RepoBeamError(f"output already exists: {output}")
    if output == repository or repository in output.parents:
        raise RepoBeamError("bundle output must be outside the source repository")
    if info.dirty and not snapshot:
        raise GitError(
            "working tree has staged, unstaged, or untracked changes; commit them or use --snapshot"
        )
    if info.lfs_configured and not allow_lfs_pointers:
        raise GitError(
            "Git LFS is configured; a Git bundle contains pointer files, not LFS objects. "
            "materialize/remove LFS content or pass --allow-lfs-pointers knowingly"
        )
    if info.submodules and not allow_submodules:
        raise GitError(
            "repository contains submodules that are not embedded in a Git bundle: "
            + ", ".join(info.submodules)
        )
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary_output = output.with_name(f".{output.name}.repobeam-tmp")
    if temporary_output.exists():
        raise RepoBeamError(f"temporary output already exists: {temporary_output}")
    snapshot_ref = snapshot_branch = None
    try:
        with tempfile.TemporaryDirectory(prefix="repobeam-index-") as temporary:
            if snapshot:
                snapshot_ref, snapshot_branch = _create_snapshot_ref(
                    repository, Path(temporary) / "index"
                )
            _git(repository, "bundle", "create", str(temporary_output), "--all")
        _git(repository, "bundle", "verify", str(temporary_output))
        os.replace(temporary_output, output)
    except Exception:
        temporary_output.unlink(missing_ok=True)
        raise
    finally:
        if snapshot_ref is not None:
            _git(repository, "update-ref", "-d", snapshot_ref)
    return PrepareSummary(
        repository=str(repository),
        output=str(output),
        size=output.stat().st_size,
        sha256=sha256_file(output),
        snapshot=snapshot,
        snapshot_branch=snapshot_branch,
        source_head=info.head,
        dirty_entries=info.staged_changes + info.unstaged_changes + info.untracked_files,
        submodules=info.submodules,
        lfs_configured=info.lfs_configured,
        verified=True,
    )


def restore_bundle(bundle: Path, destination: Path) -> RestoreSummary:
    bundle = bundle.resolve()
    destination = destination.resolve()
    if destination.exists():
        raise GitError(f"destination already exists: {destination}")
    verify_bundle(bundle)
    heads = bundle_heads(bundle)
    snapshot_branches = sorted(
        head.removeprefix("refs/heads/")
        for head in heads
        if head.startswith(f"refs/heads/{SNAPSHOT_PREFIX}")
    )
    command = ["git", "clone", "--no-local"]
    branch = "default"
    if snapshot_branches:
        branch = snapshot_branches[-1]
        command.extend(["--branch", branch])
    command.extend([str(bundle), str(destination)])
    try:
        _run_git_command(command)
        _git(destination, "fsck", "--full")
        head = _git(destination, "rev-parse", "HEAD").stdout.strip()
    except Exception:
        if destination.exists():
            shutil.rmtree(destination)
        raise
    return RestoreSummary(
        bundle=str(bundle),
        destination=str(destination),
        branch=branch,
        head=head,
        fsck=True,
    )


def _load_manifest(directory: Path) -> tuple[Path, dict]:
    candidates = []
    for path in directory.rglob("*"):
        if not path.is_file() or path.stat().st_size > MAX_MANIFEST_SIZE:
            continue
        if path.name.lower().endswith(".json") or "manifest" in path.name.lower():
            candidates.append(path)
    valid: list[tuple[Path, dict]] = []
    for path in candidates:
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            continue
        if isinstance(value, dict) and value.get("tool") == "cimbar-bigfile":
            valid.append((path, value))
    if not valid:
        raise SessionError("no cimbar-bigfile manifest was found")
    if len(valid) > 1:
        raise SessionError("multiple transfer manifests were found; use a directory for one session")
    return valid[0]


def _validated_manifest(value: dict, max_output_bytes: int) -> tuple[str, int, str, list[dict]]:
    try:
        if value["version"] != 1:
            raise ValueError("unsupported manifest version")
        filename = str(value["filename"])
        total_size = int(value["total_size"])
        file_hash = str(value["sha256"])
        chunk_count = int(value["chunk_count"])
        chunks = value["chunks"]
    except (KeyError, TypeError, ValueError) as exc:
        raise SessionError("manifest is malformed") from exc
    if Path(filename).name != filename or filename in ("", ".", ".."):
        raise SessionError("manifest filename is unsafe")
    if not (0 < total_size <= max_output_bytes):
        raise SessionError("manifest output size exceeds the configured limit")
    if not SHA256_RE.fullmatch(file_hash):
        raise SessionError("manifest file SHA-256 is invalid")
    if not (1 <= chunk_count <= MAX_CHUNKS) or not isinstance(chunks, list):
        raise SessionError("manifest chunk count is invalid")
    if len(chunks) != chunk_count:
        raise SessionError("manifest chunk list length does not match chunk_count")
    normalized = []
    expected_total = 0
    for expected_index, chunk in enumerate(chunks):
        try:
            index = int(chunk["index"])
            size = int(chunk["size"])
            digest = str(chunk["sha256"])
        except (KeyError, TypeError, ValueError) as exc:
            raise SessionError(f"manifest chunk {expected_index} is malformed") from exc
        if index != expected_index or size <= 0 or not SHA256_RE.fullmatch(digest):
            raise SessionError(f"manifest chunk {expected_index} has invalid metadata")
        normalized.append({"index": index, "size": size, "sha256": digest})
        expected_total += size
    if expected_total != total_size:
        raise SessionError("manifest chunk sizes do not add up to total_size")
    return filename, total_size, file_hash, normalized


def assemble_received(
    received_directory: Path,
    output: Path,
    *,
    max_output_bytes: int = DEFAULT_MAX_BUNDLE_SIZE,
) -> AssembleSummary:
    directory = received_directory.resolve()
    output = output.resolve()
    if not directory.is_dir():
        raise SessionError(f"received path is not a directory: {directory}")
    if output.exists():
        raise SessionError(f"output already exists: {output}")
    manifest_path, manifest = _load_manifest(directory)
    filename, total_size, file_hash, chunks = _validated_manifest(
        manifest, max_output_bytes
    )
    expected = {(chunk["size"], chunk["sha256"]) for chunk in chunks}
    matches: dict[tuple[int, str], Path] = {}
    for path in directory.rglob("*"):
        if not path.is_file() or path == manifest_path or path.resolve() == output:
            continue
        size = path.stat().st_size
        possible = [item for item in expected if item[0] == size and item not in matches]
        if not possible:
            continue
        digest = sha256_file(path)
        key = (size, digest)
        if key in expected:
            matches[key] = path
    missing = [
        chunk["index"]
        for chunk in chunks
        if (chunk["size"], chunk["sha256"]) not in matches
    ]
    if missing:
        raise SessionError("missing or corrupt chunks: " + ", ".join(map(str, missing)))
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_name(f".{output.name}.repobeam-part")
    if temporary.exists():
        raise SessionError(f"partial assembly file already exists: {temporary}")
    digest = hashlib.sha256()
    written = 0
    try:
        with temporary.open("xb") as target:
            for chunk in chunks:
                source = matches[(chunk["size"], chunk["sha256"])]
                with source.open("rb") as stream:
                    while data := stream.read(BUFFER_SIZE):
                        target.write(data)
                        digest.update(data)
                        written += len(data)
            target.flush()
            os.fsync(target.fileno())
        if written != total_size or digest.hexdigest() != file_hash:
            raise SessionError("assembled file failed its final size or SHA-256 check")
        os.replace(temporary, output)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise
    return AssembleSummary(
        received_directory=str(directory),
        output=str(output),
        filename=filename,
        chunks=len(chunks),
        total_size=total_size,
        sha256=file_hash,
    )
