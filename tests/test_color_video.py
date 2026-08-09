import os
import shutil
import tempfile
import unittest
from pathlib import Path

from project2one.color_video import (
    ColorLayout,
    decode_color_frame,
    decode_color_video,
    encode_color_video,
    render_color_frame,
)
from project2one.errors import ProtocolError
from project2one.protocol import TransportFrame


def sample_transport(payload: bytes) -> TransportFrame:
    return TransportFrame(
        bundle_hash=bytes(range(32)),
        total_size=len(payload),
        block_index=0,
        block_count=1,
        block_capacity=1,
        source_count=1,
        symbol_size=len(payload),
        symbol_id=0,
        coefficients=1,
        payload=payload,
    )


class ColorFrameTests(unittest.TestCase):
    def test_binary_color_frame_round_trip_and_auto_layout(self):
        layout = ColorLayout(640, 360, cell_size=8, color_bits=3)
        transport = sample_transport(os.urandom(256))
        image = render_color_frame(transport, layout, sequence=41)
        decoded = decode_color_frame(image)
        self.assertIsNotNone(decoded)
        self.assertEqual(decoded.transport, transport)
        self.assertEqual(decoded.sequence, 41)
        self.assertEqual(decoded.layout, layout)

    def test_four_color_frame_round_trip(self):
        layout = ColorLayout(640, 360, cell_size=10, color_bits=2)
        transport = sample_transport(os.urandom(128))
        decoded = decode_color_frame(render_color_frame(transport, layout))
        self.assertIsNotNone(decoded)
        self.assertEqual(decoded.transport, transport)

    def test_packet_corruption_is_an_erasure(self):
        layout = ColorLayout(640, 360, cell_size=8, color_bits=3)
        image = render_color_frame(sample_transport(os.urandom(128)), layout)
        first_data_cell = layout.preamble_cells
        row, column = divmod(first_data_cell, layout.columns)
        y = layout.offset_y + row * layout.cell_size
        x = layout.offset_x + column * layout.cell_size
        image[y : y + layout.cell_size, x : x + layout.cell_size] = (240, 240, 240)
        self.assertIsNone(
            decode_color_frame(
                image,
                cell_size=layout.cell_size,
                color_bits=layout.color_bits,
            )
        )

    def test_layout_capacity_grows_with_color_and_resolution(self):
        monochrome_equivalent = ColorLayout(1280, 720, cell_size=8, color_bits=2)
        high_density = ColorLayout(1920, 1080, cell_size=8, color_bits=3)
        self.assertGreater(high_density.max_symbol_size, monochrome_equivalent.max_symbol_size * 3)

    def test_impossible_target_throughput_is_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "payload.bin"
            source.write_bytes(os.urandom(256))
            with self.assertRaises(ProtocolError):
                encode_color_video(
                    source,
                    root / "payload.avi",
                    width=640,
                    height=360,
                    cell_size=16,
                    color_bits=2,
                    target_throughput=100 * 1024 * 1024,
                    codec="FFV1",
                )


@unittest.skipUnless(
    os.environ.get("P2O_RUN_COLOR_VIDEO_TESTS") == "1" and shutil.which("ffmpeg"),
    "set P2O_RUN_COLOR_VIDEO_TESTS=1 and install FFmpeg for color MP4 test",
)
class ColorVideoIntegrationTests(unittest.TestCase):
    def test_h264_color_video_round_trip(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "payload.bin"
            video = root / "payload.mp4"
            recovered = root / "recovered.bin"
            source.write_bytes(os.urandom(16 * 1024))
            encode_color_video(
                source,
                video,
                symbol_size=1024,
                block_capacity=8,
                redundancy=0.5,
                fps=10,
                width=1280,
                height=720,
                cell_size=10,
                color_bits=3,
                video_bitrate="20M",
            )
            decode_color_video(video, recovered)
            self.assertEqual(recovered.read_bytes(), source.read_bytes())


if __name__ == "__main__":
    unittest.main()
