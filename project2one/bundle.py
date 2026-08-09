from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import shutil
import stat
import tempfile
import unicodedata
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Iterable

from .errors import BundleError


BUNDLE_FORMAT = "project2one-bundle"
BUNDLE_VERSION = 1
MANIFEST_NAME = "manifest.json"
OBJECT_PREFIX = "objects/sha256/"
DEFAULT_CHUNK_SIZE = 1024 * 1024
DEFAULT_MAX_RESTORE_BYTES = 16 * 1024**3
MAX_MANIFEST_BYTES = 64 * 1024 * 1024
MAX_ENTRIES = 1_000_000

SOURCE_EXCLUDED_DIRS = {
    ".git",
    ".hg",
    ".svn",
    ".venv",
    "venv",
    "node_modules",
    "target",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
}

WINDOWS_RESERVED = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


def _is_sha256(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(character in "0123456789abcdef" for character in value)
    )


@dataclass(frozen=True)
class BundleSummary:
    snapshot_id: str
    root_name: str
    entries: int
    files: int
    directories: int
    symlinks: int
    logical_bytes: int
    unique_objects: int
    stored_bytes: int


def _canonical_json(value: Any) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def _zip_info(name: str, *, mode: int = 0o644) -> zipfile.ZipInfo:
    info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
    info.create_system = 3
    info.external_attr = (stat.S_IFREG | mode) << 16
    return info


def _object_name(digest: str) -> str:
    return f"{OBJECT_PREFIX}{digest[:2]}/{digest[2:]}"


def _is_excluded(relative: str, profile: str, patterns: Iterable[str]) -> bool:
    parts = PurePosixPath(relative).parts
    if profile == "source" and any(part in SOURCE_EXCLUDED_DIRS for part in parts):
        return True
    return any(
        fnmatch.fnmatchcase(relative, pattern)
        or PurePosixPath(relative).match(pattern)
        for pattern in patterns
    )


def _entry_metadata(path: Path) -> tuple[int, int]:
    value = path.lstat()
    return stat.S_IMODE(value.st_mode), value.st_mtime_ns


def _validate_relative_path(value: str) -> PurePosixPath:
    if not isinstance(value, str) or not value or "\x00" in value:
        raise BundleError("manifest contains an empty or invalid path")
    if "\\" in value:
        raise BundleError(f"manifest path must use '/': {value!r}")
    path = PurePosixPath(value)
    if path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
        raise BundleError(f"unsafe relative path: {value!r}")
    for part in path.parts:
        stem = part.split(".", 1)[0].upper()
        if stem in WINDOWS_RESERVED or part.endswith((" ", ".")) or ":" in part:
            raise BundleError(f"path is not portable to Windows: {value!r}")
    return path


def _validate_entries(entries: list[dict[str, Any]]) -> None:
    if len(entries) > MAX_ENTRIES:
        raise BundleError(f"manifest has too many entries ({len(entries)})")
    exact: set[str] = set()
    portable: dict[str, str] = {}
    kinds: dict[str, str] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            raise BundleError("manifest entry is not an object")
        value = entry.get("path")
        path = _validate_relative_path(value)
        normalized = "/".join(unicodedata.normalize("NFC", p).casefold() for p in path.parts)
        if value in exact:
            raise BundleError(f"duplicate manifest path: {value!r}")
        if normalized in portable:
            raise BundleError(
                f"case/Unicode path collision: {portable[normalized]!r} and {value!r}"
            )
        exact.add(value)
        portable[normalized] = value
        kind = entry.get("type")
        if kind not in {"file", "directory", "symlink"}:
            raise BundleError(f"unsupported entry type for {value!r}: {kind!r}")
        kinds[value] = kind

    for value in exact:
        parent = PurePosixPath(value).parent
        while str(parent) != ".":
            parent_value = parent.as_posix()
            if parent_value in kinds and kinds[parent_value] != "directory":
                raise BundleError(f"path is nested below a non-directory: {value!r}")
            parent = parent.parent


def _safe_symlink_target(entry_path: str, target: str) -> None:
    if not isinstance(target, str) or not target or "\x00" in target:
        raise BundleError(f"invalid symlink target for {entry_path!r}")
    target_path = PurePosixPath(target.replace("\\", "/"))
    if target_path.is_absolute() or (len(target) >= 2 and target[1] == ":"):
        raise BundleError(f"absolute symlink target is not allowed: {entry_path!r}")
    depth = len(PurePosixPath(entry_path).parent.parts)
    for part in target_path.parts:
        if part in {"", "."}:
            continue
        if part == "..":
            depth -= 1
            if depth < 0:
                raise BundleError(f"symlink escapes the restored root: {entry_path!r}")
        else:
            depth += 1


def pack_project(
    source: Path,
    output: Path,
    *,
    profile: str = "source",
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    excludes: Iterable[str] = (),
    force: bool = False,
) -> BundleSummary:
    source = source.resolve()
    output = output.resolve()
    if not source.is_dir():
        raise BundleError(f"source is not a directory: {source}")
    if output.is_relative_to(source):
        raise BundleError("bundle output must be outside the source directory")
    if profile not in {"source", "exact"}:
        raise BundleError("profile must be 'source' or 'exact'")
    if chunk_size < 64 * 1024 or chunk_size > 64 * 1024 * 1024:
        raise BundleError("chunk size must be between 64 KiB and 64 MiB")
    if output.exists() and not force:
        raise BundleError(f"output already exists: {output}")
    output.parent.mkdir(parents=True, exist_ok=True)

    temp_handle = tempfile.NamedTemporaryFile(
        prefix=f".{output.name}.", suffix=".tmp", dir=output.parent, delete=False
    )
    temp_path = Path(temp_handle.name)
    temp_handle.close()
    skip_paths = {output, temp_path.resolve()}
    entries: list[dict[str, Any]] = []
    object_hashes: set[str] = set()
    logical_bytes = 0

    def scan(current: Path) -> Iterable[tuple[Path, str]]:
        with os.scandir(current) as iterator:
            children = sorted(iterator, key=lambda item: item.name)
        for child in children:
            child_path = Path(child.path)
            try:
                if child_path.resolve() in skip_paths:
                    continue
            except OSError:
                pass
            relative = child_path.relative_to(source).as_posix()
            if _is_excluded(relative, profile, excludes):
                continue
            yield child_path, relative
            if child.is_dir(follow_symlinks=False):
                yield from scan(child_path)

    try:
        with zipfile.ZipFile(temp_path, "w", allowZip64=True) as archive:
            for path, relative in scan(source):
                mode, mtime_ns = _entry_metadata(path)
                if path.is_symlink():
                    target = os.readlink(path)
                    _safe_symlink_target(relative, target)
                    entries.append(
                        {
                            "path": relative,
                            "type": "symlink",
                            "target": target,
                            "mode": mode,
                            "mtime_ns": mtime_ns,
                        }
                    )
                    continue
                if path.is_dir():
                    entries.append(
                        {
                            "path": relative,
                            "type": "directory",
                            "mode": mode,
                            "mtime_ns": mtime_ns,
                        }
                    )
                    continue
                if not path.is_file():
                    raise BundleError(f"unsupported filesystem node: {path}")

                before = path.stat()
                file_hash = hashlib.sha256()
                chunks: list[dict[str, Any]] = []
                size = 0
                with path.open("rb") as stream:
                    while True:
                        data = stream.read(chunk_size)
                        if not data:
                            break
                        size += len(data)
                        file_hash.update(data)
                        digest = hashlib.sha256(data).hexdigest()
                        chunks.append({"sha256": digest, "size": len(data)})
                        if digest not in object_hashes:
                            archive.writestr(
                                _zip_info(_object_name(digest)),
                                data,
                                compress_type=zipfile.ZIP_DEFLATED,
                                compresslevel=9,
                            )
                            object_hashes.add(digest)
                after = path.stat()
                if before.st_size != after.st_size or before.st_mtime_ns != after.st_mtime_ns:
                    raise BundleError(f"file changed while being packed: {path}")
                logical_bytes += size
                entries.append(
                    {
                        "path": relative,
                        "type": "file",
                        "size": size,
                        "sha256": file_hash.hexdigest(),
                        "chunks": chunks,
                        "mode": mode,
                        "mtime_ns": mtime_ns,
                    }
                )

            entries.sort(key=lambda entry: entry["path"])
            _validate_entries(entries)
            core = {
                "format": BUNDLE_FORMAT,
                "version": BUNDLE_VERSION,
                "root_name": source.name,
                "profile": profile,
                "chunk_size": chunk_size,
                "entries": entries,
            }
            snapshot_id = hashlib.sha256(_canonical_json(core)).hexdigest()
            manifest = {**core, "snapshot_id": snapshot_id}
            archive.writestr(
                _zip_info(MANIFEST_NAME),
                _canonical_json(manifest),
                compress_type=zipfile.ZIP_STORED,
            )
            archive.comment = f"P2O:{snapshot_id}".encode("ascii")
        os.replace(temp_path, output)
    except Exception:
        temp_path.unlink(missing_ok=True)
        raise
    return inspect_bundle(output)


def _load_manifest(archive: zipfile.ZipFile) -> dict[str, Any]:
    try:
        info = archive.getinfo(MANIFEST_NAME)
    except KeyError as exc:
        raise BundleError("bundle has no manifest.json") from exc
    if info.file_size > MAX_MANIFEST_BYTES:
        raise BundleError("manifest is unreasonably large")
    try:
        manifest = json.loads(archive.read(info).decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BundleError("manifest is not valid UTF-8 JSON") from exc
    if not isinstance(manifest, dict):
        raise BundleError("manifest root is not an object")
    if manifest.get("format") != BUNDLE_FORMAT or manifest.get("version") != BUNDLE_VERSION:
        raise BundleError("unsupported bundle format or version")
    if not isinstance(manifest.get("root_name"), str) or not manifest["root_name"]:
        raise BundleError("manifest root_name is invalid")
    entries = manifest.get("entries")
    if not isinstance(entries, list):
        raise BundleError("manifest entries must be an array")
    _validate_entries(entries)
    supplied_id = manifest.get("snapshot_id")
    core = dict(manifest)
    core.pop("snapshot_id", None)
    expected_id = hashlib.sha256(_canonical_json(core)).hexdigest()
    if not _is_sha256(supplied_id) or supplied_id != expected_id:
        raise BundleError("manifest snapshot_id does not match its content")
    return manifest


def inspect_bundle(path: Path) -> BundleSummary:
    path = path.resolve()
    try:
        with zipfile.ZipFile(path, "r") as archive:
            manifest = _load_manifest(archive)
            entries = manifest["entries"]
            files = sum(entry["type"] == "file" for entry in entries)
            directories = sum(entry["type"] == "directory" for entry in entries)
            symlinks = sum(entry["type"] == "symlink" for entry in entries)
            logical_bytes = 0
            objects: set[str] = set()
            for entry in entries:
                if entry["type"] != "file":
                    continue
                size = entry.get("size")
                chunks = entry.get("chunks")
                if not isinstance(size, int) or size < 0 or not isinstance(chunks, list):
                    raise BundleError(f"invalid file metadata: {entry['path']!r}")
                logical_bytes += size
                for chunk in chunks:
                    if not isinstance(chunk, dict) or not _is_sha256(chunk.get("sha256")):
                        raise BundleError(f"invalid chunk metadata: {entry['path']!r}")
                    objects.add(chunk["sha256"])
            return BundleSummary(
                snapshot_id=manifest["snapshot_id"],
                root_name=manifest["root_name"],
                entries=len(entries),
                files=files,
                directories=directories,
                symlinks=symlinks,
                logical_bytes=logical_bytes,
                unique_objects=len(objects),
                stored_bytes=path.stat().st_size,
            )
    except (OSError, zipfile.BadZipFile) as exc:
        raise BundleError(f"cannot read bundle {path}: {exc}") from exc


def verify_bundle(path: Path) -> BundleSummary:
    path = path.resolve()
    try:
        with zipfile.ZipFile(path, "r") as archive:
            names = archive.namelist()
            if len(names) != len(set(names)):
                raise BundleError("bundle contains duplicate ZIP member names")
            manifest = _load_manifest(archive)
            chunk_size = manifest.get("chunk_size")
            if not isinstance(chunk_size, int) or not (64 * 1024 <= chunk_size <= 64 * 1024 * 1024):
                raise BundleError("invalid chunk_size in manifest")
            expected_objects: dict[str, int] = {}
            for entry in manifest["entries"]:
                if entry["type"] == "symlink":
                    _safe_symlink_target(entry["path"], entry.get("target"))
                    continue
                if entry["type"] != "file":
                    continue
                chunks = entry.get("chunks")
                if not isinstance(chunks, list):
                    raise BundleError(f"file has no chunk list: {entry['path']!r}")
                file_digest = entry.get("sha256")
                if not _is_sha256(file_digest):
                    raise BundleError(f"file has an invalid digest: {entry['path']!r}")
                declared_size = entry.get("size")
                if not isinstance(declared_size, int) or declared_size < 0:
                    raise BundleError(f"invalid file size: {entry['path']!r}")
                chunk_total = 0
                for chunk in chunks:
                    if not isinstance(chunk, dict):
                        raise BundleError(f"invalid chunk record in {entry['path']!r}")
                    digest = chunk.get("sha256")
                    size = chunk.get("size")
                    if not _is_sha256(digest):
                        raise BundleError(f"invalid object digest in {entry['path']!r}")
                    if not isinstance(size, int) or size < 0 or size > chunk_size:
                        raise BundleError(f"invalid object size in {entry['path']!r}")
                    chunk_total += size
                if chunk_total != declared_size:
                    raise BundleError(f"chunk sizes do not match file size: {entry['path']!r}")
                file_hash = hashlib.sha256()
                observed_size = 0
                for chunk in chunks:
                    digest = chunk.get("sha256")
                    size = chunk.get("size")
                    previous = expected_objects.setdefault(digest, size)
                    if previous != size:
                        raise BundleError(f"object {digest} has conflicting sizes")
                    try:
                        info = archive.getinfo(_object_name(digest))
                    except KeyError as exc:
                        raise BundleError(f"missing object: {digest}") from exc
                    if info.file_size != size or info.file_size > chunk_size:
                        raise BundleError(f"stored object size mismatch: {digest}")
                    data = archive.read(info)
                    if hashlib.sha256(data).hexdigest() != digest:
                        raise BundleError(f"stored object hash mismatch: {digest}")
                    file_hash.update(data)
                    observed_size += len(data)
                if observed_size != declared_size or file_hash.hexdigest() != entry.get("sha256"):
                    raise BundleError(f"file hash mismatch: {entry['path']!r}")

            allowed = {MANIFEST_NAME, *(_object_name(digest) for digest in expected_objects)}
            unexpected = set(names) - allowed
            if unexpected:
                raise BundleError(f"bundle contains unexpected members: {sorted(unexpected)[:3]}")
    except (OSError, zipfile.BadZipFile) as exc:
        raise BundleError(f"cannot verify bundle {path}: {exc}") from exc
    return inspect_bundle(path)


def restore_bundle(
    bundle: Path,
    destination: Path,
    *,
    max_output_bytes: int = DEFAULT_MAX_RESTORE_BYTES,
) -> BundleSummary:
    bundle = bundle.resolve()
    destination = destination.resolve()
    if destination.exists():
        raise BundleError(f"destination already exists: {destination}")
    summary = verify_bundle(bundle)
    if max_output_bytes <= 0:
        raise BundleError("max_output_bytes must be positive")
    if summary.logical_bytes > max_output_bytes:
        raise BundleError(
            f"restored data would use {summary.logical_bytes} bytes, above the "
            f"configured limit of {max_output_bytes}"
        )
    destination.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(
        tempfile.mkdtemp(prefix=f".{destination.name}.p2o-", dir=destination.parent)
    )
    try:
        with zipfile.ZipFile(bundle, "r") as archive:
            manifest = _load_manifest(archive)
            entries = manifest["entries"]
            directories = sorted(
                (entry for entry in entries if entry["type"] == "directory"),
                key=lambda entry: (len(PurePosixPath(entry["path"]).parts), entry["path"]),
            )
            for entry in directories:
                target = staging.joinpath(*PurePosixPath(entry["path"]).parts)
                target.mkdir(parents=True, exist_ok=False)

            for entry in entries:
                if entry["type"] != "file":
                    continue
                target = staging.joinpath(*PurePosixPath(entry["path"]).parts)
                target.parent.mkdir(parents=True, exist_ok=True)
                digest = hashlib.sha256()
                with target.open("xb") as output:
                    for chunk in entry["chunks"]:
                        data = archive.read(_object_name(chunk["sha256"]))
                        output.write(data)
                        digest.update(data)
                if digest.hexdigest() != entry["sha256"]:
                    raise BundleError(f"restored file hash mismatch: {entry['path']!r}")
                os.chmod(target, entry.get("mode", 0o644))
                timestamp = entry.get("mtime_ns")
                if isinstance(timestamp, int):
                    try:
                        os.utime(target, ns=(timestamp, timestamp), follow_symlinks=False)
                    except NotImplementedError:
                        os.utime(target, ns=(timestamp, timestamp))

            for entry in entries:
                if entry["type"] != "symlink":
                    continue
                _safe_symlink_target(entry["path"], entry["target"])
                target = staging.joinpath(*PurePosixPath(entry["path"]).parts)
                target.parent.mkdir(parents=True, exist_ok=True)
                os.symlink(entry["target"], target)

            for entry in reversed(directories):
                target = staging.joinpath(*PurePosixPath(entry["path"]).parts)
                os.chmod(target, entry.get("mode", 0o755))
                timestamp = entry.get("mtime_ns")
                if isinstance(timestamp, int):
                    try:
                        os.utime(target, ns=(timestamp, timestamp), follow_symlinks=False)
                    except NotImplementedError:
                        os.utime(target, ns=(timestamp, timestamp))
        os.replace(staging, destination)
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return summary
