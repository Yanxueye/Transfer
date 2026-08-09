# Project2One transport protocol v1

This document describes the QR payload used by Project2One 0.1. It is independent from the `.p2o` archive format.

## Text envelope

OpenCV's QR encoder accepts text. A binary transport frame is encoded with RFC 9285-style Base45 and prefixed with:

```text
P2O1:
```

Base45's alphabet is the QR alphanumeric alphabet, allowing QR encoders to use the denser alphanumeric mode.

## Binary frame

All integers use network byte order.

| Field | Bytes | Description |
|---|---:|---|
| magic | 4 | ASCII `P2OF` |
| version | 1 | Protocol version, currently `1` |
| flags | 1 | Bit 0 marks a systematic/source symbol |
| bundle_hash | 32 | SHA-256 of the complete transported file |
| total_size | 8 | Original byte length |
| block_index | 4 | Zero-based source block number |
| block_count | 4 | Total source block count |
| block_capacity | 1 | Maximum source symbols per block, 1–64 |
| source_count | 1 | Actual source symbols in this block |
| symbol_size | 2 | Payload size, including final zero padding |
| symbol_id | 4 | Systematic or repair symbol identifier |
| coefficients | 8 | GF(2) coefficient bitmap |
| CRC32 | 4 | CRC of the preceding header and payload |
| payload | symbol_size | Encoded symbol bytes |

The fixed header is 74 bytes. Every frame is self-describing; no frame zero or video timestamp is required.

## Source blocks and repair symbols

The input stream is divided into `symbol_size` byte symbols, zero-padding only the final symbol. Symbols are grouped into blocks of at most `block_capacity` entries.

For every block the sender first emits all systematic symbols. It then emits `ceil(source_count * redundancy)` repair symbols. A repair symbol is the bytewise XOR of source symbols selected by its coefficient bitmap.

The repair bitmap is deterministic:

```text
SHA256(bundle_hash || block_index || symbol_id)[0:8]
```

masked to `source_count` bits. A zero bitmap is replaced with one deterministic source bit.

The receiver performs incremental Gaussian elimination over GF(2). Duplicate and linearly dependent frames are ignored. A source block is written to the partial output only after its coefficient matrix reaches full rank.

## Resume state

Completed source-block indexes and immutable session metadata are stored next to the partial output. Incomplete matrices are intentionally not serialized. A later scan keeps completed blocks and rebuilds only incomplete blocks.

The reconstructed file is published only after its complete SHA-256 matches `bundle_hash`.

## Evolution

Version 1 has no `encoding_id`; it always means the bounded GF(2) code above. A future incompatible header supporting RaptorQ will use a new protocol version. QR/video codecs remain outside this protocol and can change without changing frame semantics.
# Project2One color-grid transport

The color-grid transport is an alternative visual layer. It carries the same
binary `TransportFrame` used by QR mode, so the archive, FEC, resume, and final
SHA-256 rules are unchanged.

## Layout

- The video frame is divided into centered, fixed-size square cells.
- Supported palettes contain four colors (2 bits/cell) or eight colors
  (3 bits/cell).
- The first `palette_size * 3` cells contain three ordered copies of every
  palette entry. The decoder uses these samples to calibrate colors after
  RGB/YUV conversion.
- Remaining cells contain the packet bitstream in row-major, most-significant-
  bit-first order. Unused cells are zero.

The decoder initially tries the supported cell sizes and palette depths against
the packet magic. Once a valid packet is found, that layout is reused for the
remaining frames.

## Packet

The big-endian color packet header is `>4sBBBBII`:

| Field | Size | Meaning |
| --- | ---: | --- |
| magic | 4 | `P2OC` |
| version | 1 | Color transport version, currently `1` |
| color_bits | 1 | `2` or `3` |
| cell_size | 1 | Cell edge length in pixels |
| flags | 1 | Must currently be zero |
| payload_size | 4 | Binary `TransportFrame` byte length |
| sequence | 4 | Monotonic video-frame number |

The header is followed by the binary `TransportFrame` and a big-endian CRC32
over header plus payload. A color-packet CRC failure or the inner transport CRC
failure makes the entire frame an erasure; it is never passed to the FEC
receiver.

## Capacity and bandwidth

For a video of `W x H`, cell edge `C`, and `B` bits/cell:

```text
columns       = floor(W / C)
rows          = floor(H / C)
raw bytes     = floor((columns * rows - 3 * 2^B) * B / 8)
symbol bytes  = min(60000, raw bytes - color header - CRC - transport header)
source rate   ~= symbol bytes * FPS / (1 + redundancy)
```

The video bitrate is a separate constraint: raising the logical source rate
without allocating enough codec bitrate will turn more frames into erasures.
The CLI therefore exposes both `--target-throughput` and `--video-bitrate`.

