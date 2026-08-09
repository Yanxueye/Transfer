import os
import unittest

from project2one.errors import ProtocolError
from project2one.protocol import TransportFrame, base45_decode, base45_encode


class Base45Tests(unittest.TestCase):
    def test_round_trip_various_lengths(self):
        for size in range(0, 128):
            data = os.urandom(size)
            self.assertEqual(base45_decode(base45_encode(data)), data)

    def test_invalid_character_is_rejected(self):
        with self.assertRaises(ProtocolError):
            base45_decode("abc")


class FrameTests(unittest.TestCase):
    def test_binary_and_text_round_trip(self):
        frame = TransportFrame(
            bundle_hash=bytes(range(32)),
            total_size=123456,
            block_index=2,
            block_count=9,
            block_capacity=32,
            source_count=17,
            symbol_size=256,
            symbol_id=41,
            coefficients=0x12345,
            payload=os.urandom(256),
        )
        self.assertEqual(TransportFrame.from_bytes(frame.to_bytes()), frame)
        self.assertEqual(TransportFrame.from_text(frame.to_text()), frame)

    def test_corruption_is_rejected(self):
        frame = TransportFrame(
            bundle_hash=b"a" * 32,
            total_size=100,
            block_index=0,
            block_count=1,
            block_capacity=1,
            source_count=1,
            symbol_size=100,
            symbol_id=0,
            coefficients=1,
            payload=b"x" * 100,
        )
        encoded = bytearray(frame.to_bytes())
        encoded[-1] ^= 1
        with self.assertRaises(ProtocolError):
            TransportFrame.from_bytes(bytes(encoded))


if __name__ == "__main__":
    unittest.main()

