from __future__ import annotations

import math
import shutil
import subprocess
from itertools import chain
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from .errors import IncompleteTransferError, ProtocolError
from .fec import DEFAULT_MAX_TRANSFER_BYTES, BundleReceiver, FrameEncoder
from .protocol import TEXT_PREFIX, TransportFrame


@dataclass(frozen=True)
class VideoEncodeSummary:
    output: str
    bundle_sha256: str
    input_bytes: int
    symbols: int
    video_frames: int
    seconds: float
    fps: float
    grid: str
    codec: str


@dataclass(frozen=True)
class VideoDecodeSummary:
    output: str
    frames_scanned: int
    qr_payloads: int
    accepted_symbols: int
    completed_blocks: int
    total_blocks: int
    resumed: bool


def _opencv():
    try:
        import cv2
        import numpy as np
    except ImportError as exc:
        raise ProtocolError(
            "QR video support requires opencv-python and numpy"
        ) from exc
    return cv2, np


def _encoder(cv2, version: int, correction: str):
    levels = {
        "L": cv2.QRCodeEncoder_CORRECT_LEVEL_L,
        "M": cv2.QRCodeEncoder_CORRECT_LEVEL_M,
        "Q": cv2.QRCodeEncoder_CORRECT_LEVEL_Q,
        "H": cv2.QRCodeEncoder_CORRECT_LEVEL_H,
    }
    if not (1 <= version <= 40):
        raise ProtocolError("QR version must be between 1 and 40")
    try:
        level = levels[correction.upper()]
    except KeyError as exc:
        raise ProtocolError("QR correction level must be L, M, Q, or H") from exc
    parameters = cv2.QRCodeEncoder_Params()
    parameters.version = version
    parameters.correction_level = level
    parameters.mode = cv2.QRCodeEncoder_MODE_AUTO
    return cv2.QRCodeEncoder_create(parameters)


def _render_qr(cv2, np, encoder, text: str, width: int, height: int):
    try:
        matrix = encoder.encode(text)
    except cv2.error as exc:
        raise ProtocolError(
            "transport symbol does not fit the selected QR version/correction level; "
            "reduce --symbol-size or increase --qr-version"
        ) from exc
    matrix = np.pad(matrix, ((4, 4), (4, 4)), constant_values=255)
    available = int(min(width, height) * 0.94)
    scale = available // matrix.shape[0]
    if scale < 2:
        raise ProtocolError("video cell is too small for a reliably rendered QR code")
    size = matrix.shape[0] * scale
    qr = cv2.resize(matrix, (size, size), interpolation=cv2.INTER_NEAREST)
    canvas = np.full((height, width), 255, dtype=np.uint8)
    x = (width - size) // 2
    y = (height - size) // 2
    canvas[y : y + size, x : x + size] = qr
    return cv2.cvtColor(canvas, cv2.COLOR_GRAY2BGR)


def _video_codec(output: Path, requested: str) -> str:
    if requested.lower() != "auto":
        return requested
    if output.suffix.lower() == ".mp4" and shutil.which("ffmpeg"):
        return "libx264"
    if output.suffix.lower() in {".avi", ".mkv"}:
        return "FFV1"
    return "mp4v"


class _OpenCvWriter:
    def __init__(self, cv2, output: Path, codec: str, fps: float, size: tuple[int, int]):
        if len(codec) != 4:
            raise ProtocolError(
                f"{codec!r} is not an OpenCV four-character codec and FFmpeg mode was not selected"
            )
        self._writer = cv2.VideoWriter(
            str(output), cv2.VideoWriter_fourcc(*codec), fps, size
        )
        if not self._writer.isOpened():
            raise ProtocolError(
                f"OpenCV could not open {output.suffix or 'the requested'} video with codec {codec}"
            )

    def write(self, frame) -> None:
        self._writer.write(frame)

    def close(self) -> None:
        self._writer.release()


class _FfmpegWriter:
    def __init__(
        self,
        output: Path,
        codec: str,
        fps: float,
        size: tuple[int, int],
        *,
        crf: int = 4,
        preset: str = "medium",
        level: str = "4.0",
        bitrate: str | None = None,
    ):
        executable = shutil.which("ffmpeg")
        if not executable:
            raise ProtocolError("FFmpeg is required for the selected video codec")
        width, height = size
        command = [
            executable,
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "bgr24",
            "-s:v",
            f"{width}x{height}",
            "-r",
            str(fps),
            "-i",
            "pipe:0",
            "-an",
            "-c:v",
            codec,
            "-preset",
            preset,
            "-crf",
            str(crf),
            "-profile:v",
            "high",
            "-level:v",
            level,
            "-g",
            "1",
            "-bf",
            "0",
            "-pix_fmt",
            "yuv420p",
            "-tag:v",
            "avc1",
            "-movflags",
            "+faststart",
        ]
        if bitrate:
            command.extend(
                ["-maxrate", bitrate, "-bufsize", bitrate]
            )
        command.append(str(output))
        self._process = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )

    def write(self, frame) -> None:
        if self._process.stdin is None:
            raise ProtocolError("FFmpeg video pipe is closed")
        try:
            # Keep individual Windows pipe writes bounded. A single 4K BGR frame is
            # about 25 MiB and can otherwise intermittently fail with EINVAL.
            data = memoryview(frame).cast("B")
            offset = 0
            chunk_size = 4 * 1024 * 1024
            while offset < len(data):
                written = self._process.stdin.write(data[offset : offset + chunk_size])
                if not written:
                    raise BrokenPipeError("FFmpeg accepted zero bytes")
                offset += written
        except OSError as exc:
            # Windows may report a closed FFmpeg pipe as EINVAL instead of EPIPE.
            if self._process.poll() is None:
                raise
            message = self._process.stderr.read().decode("utf-8", "replace")
            self._process.stderr.close()
            self._process.wait()
            raise ProtocolError(f"FFmpeg stopped while encoding: {message.strip()}") from exc

    def close(self) -> None:
        if self._process.stdin is not None:
            self._process.stdin.close()
        message = self._process.stderr.read().decode("utf-8", "replace")
        self._process.stderr.close()
        return_code = self._process.wait()
        if return_code:
            raise ProtocolError(f"FFmpeg video encoding failed: {message.strip()}")


def _batched(values: Iterable[TransportFrame], size: int):
    batch: list[TransportFrame] = []
    for value in values:
        batch.append(value)
        if len(batch) == size:
            yield batch
            batch = []
    if batch:
        yield batch


def encode_video(
    input_path: Path,
    output: Path,
    *,
    symbol_size: int = 192,
    block_capacity: int = 32,
    redundancy: float = 1.5,
    fps: float = 8.0,
    width: int = 1280,
    height: int = 720,
    rows: int = 1,
    columns: int = 1,
    hold: int = 1,
    qr_version: int = 15,
    correction: str = "Q",
    codec: str = "auto",
) -> VideoEncodeSummary:
    cv2, np = _opencv()
    input_path = input_path.resolve()
    output = output.resolve()
    if output.exists():
        raise ProtocolError(f"video output already exists: {output}")
    if fps <= 0 or fps > 120:
        raise ProtocolError("fps must be in the range (0, 120]")
    if width < 320 or height < 320 or width % 2 or height % 2:
        raise ProtocolError("video dimensions must be even and at least 320x320")
    if not (1 <= rows <= 4 and 1 <= columns <= 4):
        raise ProtocolError("QR grid rows and columns must each be in the range 1..4")
    if not (1 <= hold <= 30):
        raise ProtocolError("hold must be in the range 1..30")
    output.parent.mkdir(parents=True, exist_ok=True)
    fec_encoder = FrameEncoder(
        input_path,
        symbol_size=symbol_size,
        block_capacity=block_capacity,
        redundancy=redundancy,
    )
    qr_encoder = _encoder(cv2, qr_version, correction)
    selected_codec = _video_codec(output, codec)
    if selected_codec.startswith("lib"):
        writer = _FfmpegWriter(output, selected_codec, fps, (width, height))
    else:
        writer = _OpenCvWriter(cv2, output, selected_codec, fps, (width, height))

    slots = rows * columns
    cell_width = width // columns
    cell_height = height // rows
    written = 0
    try:
        # Render one frame up-front so capacity errors happen before a partial video is kept.
        batches = iter(_batched(fec_encoder.frames(), slots))
        first = next(batches)

        def render(batch: list[TransportFrame]):
            canvas = np.full((height, width, 3), 255, dtype=np.uint8)
            for index, transport in enumerate(batch):
                row, column = divmod(index, columns)
                qr = _render_qr(
                    cv2,
                    np,
                    qr_encoder,
                    transport.to_text(),
                    cell_width,
                    cell_height,
                )
                y = row * cell_height
                x = column * cell_width
                canvas[y : y + cell_height, x : x + cell_width] = qr
            return canvas

        for batch in chain((first,), batches):
            frame = render(batch)
            for _ in range(hold):
                writer.write(frame)
                written += 1
    except Exception:
        try:
            writer.close()
        except Exception:
            pass
        output.unlink(missing_ok=True)
        raise
    try:
        writer.close()
    except Exception:
        output.unlink(missing_ok=True)
        raise
    expected_batches = math.ceil(fec_encoder.plan.total_frames / slots)
    if written != expected_batches * hold:
        output.unlink(missing_ok=True)
        raise ProtocolError("video writer did not receive the expected number of frames")
    return VideoEncodeSummary(
        output=str(output),
        bundle_sha256=fec_encoder.plan.bundle_hash.hex(),
        input_bytes=fec_encoder.plan.total_size,
        symbols=fec_encoder.plan.total_frames,
        video_frames=written,
        seconds=written / fps,
        fps=fps,
        grid=f"{columns}x{rows}",
        codec=selected_codec,
    )


def _decoded_strings(detector, frame) -> list[str]:
    values: list[str] = []
    try:
        found, decoded, _points, _straight = detector.detectAndDecodeMulti(frame)
        if found:
            values.extend(value for value in decoded if value)
    except (ValueError, AttributeError):
        pass
    if not values:
        try:
            decoded, _points, _straight = detector.detectAndDecode(frame)
            if decoded:
                values.append(decoded)
        except ValueError:
            pass
    return values


def decode_video(
    input_video: Path,
    output: Path,
    *,
    scan_every: int = 1,
    max_output_bytes: int = DEFAULT_MAX_TRANSFER_BYTES,
) -> VideoDecodeSummary:
    cv2, _np = _opencv()
    input_video = input_video.resolve()
    output = output.resolve()
    if not input_video.is_file():
        raise ProtocolError(f"video input is not a file: {input_video}")
    if not (1 <= scan_every <= 120):
        raise ProtocolError("scan_every must be between 1 and 120")
    resumed = Path(f"{output}.state.json").exists()
    receiver = BundleReceiver(output, max_output_bytes=max_output_bytes)
    capture = cv2.VideoCapture(str(input_video))
    if not capture.isOpened():
        receiver.close()
        raise ProtocolError(f"OpenCV could not open video: {input_video}")
    detector = cv2.QRCodeDetector()
    frames_scanned = 0
    qr_payloads = 0
    frame_index = 0
    try:
        while True:
            ok, image = capture.read()
            if not ok:
                break
            if frame_index % scan_every:
                frame_index += 1
                continue
            frame_index += 1
            frames_scanned += 1
            for text in _decoded_strings(detector, image):
                if not text.startswith(TEXT_PREFIX):
                    continue
                qr_payloads += 1
                try:
                    receiver.accept(TransportFrame.from_text(text))
                except ProtocolError:
                    # A visually decoded but corrupted payload is an erasure. Outer FEC handles it.
                    continue
        if receiver.bundle_hash is None:
            raise IncompleteTransferError("video contains no decodable Project2One QR frames")
        if not receiver.complete:
            raise IncompleteTransferError(
                f"video ended after {len(receiver.completed)}/{receiver.block_count} blocks; "
                "partial data and resume state were kept"
            )
        receiver.finalize()
        return VideoDecodeSummary(
            output=str(output),
            frames_scanned=frames_scanned,
            qr_payloads=qr_payloads,
            accepted_symbols=receiver.accepted_frames,
            completed_blocks=len(receiver.completed),
            total_blocks=receiver.block_count,
            resumed=resumed,
        )
    finally:
        capture.release()
        receiver.close()
