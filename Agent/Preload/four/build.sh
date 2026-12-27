#!/usr/bin/env bash
# Build each scheduler from its compatible pinned revision and record the resulting binary digests.
# Keep the Wisp-compatible Bpfland separate from LAVD and Rusty.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
root=$(realpath "$here/../../..")
cache=$(realpath -m "${SCX_SOURCE:-"$root/bench/preload/scx.git"}")
fixed=false
if [[ ${1:-} == --with-fixed ]]; then fixed=true; shift; fi
if (( $# > 1 )); then echo 'Usage: build.sh [--with-fixed] [output]' >&2; exit 2; fi
out=${1:-"$root/bench/preload/four"}
mkdir -p "$out"
out=$(realpath "$out")
work=$(mktemp -d "$out/source.XXXXXXXX")
trap 'rm -rf -- "$work"' EXIT
export GIT_CEILING_DIRECTORIES="$out"
unset SCX_GIT_SHA SCX_GIT_DIRTY
target=x86_64-unknown-linux-gnu
targets=$(realpath -m "${CARGO_TARGET_DIR:-"$out/target"}")
if [[ -n ${WISP_GUEST_SYSROOT:-} ]]; then
    export CARGO_TARGET_X86_64_UNKNOWN_LINUX_GNU_LINKER="$here/../guest-gcc"
fi
cp "$here/scx.rev" "$work/scx.rev"
while read -r -a group; do
    rev=${group[0]}
    names=("${group[@]:1}")
    repo=$cache
    if ! git -C "$repo" cat-file -e "$rev^{commit}" 2>/dev/null; then
        for repo in "${CARGO_HOME:-$HOME/.cargo}"/git/db/scx-*; do
            if git -C "$repo" cat-file -e "$rev^{commit}" 2>/dev/null; then break; fi
        done
        git -C "$repo" cat-file -e "$rev^{commit}" 2>/dev/null ||
            { echo "本地缺少 SCX 提交 $rev，请设置 SCX_SOURCE 指向完整仓库" >&2; exit 1; }
    fi
    echo "SCX $rev  ${names[*]}"
    # Both upstream snapshots call themselves 1.1.4. Never reuse generated
    # BPF skeletons or Cargo build-script outputs across these revisions.
    export CARGO_TARGET_DIR="$targets/$rev"
    src="$work/$rev"
    mkdir "$src"
    git -C "$repo" archive "$rev" | tar -xf - -C "$src"
    packages=()
    for name in "${names[@]}"; do
        packages+=(-p "scx_$name")
    done
    if "$fixed"; then
        # Use the same revisions and linker, without preloading patches.
        mkdir -p "$work/fixed"
        (cd "$src" && CARGO_TARGET_DIR="$targets/fixed/$rev" cargo build --locked --release \
            --target "$target" "${packages[@]}" -j "${WISP_BUILD_JOBS:-4}")
        for name in "${names[@]}"; do
            install -m 755 "$targets/fixed/$rev/$target/release/scx_$name" "$work/fixed/scx_$name"
        done
    fi
    for name in "${names[@]}"; do
        patch="$here/$name.patch"
        if [[ $name == lavd ]]; then patch="$here/../lavd.patch"; fi
        git -C "$src" apply "$patch"
        cp "$here/../wisp.rs" "$src/scheds/rust/scx_$name/src/"
    done
    (cd "$src" && cargo build --locked --release --target "$target" "${packages[@]}" -j "${WISP_BUILD_JOBS:-4}")
    for name in "${names[@]}"; do
        install -m 755 "$CARGO_TARGET_DIR/$target/release/scx_$name" "$work/scx_${name}_wisp"
    done
done < "$work/scx.rev"
(cd "$work" && sha256sum scx_{lavd,bpfland,rusty}_wisp > SHA256SUMS)
if "$fixed"; then
    (cd "$work/fixed" && sha256sum scx_{lavd,bpfland,rusty} > SHA256SUMS)
    mkdir -p "$out/fixed"
    mv "$work/fixed/"* "$out/fixed/"
fi
mv "$work"/scx_{lavd,bpfland,rusty}_wisp "$work/scx.rev" "$work/SHA256SUMS" "$out/"
