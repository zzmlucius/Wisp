#!/usr/bin/env bash
# Build pinned sources before runtime so compilation is never part of a live policy handoff.
# Build in an isolated export. Never replace the system scheduler.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
rev=c8ab7bd73b98702e6c49264c774e1b8d48a75886
prepare=false
if [[ ${1:-} == --prepare ]]; then
    prepare=true
    shift
fi
out=${1:-bench/preload}
mkdir -p "$out"
out=$(realpath "$out")
cache="$here/../../bench/preload/scx.git"
cargo_home=${CARGO_HOME:-$HOME/.cargo}
source_dir=${SCX_SOURCE:-}
if [[ -z "$source_dir" ]]; then
    # Cargo may prune the working copy independently of its bare object store.
    for repo in "$cache" "$cargo_home"/git/db/scx-* "$cargo_home"/git/checkouts/scx-*/* "$out/scx"; do
        if git -C "$repo" cat-file -e "$rev^{commit}" 2>/dev/null; then
            source_dir=$repo
            break
        fi
    done
fi
if [[ -n "$source_dir" ]]; then
    git -C "$source_dir" cat-file -e "$rev^{commit}" ||
        { echo "指定的 SCX 源码缺少固定提交 $rev" >&2; exit 1; }
    source_dir=$(realpath "$source_dir")
else
    echo "未找到本地 SCX 固定提交，尝试从上游取回 $rev" >&2
    source_dir=https://github.com/sched-ext/scx.git
fi
if ! git -C "$cache" cat-file -e "$rev^{commit}" 2>/dev/null; then
    echo "缓存 SCX 固定提交，来源 $source_dir"
    git init --quiet --bare "$cache"
    git -C "$cache" fetch --quiet --no-tags --depth=1 "$source_dir" "$rev:refs/heads/wisp-lavd"
fi
echo "使用本地 SCX 缓存 $rev"
src=$(mktemp -d "$out/source.XXXXXXXX")
trap 'rm -rf -- "$src"' EXIT
git -C "$cache" archive "$rev" | tar -xf - -C "$src"
cd "$src"
export GIT_CEILING_DIRECTORIES="$out"
unset SCX_GIT_SHA SCX_GIT_DIRTY
git apply "$here/lavd.patch"
grep -q 'wisp::wait' scheds/rust/scx_lavd/src/main.rs
cp "$here/wisp.rs" scheds/rust/scx_lavd/src/
target=x86_64-unknown-linux-gnu
if "$prepare"; then
    # Resolve the selected target before interactive authentication.
    cargo tree --locked --target "$target" -p scx_lavd >/dev/null
    echo 'SCX 源码、预加载补丁和构建依赖已就绪。'
    exit 0
fi
export CARGO_TARGET_DIR=${CARGO_TARGET_DIR:-"$out/target"}
if [[ -n ${WISP_GUEST_SYSROOT:-} ]]; then
    export CARGO_TARGET_X86_64_UNKNOWN_LINUX_GNU_LINKER="$here/guest-gcc"
fi
cargo build --locked --release --target "$target" -p scx_lavd -j "${WISP_BUILD_JOBS:-3}"
install -m 755 "$CARGO_TARGET_DIR/$target/release/scx_lavd" "$out/scx_lavd_wisp"
echo "$rev" > "$out/scx.rev"
