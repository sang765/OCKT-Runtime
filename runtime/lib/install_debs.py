#!/usr/bin/env python3
"""Download and unpack an Ubuntu package and its runtime dependencies.

This never executes target-architecture binaries, so an amd64 CI runner can
assemble an arm64 rootfs. Every .deb is checked against SHA-256 from the fetched
Ubuntu package index before its data archive is unpacked.
"""
from __future__ import annotations

import argparse
import bz2
import gzip
import lzma
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from collections import deque
from pathlib import Path


DEPENDENCY_SPLIT = re.compile(r",\s*(?![^()]*\))")
ALT_SPLIT = re.compile(r"\s*\|\s*")
VERSION_CONSTRAINT = re.compile(r"\s*\([^)]*\)")
ARCH_QUALIFIER = re.compile(r":(?:any|native|amd64|arm64|i386)$")


def parse_paragraphs(text: str) -> dict[str, dict[str, str]]:
    out: dict[str, dict[str, str]] = {}
    for paragraph in re.split(r"\n\s*\n", text):
        fields: dict[str, str] = {}
        key = None
        for line in paragraph.splitlines():
            if line.startswith((" ", "\t")) and key:
                fields[key] += " " + line.strip()
                continue
            if ":" not in line:
                continue
            key, value = line.split(":", 1)
            fields[key] = value.strip()
        name = fields.get("Package")
        if name:
            out[name] = fields
    return out


def read_index(path: Path) -> str:
    data = path.read_bytes()
    if path.suffix == ".gz":
        return gzip.decompress(data).decode("utf-8", "replace")
    if path.suffix == ".xz":
        return lzma.decompress(data).decode("utf-8", "replace")
    if path.suffix == ".bz2":
        return bz2.decompress(data).decode("utf-8", "replace")
    return data.decode("utf-8", "replace")


def installed_packages(rootfs: Path) -> set[str]:
    status = rootfs / "var/lib/dpkg/status"
    if not status.exists():
        return set()
    packages = set()
    for fields in parse_paragraphs(status.read_text(errors="replace")).values():
        if fields.get("Status", "").endswith(" installed"):
            packages.add(fields["Package"])
    return packages


def dependencies(record: dict[str, str]) -> list[list[str]]:
    raw = record.get("Pre-Depends", "") + "," + record.get("Depends", "")
    out = []
    for group in DEPENDENCY_SPLIT.split(raw):
        alternatives = []
        for item in ALT_SPLIT.split(group.strip()):
            candidate = item.strip().split()[0] if item.strip() else ""
            candidate = VERSION_CONSTRAINT.sub("", candidate)
            candidate = ARCH_QUALIFIER.sub("", candidate)
            candidate = candidate.strip()
            if candidate:
                alternatives.append(candidate)
        if alternatives:
            out.append(alternatives)
    return out


def fetch(url: str, dest: Path) -> None:
    if dest.exists() and dest.stat().st_size:
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    req = urllib.request.Request(url, headers={"User-Agent": "OpenCode-Runtime-builder/1"})
    tmp = dest.with_suffix(dest.suffix + ".part")
    try:
        with urllib.request.urlopen(req, timeout=60) as response, tmp.open("wb") as out:
            shutil.copyfileobj(response, out, length=1024 * 1024)
    except (OSError, urllib.error.URLError) as exc:
        tmp.unlink(missing_ok=True)
        raise RuntimeError(f"download failed: {url}: {exc}") from exc
    tmp.replace(dest)


def unpack_deb(deb: Path, destination: Path, work: Path) -> None:
    unpack_dir = work / (deb.name + ".unpack")
    if unpack_dir.exists():
        shutil.rmtree(unpack_dir)
    unpack_dir.mkdir(parents=True)
    subprocess.run(["ar", "x", str(deb)], cwd=unpack_dir, check=True, stdout=subprocess.DEVNULL)
    payload = next(unpack_dir.glob("data.tar.*"), None)
    if payload is None:
        raise RuntimeError(f"no data.tar payload in {deb.name}")
    if payload.name.endswith(".xz"):
        flags = ["-xJf"]
    elif payload.name.endswith(".zst"):
        flags = ["--zstd", "-xf"]
    elif payload.name.endswith(".gz"):
        flags = ["-xzf"]
    else:
        raise RuntimeError(f"unsupported payload compression in {deb.name}")
    subprocess.run(["tar", *flags, str(payload), "-C", str(destination), "--numeric-owner"], check=True)
    shutil.rmtree(unpack_dir)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--index", required=True, type=Path)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--rootfs", required=True, type=Path)
    parser.add_argument("--cache", required=True, type=Path)
    parser.add_argument("--work", required=True, type=Path)
    parser.add_argument("--package", action="append", default=[])
    args = parser.parse_args()

    records = parse_paragraphs(read_index(args.index))
    installed = installed_packages(args.rootfs)
    wanted = deque(args.package)
    queued = set(args.package)
    selected: list[dict[str, str]] = []

    while wanted:
        name = wanted.popleft()
        if name in installed:
            continue
        record = records.get(name)
        if not record:
            raise RuntimeError(f"package not found in index: {name}")
        selected.append(record)
        for alternatives in dependencies(record):
            if any(option in installed for option in alternatives):
                continue
            candidate = next((option for option in alternatives if option in records), None)
            if candidate is None:
                # Virtual packages can be satisfied by Provides.
                providers = [
                    pkg for pkg, info in records.items()
                    if any(provided.split(" ")[0] in alternatives for provided in info.get("Provides", "").split(", "))
                ]
                candidate = providers[0] if providers else None
            if candidate and candidate not in installed and candidate not in queued:
                wanted.append(candidate)
                queued.add(candidate)

    for record in selected:
        package = record["Package"]
        filename = record.get("Filename")
        expected = record.get("SHA256")
        if not filename or not expected:
            raise RuntimeError(f"package index lacks filename/SHA256: {package}")
        deb = args.cache / Path(filename).name
        fetch(args.repo.rstrip("/") + "/" + filename, deb)
        import hashlib
        digest = hashlib.sha256(deb.read_bytes()).hexdigest()
        if digest.lower() != expected.lower():
            deb.unlink(missing_ok=True)
            raise RuntimeError(f"SHA256 mismatch for {package}: expected {expected}, got {digest}")
        unpack_deb(deb, args.rootfs, args.work)
        print(f"unpacked {package}={record.get('Version', '?')}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"install_debs: {exc}", file=sys.stderr)
        raise SystemExit(1)
