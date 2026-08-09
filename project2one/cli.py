from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from pathlib import Path

from . import __version__
from .bundle import (
    DEFAULT_MAX_RESTORE_BYTES,
    inspect_bundle,
    pack_project,
    restore_bundle,
    verify_bundle,
)
from .fec import DEFAULT_MAX_TRANSFER_BYTES
from .errors import Project2OneError
from .video import decode_video, encode_video


def _size(value: str) -> int:
    units = {"": 1, "K": 1024, "M": 1024**2, "G": 1024**3}
    text = value.strip().upper()
    suffix = text[-1] if text and text[-1] in units and text[-1] else ""
    number = text[:-1] if suffix else text
    try:
        return int(float(number) * units[suffix])
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid size: {value!r}") from exc


def _grid(value: str) -> tuple[int, int]:
    try:
        columns, rows = (int(item) for item in value.lower().split("x", 1))
    except (ValueError, TypeError) as exc:
        raise argparse.ArgumentTypeError("grid must look like 2x1") from exc
    if not (1 <= columns <= 4 and 1 <= rows <= 4):
        raise argparse.ArgumentTypeError("grid dimensions must be in the range 1..4")
    return columns, rows


def _dimensions(value: str) -> tuple[int, int]:
    try:
        width, height = (int(item) for item in value.lower().split("x", 1))
    except (ValueError, TypeError) as exc:
        raise argparse.ArgumentTypeError("size must look like 1280x720") from exc
    return width, height


def _emit(value) -> None:
    print(json.dumps(asdict(value), ensure_ascii=False, indent=2))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="p2o",
        description="Verifiable project bundles transported through QR-code video.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)

    pack = commands.add_parser("pack", help="pack a directory into a .p2o bundle")
    pack.add_argument("source", type=Path)
    pack.add_argument("output", type=Path)
    pack.add_argument("--profile", choices=("source", "exact"), default="source")
    pack.add_argument("--chunk-size", type=_size, default=1024 * 1024)
    pack.add_argument("--exclude", action="append", default=[])
    pack.add_argument("--force", action="store_true")

    inspect = commands.add_parser("inspect", help="show bundle metadata without reading all objects")
    inspect.add_argument("bundle", type=Path)

    verify = commands.add_parser("verify", help="cryptographically verify every bundle object")
    verify.add_argument("bundle", type=Path)

    restore = commands.add_parser("restore", help="verify and atomically restore a bundle")
    restore.add_argument("bundle", type=Path)
    restore.add_argument("destination", type=Path)
    restore.add_argument("--max-output-size", type=_size, default=DEFAULT_MAX_RESTORE_BYTES)

    encode = commands.add_parser("encode", help="encode a file as a QR-code video")
    encode.add_argument("input", type=Path)
    encode.add_argument("output", type=Path)
    encode.add_argument("--symbol-size", type=int, default=192)
    encode.add_argument("--block-symbols", type=int, default=32)
    encode.add_argument("--redundancy", type=float, default=1.5)
    encode.add_argument("--fps", type=float, default=8.0)
    encode.add_argument("--size", type=_dimensions, default=(1280, 720), metavar="WIDTHxHEIGHT")
    encode.add_argument("--grid", type=_grid, default=(1, 1), metavar="COLSxROWS")
    encode.add_argument("--hold", type=int, default=1)
    encode.add_argument("--qr-version", type=int, default=15)
    encode.add_argument("--correction", choices=("L", "M", "Q", "H"), default="Q")
    encode.add_argument("--codec", default="auto")

    decode = commands.add_parser("decode", help="recover a file from a QR-code video")
    decode.add_argument("video", type=Path)
    decode.add_argument("output", type=Path)
    decode.add_argument("--scan-every", type=int, default=1)
    decode.add_argument("--max-output-size", type=_size, default=DEFAULT_MAX_TRANSFER_BYTES)
    return parser


def run(arguments: argparse.Namespace) -> int:
    if arguments.command == "pack":
        result = pack_project(
            arguments.source,
            arguments.output,
            profile=arguments.profile,
            chunk_size=arguments.chunk_size,
            excludes=arguments.exclude,
            force=arguments.force,
        )
    elif arguments.command == "inspect":
        result = inspect_bundle(arguments.bundle)
    elif arguments.command == "verify":
        result = verify_bundle(arguments.bundle)
    elif arguments.command == "restore":
        result = restore_bundle(
            arguments.bundle,
            arguments.destination,
            max_output_bytes=arguments.max_output_size,
        )
    elif arguments.command == "encode":
        width, height = arguments.size
        columns, rows = arguments.grid
        result = encode_video(
            arguments.input,
            arguments.output,
            symbol_size=arguments.symbol_size,
            block_capacity=arguments.block_symbols,
            redundancy=arguments.redundancy,
            fps=arguments.fps,
            width=width,
            height=height,
            rows=rows,
            columns=columns,
            hold=arguments.hold,
            qr_version=arguments.qr_version,
            correction=arguments.correction,
            codec=arguments.codec,
        )
    elif arguments.command == "decode":
        result = decode_video(
            arguments.video,
            arguments.output,
            scan_every=arguments.scan_every,
            max_output_bytes=arguments.max_output_size,
        )
    else:  # pragma: no cover - argparse guarantees a command
        raise AssertionError(arguments.command)
    _emit(result)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    try:
        return run(parser.parse_args(argv))
    except (Project2OneError, OSError) as exc:
        print(f"p2o: error: {exc}", file=sys.stderr)
        return 2
