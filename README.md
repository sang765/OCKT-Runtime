# OpenCode Runtime Assets

Public, checksum-verified Linux runtime bundles for [OpenCode for Android](https://github.com/sang765/OpenCode-Kotlin).

This repository contains release assets only: Ubuntu-based root filesystems with OpenCode v2, PRoot, Git, Bun, Node.js, and Python. The Android app downloads the matching ABI bundle and verifies its SHA-256 before extraction.

## Releases

A checked-in manifest schema template lives in `manifest.template.json`; only the generated release `manifest.json` contains downloadable ABI artifacts.

Each immutable release tag is the upstream OpenCode v2 version plus a runtime revision, for example `v2.4.4-r1`. Assets:

- `rootfs-arm64.tar.zst`
- `rootfs-x86_64.tar.zst` (emulator/testing)
- `manifest.json`

The manifest is the app-facing contract. Do not edit a published release or replace assets in-place. Publish a new runtime revision/tag if bundle contents change.

## Verification

The app checks each rootfs archive's SHA-256 before extraction. The manifest is served from the immutable release asset so its checksums and URLs travel with the bundle. `android-native-libs.zip.sha256` pins the Android PRoot support libraries.

## v2.4.4-r1 inputs

- OpenCode server: official upstream v2.4.4 Linux arm64/x64 release archives, checked against GitHub release SHA-256 digests.
- Ubuntu Base: 24.04.3 arm64/amd64, checked against the official SHA256SUMS file.
- Node.js: 22.18.0 arm64/x64, checked against Node's SHASUMS256.txt.
- Bun: 1.2.21 aarch64/x64, checked against GitHub release digests.
- Python: 3.11.18 standalone, checked against GitHub release digests.
- PRoot Android binaries: Termux packages proot 5.1.107.104, libtalloc 2.5.0, libandroid-shmem 0.7, each checked against the package-index SHA-256.
- Git: unpacked with recursive runtime dependencies from Ubuntu 24.04 package metadata, verifying every Debian package hash before extraction.

The builder streams downloads, never runs target-architecture code on the runner, and emits both arm64 and x86_64 bundles from an x86_64 GitHub runner.

This repository contains no source code, credentials, signing keys, or user data.
