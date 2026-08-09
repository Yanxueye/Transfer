import os
import hashlib
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from project2one.bundle import pack_project, restore_bundle, verify_bundle
from project2one.video import decode_video, encode_video


@unittest.skipUnless(
    os.environ.get("P2O_RUN_VIDEO_TESTS") == "1",
    "set P2O_RUN_VIDEO_TESTS=1 to run the slower codec/QR integration test",
)
class VideoIntegrationTests(unittest.TestCase):
    def test_lossless_avi_round_trip(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "payload.bin"
            video = root / "payload.avi"
            output = root / "output.bin"
            source.write_bytes(os.urandom(2048))
            encode_video(
                source,
                video,
                symbol_size=256,
                block_capacity=8,
                redundancy=0.5,
                fps=5,
                width=720,
                height=720,
                qr_version=15,
                correction="M",
                codec="FFV1",
            )
            decode_video(video, output)
            self.assertEqual(output.read_bytes(), source.read_bytes())

    @unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg is required for MP4 smoke test")
    def test_default_mp4_round_trip(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "payload.bin"
            video = root / "payload.mp4"
            output = root / "output.bin"
            source.write_bytes(hashlib.shake_256(b"default-mp4-test").digest(777))
            encode_video(source, video)
            decode_video(video, output)
            self.assertEqual(output.read_bytes(), source.read_bytes())
            ffprobe = shutil.which("ffprobe")
            if ffprobe:
                probe = json.loads(
                    subprocess.check_output(
                        [
                            ffprobe,
                            "-v",
                            "error",
                            "-select_streams",
                            "v:0",
                            "-show_entries",
                            "stream=codec_name,profile,pix_fmt,codec_tag_string",
                            "-of",
                            "json",
                            str(video),
                        ],
                        text=True,
                    )
                )["streams"][0]
                self.assertEqual(probe["codec_name"], "h264")
                self.assertEqual(probe["profile"], "High")
                self.assertEqual(probe["pix_fmt"], "yuv420p")
                self.assertEqual(probe["codec_tag_string"], "avc1")

    @unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg is required for MP4 pipeline test")
    def test_project_to_video_to_restored_project(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "project"
            source.mkdir()
            (source / "hello.txt").write_text("二维码视频往返\n", encoding="utf-8")
            bundle = root / "project.p2o"
            video = root / "project.mp4"
            recovered_bundle = root / "recovered.p2o"
            restored = root / "restored"

            pack_project(source, bundle)
            encode_video(bundle, video)
            decode_video(video, recovered_bundle)
            verify_bundle(recovered_bundle)
            restore_bundle(recovered_bundle, restored)
            self.assertEqual(
                (restored / "hello.txt").read_text(encoding="utf-8"),
                "二维码视频往返\n",
            )


if __name__ == "__main__":
    unittest.main()
