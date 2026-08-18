import hashlib
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from repobeam.core import (
    assemble_received,
    inspect_repository,
    prepare_bundle,
    restore_bundle,
    verify_bundle,
)
from repobeam.errors import GitError, SessionError


def git(repository: Path, *arguments: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repository), *arguments],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    return result.stdout.strip()


def make_repository(root: Path) -> Path:
    repository = root / "source"
    repository.mkdir()
    git(repository, "init", "--quiet", "--initial-branch=main")
    git(repository, "config", "user.name", "RepoBeam Test")
    git(repository, "config", "user.email", "test@repobeam.invalid")
    (repository / "README.md").write_text("# repository\n", encoding="utf-8")
    git(repository, "add", "README.md")
    git(repository, "commit", "--quiet", "-m", "initial")
    return repository


class RepositoryTests(unittest.TestCase):
    def test_clean_bundle_verify_and_restore(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            repository = make_repository(root)
            bundle = root / "repository.bundle"
            restored = root / "restored"
            prepared = prepare_bundle(repository, bundle)
            self.assertTrue(prepared.verified)
            self.assertFalse(prepared.snapshot)
            verified = verify_bundle(bundle)
            self.assertIn("refs/heads/main", verified.heads)
            recovered = restore_bundle(bundle, restored)
            self.assertTrue(recovered.fsck)
            self.assertEqual((restored / "README.md").read_text(), "# repository\n")

    def test_dirty_repository_requires_snapshot(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            repository = make_repository(root)
            (repository / "README.md").write_text("changed\n", encoding="utf-8")
            (repository / "new.py").write_text("print('new')\n", encoding="utf-8")
            with self.assertRaises(GitError):
                prepare_bundle(repository, root / "refused.bundle")

    def test_snapshot_includes_dirty_content_without_changing_index_or_head(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            repository = make_repository(root)
            original_head = git(repository, "rev-parse", "HEAD")
            original_status = git(repository, "status", "--porcelain=v1", "--untracked-files=all")
            (repository / "README.md").write_text("working tree\n", encoding="utf-8")
            (repository / "new.py").write_text("print('snapshot')\n", encoding="utf-8")
            changed_status = git(repository, "status", "--porcelain=v1", "--untracked-files=all")
            bundle = root / "snapshot.bundle"
            restored = root / "snapshot-restored"
            prepared = prepare_bundle(repository, bundle, snapshot=True)
            self.assertTrue(prepared.snapshot)
            self.assertTrue(prepared.snapshot_branch.startswith("repobeam-snapshot-"))
            self.assertEqual(git(repository, "rev-parse", "HEAD"), original_head)
            self.assertEqual(
                git(repository, "status", "--porcelain=v1", "--untracked-files=all"),
                changed_status,
            )
            self.assertNotEqual(original_status, changed_status)
            restore_bundle(bundle, restored)
            self.assertEqual((restored / "README.md").read_text(), "working tree\n")
            self.assertEqual((restored / "new.py").read_text(), "print('snapshot')\n")

    def test_lfs_and_submodule_preflight(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            repository = make_repository(root)
            (repository / ".gitattributes").write_text("*.bin filter=lfs diff=lfs\n")
            git(repository, "add", ".gitattributes")
            git(repository, "commit", "--quiet", "-m", "lfs attributes")
            info = inspect_repository(repository)
            self.assertTrue(info.lfs_configured)
            with self.assertRaises(GitError):
                prepare_bundle(repository, root / "lfs.bundle")

    def test_snapshot_cleanup_failure_is_reported_and_ref_remains_visible(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            repository = make_repository(root)
            (repository / "new.py").write_text("print('snapshot')\n", encoding="utf-8")
            import repobeam.core as core

            original_git = core._git

            def fail_delete(repo, *arguments, **kwargs):
                if len(arguments) >= 2 and arguments[0:2] == ("update-ref", "-d"):
                    raise GitError("simulated ref cleanup failure")
                return original_git(repo, *arguments, **kwargs)

            with mock.patch("repobeam.core._git", side_effect=fail_delete):
                with self.assertRaisesRegex(GitError, "cleanup failure"):
                    prepare_bundle(repository, root / "snapshot.bundle", snapshot=True)
            refs = git(repository, "for-each-ref", "--format=%(refname)", "refs/heads")
            self.assertIn("refs/heads/repobeam-snapshot-", refs)


class AssembleTests(unittest.TestCase):
    def _session(self, root: Path, content: bytes, chunk_size: int = 97):
        received = root / "received"
        received.mkdir()
        chunks = []
        for index, start in enumerate(range(0, len(content), chunk_size)):
            data = content[start : start + chunk_size]
            path = received / f"renamed-{index}.bin"
            path.write_bytes(data)
            chunks.append(
                {
                    "index": index,
                    "size": len(data),
                    "sha256": hashlib.sha256(data).hexdigest(),
                }
            )
        manifest = {
            "version": 1,
            "tool": "cimbar-bigfile",
            "filename": "repository.bundle",
            "total_size": len(content),
            "sha256": hashlib.sha256(content).hexdigest(),
            "chunk_size": chunk_size,
            "chunk_count": len(chunks),
            "encode_id_base": 1000,
            "chunks": chunks,
        }
        (received / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        return received, chunks

    def test_assemble_by_size_and_hash_not_filename(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            content = os.urandom(4097)
            received, _chunks = self._session(root, content)
            output = root / "output.bundle"
            result = assemble_received(received, output)
            self.assertEqual(result.total_size, len(content))
            self.assertEqual(output.read_bytes(), content)

    def test_missing_chunk_is_reported_without_partial_output(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            received, chunks = self._session(root, os.urandom(1024))
            target_hash = chunks[2]["sha256"]
            for path in received.glob("*.bin"):
                if hashlib.sha256(path.read_bytes()).hexdigest() == target_hash:
                    path.unlink()
                    break
            output = root / "output.bundle"
            with self.assertRaisesRegex(SessionError, r"missing or corrupt chunks: 2"):
                assemble_received(received, output)
            self.assertFalse(output.exists())

    def test_unsafe_manifest_filename_is_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            received, _chunks = self._session(root, b"payload")
            manifest_path = received / "manifest.json"
            manifest = json.loads(manifest_path.read_text())
            manifest["filename"] = "../escape.bundle"
            manifest_path.write_text(json.dumps(manifest))
            with self.assertRaisesRegex(SessionError, "unsafe"):
                assemble_received(received, root / "output.bundle")


if __name__ == "__main__":
    unittest.main()
