# RepoBeam

RepoBeam transfers a Git repository without a network connection or removable
storage. The sender displays an endless fountain-coded color stream; an Android
phone receives it through its camera and saves verified chunks to internal
storage. The result is a standard Git bundle, not a RepoBeam-specific archive.

```text
Git repository -> Git bundle -> libcimbar/Wirehair screen stream
               <- git clone  <- CFC camera receiver + verified reassembly
```

## What the MVP includes

- Git repository preflight, including dirty files, submodules, and Git LFS;
- self-contained `git bundle` creation and verification;
- optional working-tree snapshot without changing the current branch or index;
- an embedded, offline cimbar-bigfile sender (`Mode B`);
- compatibility with the CameraFileCopy/CFC Android receiver;
- content-addressed reassembly of received chunks with per-chunk and full-file
  SHA-256 validation;
- verified `git clone` and `git fsck --full` recovery;
- interruption at chunk boundaries: completed chunks stay on the phone and only
  missing chunks need to be replayed.

The optical sender is cimbar-bigfile/libcimbar rather than a new untested camera
codec. Its stream uses a high-density color/icon matrix, Reed-Solomon correction,
Wirehair fountain coding, and zstd. Third-party notices and licenses are bundled
under `repobeam/assets/`.

## Install

```powershell
python -m pip install -e .
repobeam doctor
```

Without installation, replace `repobeam` with `python -m repobeam`.

The phone receiver is
[CameraFileCopy/CFC](https://github.com/sz3/cfc/releases). Install its APK before
entering an air-gapped environment. RepoBeam does not redistribute the Android
application.

## 1. Inspect the repository

```powershell
repobeam inspect D:\code\my-project
```

RepoBeam refuses ordinary preparation when staged, unstaged, or untracked files
exist. This prevents an apparently successful transfer that silently omits the
developer's current work.

Git LFS is refused by default because a bundle contains LFS pointer files, not
the referenced LFS objects. Submodules are also refused because a superproject
bundle contains only their commit IDs. Materialize these dependencies or transfer
each repository independently.

## 2. Create a standard Git bundle

For a clean repository:

```powershell
repobeam prepare D:\code\my-project D:\transfer\my-project.bundle
```

To include the current tracked and untracked, non-ignored working tree without
creating a commit on the current branch:

```powershell
repobeam prepare D:\code\my-project D:\transfer\my-project.bundle --snapshot
```

Snapshot mode uses a temporary index, creates a temporary
`repobeam-snapshot-*` branch in the bundle, and deletes the source ref after the
bundle is verified. It does not change `HEAD`, the real index, or working files.
Ignored files remain excluded.

Verify at any time:

```powershell
repobeam verify D:\transfer\my-project.bundle
```

## 3. Send through the screen

```powershell
repobeam send D:\transfer\my-project.bundle
```

The command verifies the bundle and opens the embedded offline sender. In the
page:

1. select `my-project.bundle`;
2. use the `Balanced` preset (`Mode B`, 15 FPS, 2.0x redundancy);
3. leave chunk size at 10 MB;
4. start transmission and enter full-screen mode;
5. lock the manifest, then each data chunk in order;
6. after CFC saves a chunk, choose “saved / next chunk”.

For a handheld phone or difficult lighting, use `Conservative` (12 FPS, 3.0x).
With a rigid phone stand and a successful 10 MB test, try `Aggressive` (18 FPS,
1.5x).

Phone setup:

- use the rear main camera in landscape orientation;
- keep the camera square to the display and fill the guide frame;
- use a stand; do not hand-hold a 30-minute transfer;
- use a 60 Hz display, high brightness, and good ambient light;
- avoid glare, digital zoom, battery saving, and screen sleep;
- save the manifest and every part in one new phone directory.

The typical sustainable camera goodput is about 85-106 KiB/s. A 200 MiB bundle
therefore takes roughly 33-45 minutes, plus save-dialog and focus overhead.

## 4. Reassemble what CFC saved

Move the received files into any readable directory on the destination system.
Open the bundled offline reassembler and select all files:

```powershell
repobeam receiver
```

Or use the stricter CLI reassembler:

```powershell
repobeam assemble D:\received D:\received\my-project.bundle
```

The CLI identifies parts by expected size and SHA-256 rather than trusting their
names. It reports missing/corrupt chunk indexes and never publishes a partial
bundle. The final output is atomically released only after the complete bundle
SHA-256 matches the manifest.

## 5. Restore the repository

```powershell
repobeam restore D:\received\my-project.bundle D:\code\restored-project
```

This performs bundle verification, clones the bundle, and runs `git fsck --full`.
For a snapshot bundle, RepoBeam checks out the embedded snapshot branch so the
uncommitted files appear in the restored working tree.

## Security and limits

- Optical transfer is not confidential. Anyone with a camera can capture it.
- The MVP supports Android through CFC. There is no bundled iOS receiver.
- Git LFS payloads and submodule repositories are not embedded automatically.
- A 10 MB camera trial is required before a long transfer; real performance is
  device- and lighting-dependent.
- RepoBeam currently sends full bundles. Git-native incremental bundles are a
  planned extension, not an advertised MVP capability.

