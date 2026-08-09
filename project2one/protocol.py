from __future__ import annotations

import struct
import zlib
from dataclasses import dataclass

from .errors import ProtocolError


MAGIC = b"P2OF"
VERSION = 1
TEXT_PREFIX = "P2O1:"
FLAG_SYSTEMATIC = 0x01
BASE45_ALPHABET = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ $%*+-./:"
BASE45_VALUES = {character: index for index, character in enumerate(BASE45_ALPHABET)}

_HEADER_WITHOUT_CRC = struct.Struct(">4sBB32sQIIBBHIQ")
_HEADER = struct.Struct(">4sBB32sQIIBBHIQI")


def base45_encode(data: bytes) -> str:
    output: list[str] = []
    index = 0
    while index + 1 < len(data):
        value = data[index] * 256 + data[index + 1]
        output.append(BASE45_ALPHABET[value % 45])
        output.append(BASE45_ALPHABET[(value // 45) % 45])
        output.append(BASE45_ALPHABET[value // (45 * 45)])
        index += 2
    if index < len(data):
        value = data[index]
        output.append(BASE45_ALPHABET[value % 45])
        output.append(BASE45_ALPHABET[value // 45])
    return "".join(output)


def base45_decode(text: str) -> bytes:
    output = bytearray()
    index = 0
    try:
        while index + 2 < len(text):
            value = (
                BASE45_VALUES[text[index]]
                + BASE45_VALUES[text[index + 1]] * 45
                + BASE45_VALUES[text[index + 2]] * 45 * 45
            )
            if value > 0xFFFF:
                raise ProtocolError("invalid Base45 triplet")
            output.extend(divmod(value, 256))
            index += 3
        if len(text) - index == 2:
            value = BASE45_VALUES[text[index]] + BASE45_VALUES[text[index + 1]] * 45
            if value > 0xFF:
                raise ProtocolError("invalid Base45 pair")
            output.append(value)
        elif len(text) - index == 1:
            raise ProtocolError("invalid Base45 length")
    except KeyError as exc:
        raise ProtocolError(f"invalid Base45 character: {exc.args[0]!r}") from exc
    return bytes(output)


@dataclass(frozen=True)
class TransportFrame:
    bundle_hash: bytes
    total_size: int
    block_index: int
    block_count: int
    block_capacity: int
    source_count: int
    symbol_size: int
    symbol_id: int
    coefficients: int
    payload: bytes
    flags: int = 0

    def to_bytes(self) -> bytes:
        if len(self.bundle_hash) != 32:
            raise ProtocolError("bundle_hash must contain 32 bytes")
        if not (0 < self.total_size <= 0xFFFFFFFFFFFFFFFF):
            raise ProtocolError("total_size is out of range")
        if not (0 <= self.block_index < self.block_count <= 0xFFFFFFFF):
            raise ProtocolError("invalid source block index/count")
        if not (1 <= self.source_count <= self.block_capacity <= 64):
            raise ProtocolError("source block capacity must be in the range 1..64")
        if not (1 <= self.symbol_size <= 0xFFFF) or len(self.payload) != self.symbol_size:
            raise ProtocolError("payload length does not match symbol_size")
        if not (0 <= self.symbol_id <= 0xFFFFFFFF):
            raise ProtocolError("symbol_id is out of range")
        valid_mask = (1 << self.source_count) - 1
        if self.coefficients <= 0 or self.coefficients & ~valid_mask:
            raise ProtocolError("coefficient mask is empty or outside the source block")
        header = _HEADER_WITHOUT_CRC.pack(
            MAGIC,
            VERSION,
            self.flags,
            self.bundle_hash,
            self.total_size,
            self.block_index,
            self.block_count,
            self.block_capacity,
            self.source_count,
            self.symbol_size,
            self.symbol_id,
            self.coefficients,
        )
        checksum = zlib.crc32(header + self.payload) & 0xFFFFFFFF
        return header + struct.pack(">I", checksum) + self.payload

    def to_text(self) -> str:
        return TEXT_PREFIX + base45_encode(self.to_bytes())

    @classmethod
    def from_bytes(cls, data: bytes) -> "TransportFrame":
        if len(data) < _HEADER.size:
            raise ProtocolError("transport frame is shorter than its header")
        values = _HEADER.unpack(data[: _HEADER.size])
        (
            magic,
            version,
            flags,
            bundle_hash,
            total_size,
            block_index,
            block_count,
            block_capacity,
            source_count,
            symbol_size,
            symbol_id,
            coefficients,
            checksum,
        ) = values
        if magic != MAGIC or version != VERSION:
            raise ProtocolError("unsupported transport frame")
        payload = data[_HEADER.size :]
        if len(payload) != symbol_size:
            raise ProtocolError("transport frame payload has the wrong length")
        calculated = zlib.crc32(data[: _HEADER.size - 4] + payload) & 0xFFFFFFFF
        if calculated != checksum:
            raise ProtocolError("transport frame checksum mismatch")
        frame = cls(
            bundle_hash=bundle_hash,
            total_size=total_size,
            block_index=block_index,
            block_count=block_count,
            block_capacity=block_capacity,
            source_count=source_count,
            symbol_size=symbol_size,
            symbol_id=symbol_id,
            coefficients=coefficients,
            payload=payload,
            flags=flags,
        )
        frame.to_bytes()  # Reuse the range and coefficient validation.
        return frame

    @classmethod
    def from_text(cls, text: str) -> "TransportFrame":
        if not text.startswith(TEXT_PREFIX):
            raise ProtocolError("not a Project2One QR frame")
        return cls.from_bytes(base45_decode(text[len(TEXT_PREFIX) :]))


def frame_header_size() -> int:
    return _HEADER.size
