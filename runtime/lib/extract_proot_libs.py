#!/usr/bin/env python3
"""Extract pinned Termux Android PRoot ELF files into an APK jniLibs tree."""
from __future__ import annotations

import argparse
import hashlib
import io
import lzma
import os
import shutil
import subprocess
import sys
import tarfile
import urllib.request
import zipfile
from pathlib import Path

PINS = {
    "arm64": {
        "arch": "aarch64",
        "packages": {
            "proot": ("pool/main/p/proot/proot_5.1.107.104_aarch64.deb", "deecd14c8f2e05f2235d9edddc211ba288033091e10dbc06c0619a5af6f064db"),
            "libtalloc": ("pool/main/libt/libtalloc/libtalloc_2.5.0_aarch64.deb", "556591f43bb773ad8777e1a29522640866a55f95dab71914418b94a8c58ad5a7"),
            "libandroid-shmem": ("pool/main/liba/libandroid-shmem/libandroid-shmem_0.7_aarch64.deb", "0da3a24d558b93c92bcf8d611e0826a99ff96e396b148e6cdf33b47c47c57ff6"),
        },
    },
    "x86_64": {
        "arch": "x86_64",
        "packages": {
            "proot": ("pool/main/p/proot/proot_5.1.107.104_x86_64.deb", "4d921259207f8eb12e454771de21591427233a8a06cdd1352a33673d658d0eef"),
            "libtalloc": ("pool/main/libt/libtalloc/libtalloc_2.5.0_x86_64.deb", "b8c6d95f20075dc1f9ec6573575b2444e8d526e48e0d8d6d5cf4e071e6e06530"),
            "libandroid-shmem": ("pool/main/liba/libandroid-shmem/libandroid-shmem_0.7_x86_64.deb", "ffa9e4c87467b158b148d0ff92dda796aa038276c2075af3269cdcdb06f25797"),
        },
    },
}
BASE = "https://packages.termux.dev/apt/termux-main/"


def fetch(url: str, dest: Path) -> None:
    if dest.exists() and dest.stat().st_size:
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    request = urllib.request.Request(url, headers={"User-Agent": "OpenCode-Runtime-builder/1"})
    with urllib.request.urlopen(request, timeout=60) as response, dest.open("wb") as out:
        shutil.copyfileobj(response, out)


def deb_payload(deb: Path, work: Path) -> Path:
    subprocess.run(["ar", "x", str(deb)], cwd=work, check=True, stdout=subprocess.DEVNULL)
    candidates = list(work.glob("data.tar.*"))
    if len(candidates) != 1:
        raise RuntimeError(f"expected one data.tar in {deb.name}")
    return candidates[0]


def read_data_tar(payload: Path) -> tarfile.TarFile:
    if payload.suffix == ".xz":
        return tarfile.open(payload, mode="r:xz")
    if payload.suffix == ".gz":
        return tarfile.open(payload, mode="r:gz")
    if payload.suffix == ".zst":
        # Python's tarfile gained zstd support after the Python version used in CI;
        # delegate decompression to the zstd CLI and pipe its output.
        proc = subprocess.Popen(["zstd", "-dc", str(payload)], stdout=subprocess.PIPE)
        if proc.stdout is None:
            raise RuntimeError("could not start zstd")
        tar = tarfile.open(fileobj=proc.stdout, mode="r|")
        tar._oc_producer = proc  # keep producer reachable until extraction completes
        return tar
    raise RuntimeError(f"unsupported tar compression: {payload.name}")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--abi", choices=sorted(PINS), required=True)
    parser.add_argument("--cache", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()

    pin = PINS[args.abi]
    for name, (relative, expected_sha) in pin["packages"].items():
        deb = args.cache / Path(relative).name
        fetch(BASE + relative, deb)
        actual = hashlib.sha256(deb.read_bytes()).hexdigest()
        if actual != expected_sha:
            raise RuntimeError(f"SHA256 mismatch for {name}: expected {expected_sha}, got {actual}")
        work = args.cache / f"extract-{args.abi}-{name}"
        if work.exists():
            shutil.rmtree(work)

        work.mkdir(parents=True)
        payload = deb_payload(deb, work)
        target = args.output / args.abi
        target.mkdir(parents=True, exist_ok=True)
        tar = read_data_tar(payload)
        found = False
        for member in tar:
            path = Path(member.name)
            if member.isdir():
                continue
            basename = path.name
            if name == "proot" and path.as_posix().endswith("/usr/bin/proot"):
                output_name = "libproot.so"
            elif name == "proot" and path.as_posix().endswith("/usr/libexec/proot/loader"):
                output_name = "libproot-loader.so"
            elif name == "libtalloc" and basename == "libtalloc.so.2":
                output_name = "libtalloc.so"
            elif name == "libandroid-shmem" and basename == "libandroid-shmem.so":
                output_name = "libandroid-shmem.so"
            else:
                continue
            source = tar.extractfile(member)
            if source is None:
                continue
            data = source.read()
            output = target / output_name
            output.write_bytes(data)
            output.chmod(0o755)
            found = True
            print(f"{args.abi}: {name} -> {output_name} ({output.stat().st_size} bytes)")
        tar.close()
        producer = getattr(tar, "_oc_producer", None)
        if producer:
            producer.wait(check=True)
        if not found:
            raise RuntimeError(f"expected native payload not found in {name} package")
        shutil.rmtree(work)

    # Android's package manager only extracts files named *.so, so the versioned
    # SONAME cannot survive in an APK. Rewrite both DT_NEEDED (in proot) and
    # DT_SONAME (in libtalloc) to the unversioned name the APK can carry.
    target = args.output / args.abi
    for elf, old, new in (
        (target / "libproot.so", "libtalloc.so.2", "libtalloc.so"),
        (target / "libtalloc.so", "libtalloc.so.2", "libtalloc.so"),
    ):
        if elf.is_file():
            subprocess.run(
                [sys.executable, str(Path(__file__).with_name("patch_dynstr.py")), str(elf), old, new],
                check=True,
            )


if __name__ == "__main__":
    main()
