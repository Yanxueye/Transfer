from __future__ import annotations

import argparse
import json
import shutil
import sys
import webbrowser
from dataclasses import asdict, dataclass
from pathlib import Path

from . import __version__
from .core import (
    DEFAULT_MAX_BUNDLE_SIZE,
    assemble_received,
    inspect_repository,
    prepare_bundle,
    restore_bundle,
    verify_bundle,
)
from .errors import RepoBeamError


DEFAULT_GOODPUT = 85 * 1024


def _size(value: str) -> int:
    units = {"": 1, "K": 1024, "M": 1024**2, "G": 1024**3, "T": 1024**4}
    text = value.strip().upper()
    suffix = text[-1] if text and text[-1] in units and text[-1] else ""
    number = text[:-1] if suffix else text
    try:
        result = int(float(number) * units[suffix])
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid size: {value!r}") from exc
    if result <= 0:
        raise argparse.ArgumentTypeError("size must be positive")
    return result


def _emit(value) -> None:
    print(json.dumps(asdict(value), ensure_ascii=False, indent=2))


def _sender_page() -> Path:
    page = Path(__file__).resolve().parent / "assets" / "send.standalone.html"
    if not page.is_file():
        raise RepoBeamError(f"offline optical sender asset is missing: {page}")
    return page


@dataclass(frozen=True)
class SendSummary:
    bundle: str
    size: int
    sha256: str
    offline_sender: str
    receiver: str
    preset: str
    chunk_size_mib: int
    fps: int
    redundancy: float
    estimated_minutes: float
    browser_opened: bool


@dataclass(frozen=True)
class DoctorSummary:
    git: bool
    optical_sender: bool
    python: str
    platform: str
    ready: bool


@dataclass(frozen=True)
class ReceiverSummary:
    android_receiver: str
    android_releases: str
    offline_reassembler: str
    browser_opened: bool


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="repobeam",
        description="Transfer a Git repository offline through a screen and phone camera.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)

    inspect = commands.add_parser("inspect", help="preflight a Git working tree")
    inspect.add_argument("repository", type=Path, nargs="?", default=Path.cwd())

    prepare = commands.add_parser("prepare", help="create and verify a self-contained Git bundle")
    prepare.add_argument("repository", type=Path)
    prepare.add_argument("output", type=Path)
    prepare.add_argument(
        "--snapshot",
        action="store_true",
        help="include staged, unstaged, and untracked non-ignored files in a temporary snapshot branch",
    )
    prepare.add_argument("--allow-lfs-pointers", action="store_true")
    prepare.add_argument("--allow-submodules", action="store_true")

    verify = commands.add_parser("verify", help="verify a received Git bundle")
    verify.add_argument("bundle", type=Path)
    verify.add_argument(
        "--repository",
        type=Path,
        help="repository providing prerequisites for a future incremental bundle",
    )

    send = commands.add_parser("send", help="open the bundled offline optical sender")
    send.add_argument("bundle", type=Path)
    send.add_argument(
        "--no-open",
        action="store_true",
        help="print the offline page location without opening a browser",
    )
    send.add_argument(
        "--goodput",
        type=_size,
        default=DEFAULT_GOODPUT,
        metavar="BYTES_PER_SECOND",
        help="expected camera goodput used only for the time estimate (default 85K)",
    )

    assemble = commands.add_parser(
        "assemble", help="verify and assemble files saved by the phone receiver"
    )
    assemble.add_argument("received_directory", type=Path)
    assemble.add_argument("output", type=Path)
    assemble.add_argument("--max-output-size", type=_size, default=DEFAULT_MAX_BUNDLE_SIZE)

    receiver = commands.add_parser(
        "receiver", help="show Android receiver and open the offline reassembly page"
    )
    receiver.add_argument("--no-open", action="store_true")

    restore = commands.add_parser("restore", help="verify and clone a received Git bundle")
    restore.add_argument("bundle", type=Path)
    restore.add_argument("destination", type=Path)

    commands.add_parser("doctor", help="check local sender prerequisites")
    return parser


def run(arguments: argparse.Namespace) -> int:
    if arguments.command == "inspect":
        result = inspect_repository(arguments.repository)
    elif arguments.command == "prepare":
        result = prepare_bundle(
            arguments.repository,
            arguments.output,
            snapshot=arguments.snapshot,
            allow_lfs_pointers=arguments.allow_lfs_pointers,
            allow_submodules=arguments.allow_submodules,
        )
    elif arguments.command == "verify":
        result = verify_bundle(arguments.bundle, arguments.repository)
    elif arguments.command == "send":
        verified = verify_bundle(arguments.bundle)
        page = _sender_page()
        opened = False
        if not arguments.no_open:
            opened = bool(webbrowser.open(page.as_uri()))
        result = SendSummary(
            bundle=verified.bundle,
            size=verified.size,
            sha256=verified.sha256,
            offline_sender=str(page),
            receiver="CameraFileCopy (CFC) on Android",
            preset="balanced / Mode B",
            chunk_size_mib=10,
            fps=15,
            redundancy=2.0,
            estimated_minutes=round(verified.size / arguments.goodput / 60, 1),
            browser_opened=opened,
        )
    elif arguments.command == "assemble":
        result = assemble_received(
            arguments.received_directory,
            arguments.output,
            max_output_bytes=arguments.max_output_size,
        )
    elif arguments.command == "restore":
        result = restore_bundle(arguments.bundle, arguments.destination)
    elif arguments.command == "receiver":
        page = Path(__file__).resolve().parent / "assets" / "reassemble.html"
        if not page.is_file():
            raise RepoBeamError(f"offline reassembly asset is missing: {page}")
        opened = False
        if not arguments.no_open:
            opened = bool(webbrowser.open(page.as_uri()))
        result = ReceiverSummary(
            android_receiver="CameraFileCopy (CFC)",
            android_releases="https://github.com/sz3/cfc/releases",
            offline_reassembler=str(page),
            browser_opened=opened,
        )
    elif arguments.command == "doctor":
        import platform

        result = DoctorSummary(
            git=shutil.which("git") is not None,
            optical_sender=_sender_page().is_file(),
            python=sys.version.split()[0],
            platform=platform.platform(),
            ready=shutil.which("git") is not None and _sender_page().is_file(),
        )
    else:  # pragma: no cover
        raise AssertionError(arguments.command)
    _emit(result)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    try:
        return run(parser.parse_args(argv))
    except (RepoBeamError, OSError) as exc:
        print(f"repobeam: error: {exc}", file=sys.stderr)
        return 2
