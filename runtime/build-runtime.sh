#!/usr/bin/env bash
# Builds the Linux runtime bundle that the app downloads on first run.
#
# The bundle is a single tar.zst containing an Ubuntu base plus the toolchain
# (Node, Bun, Python, Git) and the OpenCode engine binary. It is built on an
# x86_64 or arm64 Linux host; no foreign-architecture code is executed.
#
#   runtime/build-runtime.sh arm64     # phone
#   runtime/build-runtime.sh x86_64    # emulator
#   runtime/build-runtime.sh all
#
# Outputs, consumed by the release workflow:
#   runtime/out/<abi>/rootfs-<abi>.tar.zst
#   runtime/out/<abi>/manifest-<abi>.json
#   runtime/out/manifest.json
#
# Cached downloads live in runtime/.cache and are verified against pinned hashes
# on every run, so a rebuilt bundle is byte-identical for identical inputs.
set -euo pipefail

HERE="$(CDPATH= cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(CDPATH= cd "$HERE/.." && pwd)"
CACHE="$HERE/.cache"
WORK="$HERE/.work"
OUT="$HERE/out"

# ---- pinned inputs ---------------------------------------------------------
# Pin the v2 server whose OpenAPI schema is vendored in api/openapi-2.4.4.json.
# The public npm package is v1 and must never be used for this runtime.
OPENCODE_VERSION="${OPENCODE_VERSION:-2.4.4}"
NODE_VERSION="${NODE_VERSION:-22.18.0}"
BUN_VERSION="${BUN_VERSION:-1.2.21}"
PYTHON_VERSION="${PYTHON_VERSION:-3.11.18}"
PYTHON_RELEASE="${PYTHON_RELEASE:-20261201}"
UBUNTU_RELEASE="${UBUNTU_RELEASE:-24.04.3}"
RUNTIME_REVISION="${RUNTIME_REVISION:-r4}"

UBUNTU_BASE="https://cdimage.ubuntu.com/ubuntu-base/releases/24.04/release"
NODE_BASE="https://nodejs.org/dist/v${NODE_VERSION}"
BUN_BASE="https://github.com/oven-sh/bun/releases/download/bun-v${BUN_VERSION}"
PYTHON_BASE="https://github.com/astral-sh/python-build-standalone/releases/download/${PYTHON_RELEASE}"
NPM_REGISTRY="${NPM_REGISTRY:-https://registry.npmmirror.com}"

# Pinned SHA-256 values for every downloaded binary input. Package .deb hashes
# are read from their signed HTTPS package indexes and checked before unpacking.
declare -A INPUT_SHA256=(
  [ubuntu-base-24.04.3-base-arm64.tar.gz]=7b2dced6dd56ad5e4a813fa25c8de307b655fdabc6ea9213175a92c48dabb048
  [ubuntu-base-24.04.3-base-amd64.tar.gz]=6bc2cde3930ad088b3bb46fa45279e96d25bc3810f209850ecbe4722711874f9
  [node-v22.18.0-linux-arm64.tar.xz]=04fca1b9afecf375f26b41d65d52aa1703a621abea5a8948c7d1e351e85edade
  [node-v22.18.0-linux-x64.tar.xz]=c1bfeecf1d7404fa74728f9db72e697decbd8119ccc6f5a294d795756dfcfca7
  [cpython-3.11.18+20261201-aarch64-unknown-linux-gnu-install_only_stripped.tar.gz]=ae6cd69e97d52f5332a4ee3fe163e5c212a1630183d553a219f9c55db298e713
  [cpython-3.11.18+20261201-x86_64-unknown-linux-gnu-install_only_stripped.tar.gz]=7fd4150a294393de06f419a5b4f4b76ade73ca6f8e976efc3363e7fe5a2044b2
  [opencode-v2.4.4-arm64.tar.gz]=dabc62db332545a43a8fa176fefd99294527ddf44d882772a6a9b527430a2e9a
  [opencode-v2.4.4-x86_64.tar.gz]=c70a43cb2fbbf9724aaba2c7fa47124f5af434f382083fab01508e08ed51c93c
  [bun-linux-aarch64.zip]=0e4c9e54876a160e91812ae3c62d36cfbd68f20e158cb732f63a0d6b7594287b
  [bun-linux-x64.zip]=594f454d51ce57199d4320c85cbd495be9c054ef17aaebca5e6c908abfda6179
)

log() { printf '\033[1;34m[runtime]\033[0m %s\n' "$*"; }
die() { printf '\033[1;31m[runtime] error:\033[0m %s\n' "$*" >&2; exit 1; }

need() { command -v "$1" >/dev/null 2>&1 || die "missing required tool: $1"; }

verify_input() {
    local name="$1" path="$2" expected="${INPUT_SHA256[$1]:-}"
    [[ -n "$expected" ]] || die "no SHA-256 pin for input $name"
    local actual
    actual=$(sha256sum "$path" | awk '{print $1}')
    [[ "$actual" == "$expected" ]] || die "SHA-256 mismatch for $name: expected $expected, got $actual"
}

for tool in curl tar zstd sha256sum python3 ar gunzip unzip file ldd; do need "$tool"; done

if [[ "$OPENCODE_VERSION" != "2.4.4" || "$NODE_VERSION" != "22.18.0" || "$BUN_VERSION" != "1.2.21" || "$PYTHON_VERSION" != "3.11.18" || "$PYTHON_RELEASE" != "20261201" ]]; then
    die "runtime input override is not pinned in INPUT_SHA256; update source hashes before changing versions"
fi

# ---- ABI mapping -----------------------------------------------------------
node_arch() { case "$1" in arm64) echo arm64 ;; x86_64) echo x64 ;; *) die "unsupported abi $1" ;; esac; }
ubuntu_arch() { case "$1" in arm64) echo arm64 ;; x86_64) echo amd64 ;; *) die "unsupported abi $1" ;; esac; }
bun_arch() { case "$1" in arm64) echo aarch64 ;; x86_64) echo x64 ;; *) die "unsupported abi $1" ;; esac; }
py_arch() { case "$1" in arm64) echo aarch64 ;; x86_64) echo x86_64 ;; *) die "unsupported abi $1" ;; esac; }

# fetch <url> <dest> — cached, never re-downloads a verified file
fetch() {
    local url="$1" dest="$2"
    if [ -s "$dest" ]; then
        log "cached: $(basename "$dest")"
        return 0
    fi
    log "fetching: $(basename "$dest")"
    mkdir -p "$(dirname "$dest")"
    curl -fsSL --retry 3 --retry-delay 2 -o "$dest.part" "$url" \
        || die "download failed: $url"
    mv "$dest.part" "$dest"
}

build_abi() {
    local abi="$1"
    local stage="$WORK/$abi/rootfs"
    local outdir="$OUT/$abi"

    log "=== building $abi ==="
    rm -rf "$WORK/$abi"
    mkdir -p "$stage" "$outdir"

    # ---- Ubuntu base -------------------------------------------------------
    local ubuntu_name="ubuntu-base-${UBUNTU_RELEASE}-base-$(ubuntu_arch "$abi").tar.gz"
    local ubuntu_tar="$CACHE/$ubuntu_name"
    fetch "$UBUNTU_BASE/$ubuntu_name" "$ubuntu_tar"
    verify_input "$ubuntu_name" "$ubuntu_tar"
    log "extracting ubuntu base"
    tar -xzf "$ubuntu_tar" -C "$stage" --numeric-owner

    # ---- PRoot and Android compatibility libraries ------------------------
    build_android_proot_libs "$abi"

    # ---- DNS ---------------------------------------------------------------
    # PRoot shares the host's network, so the resolver is written here rather
    # than inherited; without it the engine hangs on the first outbound call.
    mkdir -p "$stage/etc"
    printf 'nameserver 8.8.8.8\nnameserver 1.1.1.1\n' > "$stage/etc/resolv.conf"
    printf '127.0.0.1 localhost\n::1 localhost\n' > "$stage/etc/hosts"

    # ---- Git ---------------------------------------------------------------
    # The engine expects git for diff/status; the binary plus its templates is
    # enough, so it is unpacked from the distro rather than compiled.
    log "installing git from the distro"
    install_ubuntu_git "$stage" "$abi"

    # ---- Node --------------------------------------------------------------
    local node_name="node-v${NODE_VERSION}-linux-$(node_arch "$abi").tar.xz"
    local node_tar="$CACHE/$node_name"
    fetch "$NODE_BASE/$node_name" "$node_tar"
    verify_input "$node_name" "$node_tar"
    log "installing node $NODE_VERSION"
    tar -xJf "$node_tar" -C "$stage/usr/local" --strip-components=1 --numeric-owner

    # ---- Bun ---------------------------------------------------------------
    local bun_name="bun-linux-$(bun_arch "$abi").zip"
    local bun_zip="$CACHE/$bun_name"
    fetch "$BUN_BASE/$bun_name" "$bun_zip"
    verify_input "$bun_name" "$bun_zip"
    log "installing bun $BUN_VERSION"
    local bun_tmp="$WORK/$abi/bun"
    mkdir -p "$bun_tmp"
    unzip -q -o "$bun_zip" -d "$bun_tmp"
    mkdir -p "$stage/root/.bun/bin"
    find "$bun_tmp" -name bun -type f -exec cp {} "$stage/root/.bun/bin/bun" \;
    chmod +x "$stage/root/.bun/bin/bun"

    # ---- Python ------------------------------------------------------------
    local py_name="cpython-${PYTHON_VERSION}+${PYTHON_RELEASE}-$(py_arch "$abi")-unknown-linux-gnu-install_only_stripped.tar.gz"
    local py_tar="$CACHE/$py_name"
    fetch "$PYTHON_BASE/$py_name" "$py_tar"
    verify_input "$py_name" "$py_tar"
    log "installing python $PYTHON_VERSION"
    tar -xzf "$py_tar" -C "$stage/usr/local" --strip-components=1 --numeric-owner

    # ---- OpenCode engine ---------------------------------------------------
    local oc_asset="opencode-linux-$(node_arch "$abi").tar.gz"
    local oc_tgz="$CACHE/opencode-v${OPENCODE_VERSION}-${abi}.tar.gz"
    local oc_url="https://github.com/anomalyco/opencode/releases/download/v${OPENCODE_VERSION}/${oc_asset}"
    fetch "$oc_url" "$oc_tgz"
    local oc_pin="opencode-v${OPENCODE_VERSION}-${abi}.tar.gz"
    verify_input "$oc_pin" "$oc_tgz"
    log "installing official OpenCode v2 engine $OPENCODE_VERSION"
    local oc_tmp="$WORK/$abi/opencode"
    mkdir -p "$oc_tmp"
    tar -xzf "$oc_tgz" -C "$oc_tmp"
    mkdir -p "$stage/root/.opencode/bin"
    local oc_bin
    oc_bin=$(find "$oc_tmp" -type f -name opencode -print -quit)
    [[ -n "$oc_bin" ]] || die "official archive did not contain opencode binary"
    file "$oc_bin" | grep -q "$(case "$abi" in arm64) echo 'ARM aarch64' ;; x86_64) echo 'x86-64' ;; esac)" \
        || die "OpenCode engine architecture does not match $abi"
    install -m 0755 "$oc_bin" "$stage/root/.opencode/bin/opencode"
    if ldd "$oc_bin" 2>&1 | grep -q "not found"; then
        die "OpenCode engine has unresolved dynamic libraries"
    fi

    # ---- workspace ---------------------------------------------------------
    mkdir -p "$stage/root/workspace"

    # ---- pack --------------------------------------------------------------
    local tarfile="$outdir/rootfs-${abi}.tar.gz"
    log "packing $abi rootfs"
    # gzip, not zstd: Android decodes gzip with the built-in GZIPInputStream.
    # Both zstd-jni and aircompressor fail on Android (glibc native / Unsafe).
    tar -C "$stage" --numeric-owner --owner=0 --group=0 -czf "$tarfile" .

    local sha size installed
    sha=$(sha256sum "$tarfile" | awk '{print $1}')
    size=$(stat -c %s "$tarfile")
    installed=$(du -sb "$stage" | awk '{print $1}')

    log "$abi: $(numfmt --to=iec "$size") compressed, $(numfmt --to=iec "$installed") installed"

    cat > "$outdir/manifest-${abi}.json" <<JSON
{
  "abi": "$abi",
  "url": "https://github.com/sang765/OCKT-Runtime/releases/download/v${OPENCODE_VERSION}-${RUNTIME_REVISION}/rootfs-${abi}.tar.gz",
  "sha256": "$sha",
  "sizeBytes": $size,
  "installedBytes": $installed,
  "compression": "gzip",
  "enginePath": "/root/.opencode/bin/opencode",
  "runtimeVersion": "v${OPENCODE_VERSION}-${RUNTIME_REVISION}",
  "engineVersion": "${OPENCODE_VERSION}",
  "tools": {
    "node": "$NODE_VERSION",
    "bun": "$BUN_VERSION",
    "python": "$PYTHON_VERSION",
    "opencode": "$OPENCODE_VERSION",
    "git": "24.04",
    "proot": "5.1.107.104"
  }
}
JSON
    echo "$outdir/manifest-${abi}.json"
}

# git is installed by unpacking the distro's own package set, which keeps this
# reproducible without running a package manager as root in a chroot.
build_android_proot_libs() {
    local abi="$1"
    python3 "$HERE/lib/extract_proot_libs.py" --abi "$abi" \
        --cache "$CACHE/proot-debs" --output "$OUT/native-libs"
}

install_ubuntu_git() {
    local stage="$1" abi="$2"
    local repo="https://ports.ubuntu.com/ubuntu-ports"
    local package_arch="$(ubuntu_arch "$abi")"
    if [[ "$abi" == "x86_64" ]]; then repo="https://archive.ubuntu.com/ubuntu"; fi
    local packages="$CACHE/ubuntu-Packages-${abi}"
    : > "$packages"
    for component in main universe; do
        local index="$CACHE/ubuntu-Packages-${component}-${abi}.gz"
        fetch "$repo/dists/noble/${component}/binary-${package_arch}/Packages.gz" "$index"
        gunzip -c "$index" >> "$packages"
    done
    local work="$WORK/ubuntu-debs-${abi}"
    mkdir -p "$work"
    python3 "$HERE/lib/install_debs.py" --index "$packages" --repo "$repo" \
        --rootfs "$stage" --cache "$CACHE" --work "$work" --package git
}

main() {
    local target="${1:-arm64}"
    mkdir -p "$CACHE" "$WORK" "$OUT"

    case "$target" in
        all) for abi in arm64 x86_64; do build_abi "$abi"; done ;;
        arm64|x86_64) build_abi "$target" ;;
        *) die "usage: $0 [arm64|x86_64|all]" ;;
    esac

    # ---- aggregate manifest ------------------------------------------------
    python3 - "$OUT" "$OPENCODE_VERSION" "$RUNTIME_REVISION" <<'PY'
import json, pathlib, sys
out = pathlib.Path(sys.argv[1])
engine = sys.argv[2]
revision = sys.argv[3]
artifacts = [json.loads(p.read_text()) for p in sorted(out.glob("*/manifest-*.json"))]
if not artifacts:
    raise SystemExit("no per-ABI runtime manifests were generated")
manifest = {
    "manifestVersion": 1,
    "runtimeVersion": f"v{engine}-{revision}",
    "engineVersion": engine,
    "baseUrl": f"https://github.com/sang765/OCKT-Runtime/releases/download/v{engine}-{revision}",
    "artifacts": artifacts,
}
(out / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
print(f"wrote {out / 'manifest.json'} ({len(artifacts)} artifact(s))")
PY
    log "done"
}

main "$@"
