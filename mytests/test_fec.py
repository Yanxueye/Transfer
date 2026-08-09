import os
import random
import tempfile
import unittest
from pathlib import Path

from project2one.fec import BundleReceiver, FrameEncoder
from project2one.errors import ProtocolError


class FecTests(unittest.TestCase):
    def test_recovers_dropped_reordered_and_duplicate_symbols(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source.bin"
            output = root / "recovered.bin"
            source.write_bytes(os.urandom(50_123))
            encoder = FrameEncoder(
                source, symbol_size=512, block_capacity=16, redundancy=1.0
            )
            by_block = {}
            for frame in encoder.frames():
                by_block.setdefault(frame.block_index, []).append(frame)

            selected = []
            for frames in by_block.values():
                # Drop one quarter of the systematic symbols, keep all repair rows.
                selected.extend(
                    frame
                    for frame in frames
                    if frame.source_count < 4
                    or frame.symbol_id >= frame.source_count
                    or frame.symbol_id % 4
                )
            selected.extend(selected[:5])
            random.Random(20260809).shuffle(selected)

            receiver = BundleReceiver(output)
            try:
                for frame in selected:
                    receiver.accept(frame)
                receiver.finalize()
            finally:
                receiver.close()
            self.assertEqual(output.read_bytes(), source.read_bytes())

    def test_resume_keeps_completed_blocks(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source.bin"
            output = root / "recovered.bin"
            source.write_bytes(os.urandom(20_000))
            frames = list(
                FrameEncoder(
                    source, symbol_size=256, block_capacity=8, redundancy=0.5
                ).frames()
            )
            first_block = [frame for frame in frames if frame.block_index == 0]
            remainder = [frame for frame in frames if frame.block_index != 0]

            receiver = BundleReceiver(output)
            for frame in first_block:
                receiver.accept(frame)
            receiver.close()

            resumed = BundleReceiver(output)
            try:
                self.assertIn(0, resumed.completed)
                for frame in remainder:
                    resumed.accept(frame)
                resumed.finalize()
            finally:
                resumed.close()
            self.assertEqual(output.read_bytes(), source.read_bytes())

    def test_receiver_rejects_declared_output_above_limit(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source.bin"
            source.write_bytes(os.urandom(1024))
            first = next(FrameEncoder(source, symbol_size=256).frames())
            receiver = BundleReceiver(root / "output.bin", max_output_bytes=100)
            try:
                with self.assertRaises(ProtocolError):
                    receiver.accept(first)
            finally:
                receiver.close()


if __name__ == "__main__":
    unittest.main()
