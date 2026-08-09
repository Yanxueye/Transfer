import hashlib
import json
import tempfile
import unittest
import zipfile
from pathlib import Path

from project2one.bundle import pack_project, restore_bundle, verify_bundle
from project2one.errors import BundleError


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class BundleTests(unittest.TestCase):
    def _fixture(self, root: Path) -> Path:
        source = root / "demo-project"
        (source / "src").mkdir(parents=True)
        (source / "empty").mkdir()
        (source / "node_modules" / "ignored").mkdir(parents=True)
        (source / "src" / "main.py").write_text("print('你好')\n", encoding="utf-8")
        (source / "src" / "copy.py").write_text("print('你好')\n", encoding="utf-8")
        (source / "README.md").write_text("# Demo\n", encoding="utf-8")
        (source / "zero.bin").write_bytes(b"")
        (source / "node_modules" / "ignored" / "x.js").write_text("ignored")
        return source

    def test_pack_verify_restore_and_deduplicate(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = self._fixture(root)
            bundle = root / "demo.p2o"
            summary = pack_project(source, bundle)
            self.assertEqual(summary.files, 4)
            self.assertEqual(summary.unique_objects, 2)
            self.assertEqual(verify_bundle(bundle).snapshot_id, summary.snapshot_id)

            destination = root / "restored"
            restore_bundle(bundle, destination)
            self.assertEqual(
                (destination / "src" / "main.py").read_text(encoding="utf-8"),
                "print('你好')\n",
            )
            self.assertTrue((destination / "empty").is_dir())
            self.assertFalse((destination / "node_modules").exists())
            self.assertEqual((destination / "zero.bin").stat().st_size, 0)

    def test_bundle_is_deterministic(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = self._fixture(root)
            first = root / "first.p2o"
            second = root / "second.p2o"
            pack_project(source, first)
            pack_project(source, second)
            self.assertEqual(digest(first), digest(second))

    def test_restore_refuses_existing_destination(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = self._fixture(root)
            bundle = root / "demo.p2o"
            pack_project(source, bundle)
            destination = root / "existing"
            destination.mkdir()
            with self.assertRaises(BundleError):
                restore_bundle(bundle, destination)

    def test_manifest_path_traversal_is_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            bundle = Path(temporary) / "malicious.p2o"
            manifest = {
                "format": "project2one-bundle",
                "version": 1,
                "root_name": "malicious",
                "profile": "source",
                "chunk_size": 1024 * 1024,
                "entries": [{"path": "../escape", "type": "directory"}],
                "snapshot_id": "0" * 64,
            }
            with zipfile.ZipFile(bundle, "w") as archive:
                archive.writestr("manifest.json", json.dumps(manifest))
            with self.assertRaises(BundleError):
                verify_bundle(bundle)

    def test_output_inside_source_is_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            source = self._fixture(Path(temporary))
            with self.assertRaises(BundleError):
                pack_project(source, source / "self.p2o")

    def test_restore_size_limit_is_enforced(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = self._fixture(root)
            bundle = root / "demo.p2o"
            pack_project(source, bundle)
            with self.assertRaises(BundleError):
                restore_bundle(bundle, root / "limited", max_output_bytes=1)


if __name__ == "__main__":
    unittest.main()
