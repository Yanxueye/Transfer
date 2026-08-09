from __future__ import annotations

import math
import re
import struct
import zlib
from dataclasses import dataclass
from pathlib import Path

from .errors import IncompleteTransferError, ProtocolError
from .fec import DEFAULT_MAX_TRANSFER_BYTES, BundleReceiver, FrameEncoder
from .protocol import TransportFrame, frame_header_size
from .video import _FfmpegWriter, _OpenCvWriter, _opencv, _video_codec


COLOR_MAGIC = b"P2OC"
COLOR_VERSION = 1
COLOR_HEADER = struct.Struct(">4sBBBBII")
COLOR_CRC_SIZE = 4
MIN_CELL_SIZE = 4
MAX_CELL_SIZE = 64
MAX_SYMBOL_SIZE = 60_000
_BITRATE_RE = re.compile(r"^[1-9][0-9]*(?:\.[0-9]+)?[KMG]?$", re.IGNORECASE)


@dataclass(frozen=True)
class ColorLayout:
    width: int
    height: int
    cell_size: int = 8
    color_bits: int = 3

    def __post_init__(self) -> None:
        if self.width < 320 or self.height < 320 or self.width % 2 or self.height % 2:
            raise ProtocolError("color video dimensions must be even and at least 320x320")
        if not (MIN_CELL_SIZE <= self.cell_size <= MAX_CELL_SIZE):
            raise ProtocolError(
                f"color cell size must be in the range {MIN_CELL_SIZE}..{MAX_CELL_SIZE}"
            )
        if self.color_bits not in (2, 3):
            raise ProtocolError("color_bits must be 2 or 3")
        if self.columns < 8 or self.rows < 8:
            raise ProtocolError("video is too small for the selected color cell size")
        if self.max_symbol_size < 64:
            raise ProtocolError("color grid has less than 64 bytes of usable symbol capacity")

    @property
    def columns(self) -> int:
        return self.width // self.cell_size

    @property
    def rows(self) -> int:
        return self.height // self.cell_size

    @property
    def offset_x(self) -> int:
        return (self.width - self.columns * self.cell_size) // 2

    @property
    def offset_y(self) -> int:
        return (self.height - self.rows * self.cell_size) // 2

    @property
    def palette_size(self) -> int:
        return 1 << self.color_bits

    @property
    def preamble_cells(self) -> int:
        # Three observed copies of each color calibrate the decoder after YUV conversion.
        return self.palette_size * 3

    @property
    def data_cells(self) -> int:
        return self.columns * self.rows - self.preamble_cells

    @property
    def raw_capacity(self) -> int:
        return self.data_cells * self.color_bits // 8

    @property
    def max_symbol_size(self) -> int:
        overhead = COLOR_HEADER.size + COLOR_CRC_SIZE + frame_header_size()
        return min(MAX_SYMBOL_SIZE, self.raw_capacity - overhead)


@dataclass(frozen=True)
class DecodedColorFrame:
    transport: TransportFrame
    sequence: int
    layout: ColorLayout


@dataclass(frozen=True)
class ColorVideoEncodeSummary:
    output: str
    mode: str
    bundle_sha256: str
    input_bytes: int
    symbol_size: int
    symbols: int
    video_frames: int
    seconds: float
    fps: float
    size: str
    cell_size: int
    color_bits: int
    raw_frame_capacity: int
    effective_bytes_per_second: float
    video_bitrate: str | None
    codec: str


@dataclass(frozen=True)
class ColorVideoDecodeSummary:
    output: str
    mode: str
    frames_scanned: int
    color_payloads: int
    rejected_frames: int
    accepted_symbols: int
    completed_blocks: int
    total_blocks: int
    resumed: bool
    cell_size: int
    color_bits: int


def _palette(np, color_bits: int):
    low, high = 16, 240
    if color_bits == 2:
        # Black, blue, red, and white remain well separated after YUV420 chroma loss.
        return np.asarray(
            [
                (low, low, low),
                (high, low, low),
                (low, low, high),
                (high, high, high),
            ],
            dtype=np.uint8,
        )
    return np.asarray(
        [
            (
                high if value & 1 else low,
                high if value & 2 else low,
                high if value & 4 else low,
            )
            for value in range(8)
        ],
        dtype=np.uint8,
    )


def _packet(transport: TransportFrame, layout: ColorLayout, sequence: int) -> bytes:
    payload = transport.to_bytes()
    header = COLOR_HEADER.pack(
        COLOR_MAGIC,
        COLOR_VERSION,
        layout.color_bits,
        layout.cell_size,
        0,
        len(payload),
        sequence,
    )
    checksum = zlib.crc32(header + payload) & 0xFFFFFFFF
    packet = header + payload + struct.pack(">I", checksum)
    if len(packet) > layout.raw_capacity:
        raise ProtocolError(
            f"transport frame needs {len(packet)} bytes but the color grid holds "
            f"{layout.raw_capacity}; reduce --symbol-size or --cell-size"
        )
    return packet


def _bytes_to_symbols(np, data: bytes, bits: int):
    bit_values = np.unpackbits(np.frombuffer(data, dtype=np.uint8))
    padding = (-len(bit_values)) % bits
    if padding:
        bit_values = np.pad(bit_values, (0, padding))
    groups = bit_values.reshape(-1, bits)
    weights = (1 << np.arange(bits - 1, -1, -1, dtype=np.uint8))
    return (groups * weights).sum(axis=1).astype(np.uint8)


def _symbols_to_bytes(np, symbols, bits: int) -> bytes:
    shifts = np.arange(bits - 1, -1, -1, dtype=np.uint8)
    bit_values = ((symbols[:, None] >> shifts) & 1).astype(np.uint8).reshape(-1)
    return np.packbits(bit_values).tobytes()


def render_color_frame(
    transport: TransportFrame,
    layout: ColorLayout,
    sequence: int = 0,
):
    cv2, np = _opencv()
    packet = _packet(transport, layout, sequence)
    palette = _palette(np, layout.color_bits)
    preamble = np.tile(np.arange(layout.palette_size, dtype=np.uint8), 3)
    data_symbols = _bytes_to_symbols(np, packet, layout.color_bits)
    symbol_count = layout.columns * layout.rows
    if len(preamble) + len(data_symbols) > symbol_count:
        raise ProtocolError("encoded color packet exceeds the selected grid")
    symbols = np.zeros(symbol_count, dtype=np.uint8)
    symbols[: len(preamble)] = preamble
    symbols[len(preamble) : len(preamble) + len(data_symbols)] = data_symbols
    cells = palette[symbols].reshape(layout.rows, layout.columns, 3)
    grid = cv2.resize(
        cells,
        (layout.columns * layout.cell_size, layout.rows * layout.cell_size),
        interpolation=cv2.INTER_NEAREST,
    )
    canvas = np.full((layout.height, layout.width, 3), 16, dtype=np.uint8)
    y, x = layout.offset_y, layout.offset_x
    canvas[y : y + grid.shape[0], x : x + grid.shape[1]] = grid
    return canvas


def _sample_cells(np, image, layout: ColorLayout, count: int | None = None):
    total = layout.columns * layout.rows
    count = total if count is None else min(count, total)
    indices = np.arange(count, dtype=np.int64)
    cell_y = indices // layout.columns
    cell_x = indices % layout.columns
    y = layout.offset_y + cell_y * layout.cell_size + layout.cell_size // 2
    x = layout.offset_x + cell_x * layout.cell_size + layout.cell_size // 2
    return image[y, x].astype(np.int32)


def _classify(np, samples, layout: ColorLayout):
    expected = np.tile(np.arange(layout.palette_size, dtype=np.uint8), 3)
    if len(samples) < len(expected):
        return None
    calibration = samples[: len(expected)]
    prototypes = np.vstack(
        [calibration[expected == value].mean(axis=0) for value in range(layout.palette_size)]
    ).astype(np.int32)
    differences = samples[:, None, :] - prototypes[None, :, :]
    distances = (differences * differences).sum(axis=2)
    return distances.argmin(axis=1).astype(np.uint8)


def _header_for_layout(np, image, layout: ColorLayout):
    header_symbols = math.ceil(COLOR_HEADER.size * 8 / layout.color_bits)
    count = layout.preamble_cells + header_symbols
    samples = _sample_cells(np, image, layout, count)
    symbols = _classify(np, samples, layout)
    if symbols is None:
        return None
    raw = _symbols_to_bytes(np, symbols[layout.preamble_cells :], layout.color_bits)
    if len(raw) < COLOR_HEADER.size:
        return None
    try:
        values = COLOR_HEADER.unpack(raw[: COLOR_HEADER.size])
    except struct.error:
        return None
    magic, version, bits, cell_size, flags, payload_size, sequence = values
    if (
        magic != COLOR_MAGIC
        or version != COLOR_VERSION
        or bits != layout.color_bits
        or cell_size != layout.cell_size
        or flags != 0
        or payload_size < frame_header_size()
        or payload_size + COLOR_HEADER.size + COLOR_CRC_SIZE > layout.raw_capacity
    ):
        return None
    return payload_size, sequence


def _decode_layout(np, image, layout: ColorLayout) -> DecodedColorFrame | None:
    header = _header_for_layout(np, image, layout)
    if header is None:
        return None
    payload_size, sequence = header
    packet_size = COLOR_HEADER.size + payload_size + COLOR_CRC_SIZE
    packet_symbols = math.ceil(packet_size * 8 / layout.color_bits)
    samples = _sample_cells(np, image, layout, layout.preamble_cells + packet_symbols)
    symbols = _classify(np, samples, layout)
    if symbols is None:
        return None
    raw = _symbols_to_bytes(np, symbols[layout.preamble_cells :], layout.color_bits)
    packet = raw[:packet_size]
    header_bytes = packet[: COLOR_HEADER.size]
    payload = packet[COLOR_HEADER.size : COLOR_HEADER.size + payload_size]
    expected_crc = struct.unpack(">I", packet[-COLOR_CRC_SIZE:])[0]
    if zlib.crc32(header_bytes + payload) & 0xFFFFFFFF != expected_crc:
        return None
    try:
        transport = TransportFrame.from_bytes(payload)
    except ProtocolError:
        return None
    return DecodedColorFrame(transport=transport, sequence=sequence, layout=layout)


def _candidate_cell_sizes(hint: int | None):
    if hint is not None:
        return (hint,)
    preferred = [8, 6, 10, 12, 4, 16, 20, 24, 32]
    return tuple(preferred + [value for value in range(MIN_CELL_SIZE, MAX_CELL_SIZE + 1) if value not in preferred])


def decode_color_frame(
    image,
    *,
    cell_size: int | None = None,
    color_bits: int | None = None,
) -> DecodedColorFrame | None:
    _cv2, np = _opencv()
    if image is None or len(image.shape) != 3 or image.shape[2] != 3:
        raise ProtocolError("color frame must be a BGR image")
    height, width = image.shape[:2]
    bit_candidates = (color_bits,) if color_bits is not None else (3, 2)
    for candidate_cell in _candidate_cell_sizes(cell_size):
        for candidate_bits in bit_candidates:
            try:
                layout = ColorLayout(width, height, candidate_cell, candidate_bits)
            except ProtocolError:
                continue
            if _header_for_layout(np, image, layout) is None:
                continue
            decoded = _decode_layout(np, image, layout)
            if decoded is not None:
                return decoded
    return None


def _h264_level(width: int, height: int, fps: float) -> str:
    pixels_per_second = width * height * fps
    if pixels_per_second <= 1920 * 1080 * 30:
        return "4.1"
    if pixels_per_second <= 1920 * 1080 * 60:
        return "4.2"
    if pixels_per_second <= 4096 * 2160 * 30:
        return "5.1"
    if pixels_per_second <= 4096 * 2160 * 60:
        return "5.2"
    return "6.0"


def encode_color_video(
    input_path: Path,
    output: Path,
    *,
    symbol_size: int | None = None,
    block_capacity: int = 32,
    redundancy: float = 0.3,
    fps: float = 30.0,
    width: int = 1920,
    height: int = 1080,
    cell_size: int = 8,
    color_bits: int = 3,
    target_throughput: int | None = None,
    video_bitrate: str | None = None,
    codec: str = "auto",
) -> ColorVideoEncodeSummary:
    cv2, _np = _opencv()
    input_path = input_path.resolve()
    output = output.resolve()
    if output.exists():
        raise ProtocolError(f"video output already exists: {output}")
    if not (0 < fps <= 120):
        raise ProtocolError("fps must be in the range (0, 120]")
    if not (0.0 <= redundancy <= 10.0):
        raise ProtocolError("redundancy must be between 0.0 and 10.0")
    if video_bitrate is not None and not _BITRATE_RE.fullmatch(video_bitrate):
        raise ProtocolError("video bitrate must look like 20M, 8000K, or 5000000")
    layout = ColorLayout(width, height, cell_size, color_bits)
    if symbol_size is not None and target_throughput is not None:
        raise ProtocolError("use either --symbol-size or --target-throughput, not both")
    if target_throughput is not None:
        if target_throughput <= 0:
            raise ProtocolError("target throughput must be positive")
        required = math.ceil(target_throughput * (1.0 + redundancy) / fps)
        if required > layout.max_symbol_size:
            maximum = layout.max_symbol_size * fps / (1.0 + redundancy)
            raise ProtocolError(
                f"target throughput exceeds this layout's estimated maximum of {maximum:.0f} B/s"
            )
        symbol_size = max(64, required)
    if symbol_size is None:
        symbol_size = layout.max_symbol_size
    if not (64 <= symbol_size <= layout.max_symbol_size):
        raise ProtocolError(
            f"symbol_size must be between 64 and {layout.max_symbol_size} for this color layout"
        )
    output.parent.mkdir(parents=True, exist_ok=True)
    fec_encoder = FrameEncoder(
        input_path,
        symbol_size=symbol_size,
        block_capacity=block_capacity,
        redundancy=redundancy,
    )
    selected_codec = _video_codec(output, codec)
    if selected_codec.startswith("lib"):
        writer = _FfmpegWriter(
            output,
            selected_codec,
            fps,
            (width, height),
            crf=4,
            preset="fast",
            level=_h264_level(width, height, fps),
            bitrate=video_bitrate,
        )
    else:
        writer = _OpenCvWriter(cv2, output, selected_codec, fps, (width, height))
    written = 0
    try:
        for sequence, transport in enumerate(fec_encoder.frames()):
            writer.write(render_color_frame(transport, layout, sequence))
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
    if written != fec_encoder.plan.total_frames:
        output.unlink(missing_ok=True)
        raise ProtocolError("color video writer did not receive the expected number of frames")
    seconds = written / fps
    return ColorVideoEncodeSummary(
        output=str(output),
        mode="color",
        bundle_sha256=fec_encoder.plan.bundle_hash.hex(),
        input_bytes=fec_encoder.plan.total_size,
        symbol_size=symbol_size,
        symbols=fec_encoder.plan.total_frames,
        video_frames=written,
        seconds=seconds,
        fps=fps,
        size=f"{width}x{height}",
        cell_size=cell_size,
        color_bits=color_bits,
        raw_frame_capacity=layout.raw_capacity,
        effective_bytes_per_second=fec_encoder.plan.total_size / seconds,
        video_bitrate=video_bitrate,
        codec=selected_codec,
    )


def probe_color_video(
    input_video: Path,
    *,
    cell_size: int | None = None,
    color_bits: int | None = None,
    max_frames: int = 8,
) -> bool:
    cv2, _np = _opencv()
    capture = cv2.VideoCapture(str(input_video.resolve()))
    if not capture.isOpened():
        raise ProtocolError(f"OpenCV could not open video: {input_video}")
    try:
        for _ in range(max_frames):
            ok, image = capture.read()
            if not ok:
                break
            if decode_color_frame(image, cell_size=cell_size, color_bits=color_bits):
                return True
        return False
    finally:
        capture.release()


def decode_color_video(
    input_video: Path,
    output: Path,
    *,
    scan_every: int = 1,
    max_output_bytes: int = DEFAULT_MAX_TRANSFER_BYTES,
    cell_size: int | None = None,
    color_bits: int | None = None,
) -> ColorVideoDecodeSummary:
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
    frames_scanned = 0
    payloads = 0
    rejected = 0
    frame_index = 0
    detected_layout: ColorLayout | None = None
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
            decoded = decode_color_frame(
                image,
                cell_size=detected_layout.cell_size if detected_layout else cell_size,
                color_bits=detected_layout.color_bits if detected_layout else color_bits,
            )
            if decoded is None:
                rejected += 1
                continue
            detected_layout = decoded.layout
            payloads += 1
            try:
                receiver.accept(decoded.transport)
            except ProtocolError:
                rejected += 1
                continue
        if receiver.bundle_hash is None:
            raise IncompleteTransferError("video contains no decodable Project2One color frames")
        if not receiver.complete:
            raise IncompleteTransferError(
                f"video ended after {len(receiver.completed)}/{receiver.block_count} blocks; "
                "partial data and resume state were kept"
            )
        receiver.finalize()
        assert detected_layout is not None
        return ColorVideoDecodeSummary(
            output=str(output),
            mode="color",
            frames_scanned=frames_scanned,
            color_payloads=payloads,
            rejected_frames=rejected,
            accepted_symbols=receiver.accepted_frames,
            completed_blocks=len(receiver.completed),
            total_blocks=receiver.block_count,
            resumed=resumed,
            cell_size=detected_layout.cell_size,
            color_bits=detected_layout.color_bits,
        )
    finally:
        capture.release()
        receiver.close()
