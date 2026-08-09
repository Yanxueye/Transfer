from __future__ import annotations

import hashlib
import math
import os
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Iterator

from .errors import IncompleteTransferError, ProtocolError
from .protocol import FLAG_SYSTEMATIC, TransportFrame


DEFAULT_MAX_TRANSFER_BYTES = 16 * 1024**3


def sha256_file(path: Path, buffer_size: int = 4 * 1024 * 1024) -> bytes:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while data := stream.read(buffer_size):
            digest.update(data)
    return digest.digest()


def _xor(left: bytearray, right: bytes | bytearray) -> None:
    for index, value in enumerate(right):
        left[index] ^= value


def _repair_mask(bundle_hash: bytes, block_index: int, symbol_id: int, count: int) -> int:
    material = (
        bundle_hash
        + block_index.to_bytes(4, "big")
        + symbol_id.to_bytes(4, "big")
    )
    mask = int.from_bytes(hashlib.sha256(material).digest()[:8], "big") & ((1 << count) - 1)
    if mask == 0:
        mask = 1 << (symbol_id % count)
    return mask


@dataclass(frozen=True)
class EncodingPlan:
    total_size: int
    bundle_hash: bytes
    symbol_size: int
    block_capacity: int
    block_count: int
    total_source_symbols: int
    total_frames: int


class FrameEncoder:
    """Systematic, rateless-style random linear encoder over GF(2).

    Blocks are deliberately capped at 64 source symbols. This makes decoding
    bounded and permits the coefficient vector to travel directly in each
    self-describing frame. The wire format can later gain a RaptorQ encoding
    identifier without changing the archive or QR/video layers.
    """

    def __init__(
        self,
        path: Path,
        *,
        symbol_size: int = 192,
        block_capacity: int = 32,
        redundancy: float = 1.5,
    ) -> None:
        self.path = path.resolve()
        if not self.path.is_file():
            raise ProtocolError(f"input is not a file: {self.path}")
        if not (64 <= symbol_size <= 60_000):
            raise ProtocolError("symbol_size must be between 64 and 60000 bytes")
        if not (1 <= block_capacity <= 64):
            raise ProtocolError("block_capacity must be between 1 and 64")
        if not (0.0 <= redundancy <= 10.0):
            raise ProtocolError("redundancy must be between 0.0 and 10.0")
        self.total_size = self.path.stat().st_size
        if self.total_size == 0:
            raise ProtocolError("cannot optically encode an empty file")
        self.bundle_hash = sha256_file(self.path)
        self.symbol_size = symbol_size
        self.block_capacity = block_capacity
        self.redundancy = redundancy
        self.total_source_symbols = math.ceil(self.total_size / symbol_size)
        self.block_count = math.ceil(self.total_source_symbols / block_capacity)
        total_frames = 0
        for block_index in range(self.block_count):
            count = self._source_count(block_index)
            total_frames += count + math.ceil(count * redundancy)
        self.plan = EncodingPlan(
            total_size=self.total_size,
            bundle_hash=self.bundle_hash,
            symbol_size=symbol_size,
            block_capacity=block_capacity,
            block_count=self.block_count,
            total_source_symbols=self.total_source_symbols,
            total_frames=total_frames,
        )

    def _source_count(self, block_index: int) -> int:
        return min(
            self.block_capacity,
            self.total_source_symbols - block_index * self.block_capacity,
        )

    def _read_block(self, stream: BinaryIO, block_index: int) -> list[bytes]:
        count = self._source_count(block_index)
        stream.seek(block_index * self.block_capacity * self.symbol_size)
        source: list[bytes] = []
        for _ in range(count):
            data = stream.read(self.symbol_size)
            source.append(data.ljust(self.symbol_size, b"\x00"))
        return source

    def frames(self) -> Iterator[TransportFrame]:
        with self.path.open("rb") as stream:
            for block_index in range(self.block_count):
                source = self._read_block(stream, block_index)
                count = len(source)
                repair_count = math.ceil(count * self.redundancy)
                for source_index, payload in enumerate(source):
                    yield TransportFrame(
                        bundle_hash=self.bundle_hash,
                        total_size=self.total_size,
                        block_index=block_index,
                        block_count=self.block_count,
                        block_capacity=self.block_capacity,
                        source_count=count,
                        symbol_size=self.symbol_size,
                        symbol_id=source_index,
                        coefficients=1 << source_index,
                        payload=payload,
                        flags=FLAG_SYSTEMATIC,
                    )
                for repair_index in range(repair_count):
                    symbol_id = count + repair_index
                    coefficients = _repair_mask(
                        self.bundle_hash, block_index, symbol_id, count
                    )
                    payload = bytearray(self.symbol_size)
                    for source_index in range(count):
                        if coefficients & (1 << source_index):
                            _xor(payload, source[source_index])
                    yield TransportFrame(
                        bundle_hash=self.bundle_hash,
                        total_size=self.total_size,
                        block_index=block_index,
                        block_count=self.block_count,
                        block_capacity=self.block_capacity,
                        source_count=count,
                        symbol_size=self.symbol_size,
                        symbol_id=symbol_id,
                        coefficients=coefficients,
                        payload=bytes(payload),
                    )


class BlockDecoder:
    def __init__(self, source_count: int, symbol_size: int) -> None:
        self.source_count = source_count
        self.symbol_size = symbol_size
        self._basis: dict[int, tuple[int, bytearray]] = {}
        self._symbol_ids: set[int] = set()

    @property
    def rank(self) -> int:
        return len(self._basis)

    @property
    def complete(self) -> bool:
        return self.rank == self.source_count

    def add(self, symbol_id: int, coefficients: int, payload: bytes) -> bool:
        if symbol_id in self._symbol_ids:
            return False
        self._symbol_ids.add(symbol_id)
        if len(payload) != self.symbol_size:
            raise ProtocolError("FEC symbol has an unexpected size")
        if coefficients <= 0 or coefficients & ~((1 << self.source_count) - 1):
            raise ProtocolError("FEC coefficient vector is invalid")
        mask = coefficients
        data = bytearray(payload)
        # Reduce against every existing pivot before selecting a new pivot.
        # The basis is maintained in reduced row-echelon form, so this single
        # ordered pass cannot reintroduce an already-visited pivot.
        for pivot in sorted(self._basis):
            pivot_bit = 1 << pivot
            if mask & pivot_bit:
                row_mask, row_data = self._basis[pivot]
                mask ^= row_mask
                _xor(data, row_data)
        if not mask:
            return False

        pivot_bit = mask & -mask
        pivot = pivot_bit.bit_length() - 1
        for other_pivot, (other_mask, other_data) in list(self._basis.items()):
            if other_mask & pivot_bit:
                _xor(other_data, data)
                self._basis[other_pivot] = (other_mask ^ mask, other_data)
        self._basis[pivot] = (mask, data)
        return True

    def data(self) -> bytes:
        if not self.complete:
            raise IncompleteTransferError(
                f"source block rank is {self.rank}/{self.source_count}"
            )
        output = bytearray()
        for index in range(self.source_count):
            mask, data = self._basis[index]
            if mask != 1 << index:
                raise ProtocolError("internal FEC matrix did not reduce to identity")
            output.extend(data)
        return bytes(output)


class BundleReceiver:
    def __init__(
        self, output: Path, *, max_output_bytes: int = DEFAULT_MAX_TRANSFER_BYTES
    ) -> None:
        self.output = output.resolve()
        if self.output.exists():
            raise ProtocolError(f"decoded output already exists: {self.output}")
        self.part = Path(f"{self.output}.part")
        self.state = Path(f"{self.output}.state.json")
        self.bundle_hash: bytes | None = None
        self.total_size = 0
        self.block_count = 0
        self.block_capacity = 0
        self.symbol_size = 0
        self.completed: set[int] = set()
        self.blocks: dict[int, BlockDecoder] = {}
        self.accepted_frames = 0
        self.foreign_frames = 0
        self._stream: BinaryIO | None = None
        if max_output_bytes <= 0:
            raise ProtocolError("max_output_bytes must be positive")
        self.max_output_bytes = max_output_bytes
        self._load_resume_state()

    def _load_resume_state(self) -> None:
        if not self.state.exists():
            if self.part.exists():
                raise ProtocolError(
                    f"partial output exists without resume state: {self.part}"
                )
            return
        import json

        try:
            value = json.loads(self.state.read_text(encoding="utf-8"))
            if value["version"] != 1:
                raise ValueError("unsupported state version")
            self.bundle_hash = bytes.fromhex(value["bundle_hash"])
            self.total_size = int(value["total_size"])
            self.block_count = int(value["block_count"])
            self.block_capacity = int(value["block_capacity"])
            self.symbol_size = int(value["symbol_size"])
            self.completed = {int(item) for item in value["completed"]}
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise ProtocolError(f"invalid resume state: {self.state}") from exc
        if not self.part.is_file() or self.part.stat().st_size != self.total_size:
            raise ProtocolError("resume data file is missing or has the wrong size")
        if not (0 < self.total_size <= self.max_output_bytes):
            raise ProtocolError("resume data exceeds the configured output-size limit")
        if self.bundle_hash is None or len(self.bundle_hash) != 32:
            raise ProtocolError("resume state has an invalid bundle hash")
        if not (1 <= self.block_capacity <= 64 and 1 <= self.symbol_size <= 60_000):
            raise ProtocolError("resume state has invalid coding parameters")
        total_symbols = math.ceil(self.total_size / self.symbol_size)
        expected_blocks = math.ceil(total_symbols / self.block_capacity)
        if self.block_count != expected_blocks:
            raise ProtocolError("resume state has an inconsistent block count")
        if any(index < 0 or index >= self.block_count for index in self.completed):
            raise ProtocolError("resume state contains an invalid completed block")
        self._stream = self.part.open("r+b")

    def _initialize(self, frame: TransportFrame) -> None:
        if self.output.exists():
            raise ProtocolError(f"decoded output already exists: {self.output}")
        if not (0 < frame.total_size <= self.max_output_bytes):
            raise ProtocolError(
                f"declared output size {frame.total_size} exceeds the configured limit "
                f"of {self.max_output_bytes}"
            )
        total_symbols = math.ceil(frame.total_size / frame.symbol_size)
        expected_blocks = math.ceil(total_symbols / frame.block_capacity)
        if frame.block_count != expected_blocks:
            raise ProtocolError("frame block_count is inconsistent with total_size")
        self.output.parent.mkdir(parents=True, exist_ok=True)
        self.bundle_hash = frame.bundle_hash
        self.total_size = frame.total_size
        self.block_count = frame.block_count
        self.block_capacity = frame.block_capacity
        self.symbol_size = frame.symbol_size
        self._stream = self.part.open("w+b")
        self._stream.truncate(self.total_size)
        self._save_state()

    def _metadata_matches(self, frame: TransportFrame) -> bool:
        return (
            frame.bundle_hash == self.bundle_hash
            and frame.total_size == self.total_size
            and frame.block_count == self.block_count
            and frame.block_capacity == self.block_capacity
            and frame.symbol_size == self.symbol_size
        )

    def _expected_source_count(self, block_index: int) -> int:
        total_symbols = math.ceil(self.total_size / self.symbol_size)
        return min(
            self.block_capacity,
            total_symbols - block_index * self.block_capacity,
        )

    def _save_state(self) -> None:
        import json

        if self.bundle_hash is None:
            return
        value = {
            "version": 1,
            "bundle_hash": self.bundle_hash.hex(),
            "total_size": self.total_size,
            "block_count": self.block_count,
            "block_capacity": self.block_capacity,
            "symbol_size": self.symbol_size,
            "completed": sorted(self.completed),
        }
        temporary = Path(f"{self.state}.tmp")
        temporary.write_text(
            json.dumps(value, sort_keys=True, separators=(",", ":")),
            encoding="utf-8",
        )
        os.replace(temporary, self.state)

    def accept(self, frame: TransportFrame) -> bool:
        if self.bundle_hash is None:
            self._initialize(frame)
        if not self._metadata_matches(frame):
            self.foreign_frames += 1
            return False
        expected = self._expected_source_count(frame.block_index)
        if expected <= 0 or frame.source_count != expected:
            raise ProtocolError("frame source_count is inconsistent with transfer metadata")
        if frame.block_index in self.completed:
            return False
        decoder = self.blocks.setdefault(
            frame.block_index,
            BlockDecoder(frame.source_count, frame.symbol_size),
        )
        if decoder.source_count != frame.source_count:
            raise ProtocolError("conflicting source block metadata")
        independent = decoder.add(frame.symbol_id, frame.coefficients, frame.payload)
        self.accepted_frames += 1
        if decoder.complete:
            assert self._stream is not None
            offset = frame.block_index * self.block_capacity * self.symbol_size
            remaining = max(0, self.total_size - offset)
            data = decoder.data()[:remaining]
            self._stream.seek(offset)
            self._stream.write(data)
            self._stream.flush()
            self.completed.add(frame.block_index)
            del self.blocks[frame.block_index]
            self._save_state()
        return independent

    @property
    def complete(self) -> bool:
        return self.block_count > 0 and len(self.completed) == self.block_count

    def finalize(self) -> Path:
        if not self.complete or self.bundle_hash is None:
            ranks = {
                index: f"{decoder.rank}/{decoder.source_count}"
                for index, decoder in self.blocks.items()
            }
            raise IncompleteTransferError(
                f"recording is incomplete: {len(self.completed)}/{self.block_count} blocks; "
                f"partial ranks={ranks}"
            )
        if self._stream is not None:
            self._stream.flush()
            self._stream.close()
            self._stream = None
        observed = sha256_file(self.part)
        if observed != self.bundle_hash:
            raise ProtocolError("reconstructed file SHA-256 does not match the sender")
        os.replace(self.part, self.output)
        self.state.unlink(missing_ok=True)
        return self.output

    def close(self) -> None:
        if self._stream is not None:
            self._stream.flush()
            self._stream.close()
            self._stream = None
        if self.bundle_hash is not None and not self.complete:
            self._save_state()
