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
from .color_video import decode_color_video, encode_color_video, probe_color_video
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
        description="Verifiable project bundles transported through QR or color-grid video.",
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

    encode = commands.add_parser("encode", help="encode a file as a QR or color-grid video")
    encode.add_argument("input", type=Path)
    encode.add_argument("output", type=Path)
    encode.add_argument("--mode", choices=("qr", "color"), default="qr")
    encode.add_argument("--symbol-size", type=int)
    encode.add_argument("--block-symbols", type=int, default=32)
    encode.add_argument("--redundancy", type=float)
    encode.add_argument("--fps", type=float)
    encode.add_argument("--size", type=_dimensions, metavar="WIDTHxHEIGHT")
    encode.add_argument("--grid", type=_grid, default=(1, 1), metavar="COLSxROWS")
    encode.add_argument("--hold", type=int, default=1)
    encode.add_argument("--qr-version", type=int, default=15)
    encode.add_argument("--correction", choices=("L", "M", "Q", "H"), default="Q")
    encode.add_argument("--cell-size", type=int, help="color mode tile width/height in pixels")
    encode.add_argument("--color-bits", type=int, choices=(2, 3))
    encode.add_argument(
        "--target-throughput",
        type=_size,
        metavar="BYTES_PER_SECOND",
        help="cap color payload rate, for example 250K or 1M",
    )
    encode.add_argument(
        "--video-bitrate",
        help="FFmpeg H.264 peak bitrate constraint, for example 25M or 80M",
    )
    encode.add_argument("--codec", default="auto")

    decode = commands.add_parser("decode", help="recover a file from a QR or color-grid video")
    decode.add_argument("video", type=Path)
    decode.add_argument("output", type=Path)
    decode.add_argument("--mode", choices=("auto", "qr", "color"), default="auto")
    decode.add_argument("--cell-size", type=int, help="optional color layout hint")
    decode.add_argument("--color-bits", type=int, choices=(2, 3), help="optional color layout hint")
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
        if arguments.mode == "color":
            width, height = arguments.size or (1920, 1080)
            result = encode_color_video(
                arguments.input,
                arguments.output,
                symbol_size=arguments.symbol_size,
                block_capacity=arguments.block_symbols,
                redundancy=0.3 if arguments.redundancy is None else arguments.redundancy,
                fps=30.0 if arguments.fps is None else arguments.fps,
                width=width,
                height=height,
                cell_size=8 if arguments.cell_size is None else arguments.cell_size,
                color_bits=3 if arguments.color_bits is None else arguments.color_bits,
                target_throughput=arguments.target_throughput,
                video_bitrate=arguments.video_bitrate,
                codec=arguments.codec,
            )
        else:
            if any(
                value is not None
                for value in (
                    arguments.cell_size,
                    arguments.color_bits,
                    arguments.target_throughput,
                    arguments.video_bitrate,
                )
            ):
                raise Project2OneError(
                    "--cell-size, --color-bits, --target-throughput, and "
                    "--video-bitrate require --mode color"
                )
            width, height = arguments.size or (1280, 720)
            columns, rows = arguments.grid
            result = encode_video(
                arguments.input,
                arguments.output,
                symbol_size=192 if arguments.symbol_size is None else arguments.symbol_size,
                block_capacity=arguments.block_symbols,
                redundancy=1.5 if arguments.redundancy is None else arguments.redundancy,
                fps=8.0 if arguments.fps is None else arguments.fps,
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
        mode = arguments.mode
        if mode == "auto":
            mode = (
                "color"
                if probe_color_video(
                    arguments.video,
                    cell_size=arguments.cell_size,
                    color_bits=arguments.color_bits,
                )
                else "qr"
            )
        if mode == "color":
            result = decode_color_video(
                arguments.video,
                arguments.output,
                scan_every=arguments.scan_every,
                max_output_bytes=arguments.max_output_size,
                cell_size=arguments.cell_size,
                color_bits=arguments.color_bits,
            )
        else:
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
