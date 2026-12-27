#!/usr/bin/env bash
# Fedora entry. Only the isolated openEuler guest runs workloads or loads BPF.
set -euo pipefail
cd "$(dirname "$0")/.."
study=compare
candidate=TestData/models/night1.wXmuQLQn/dual-rc1-rq
freeze=
allow=false
preview=false
vote=
selected=
for arg in "$@"; do
    case "$arg" in
        --candidate=?*) candidate=${arg#*=} ;;
        --smoke|--blind|--overnight)
            [[ -z $selected ]] || { echo '只能选择一种测试模式' >&2; exit 2; }
            study=${arg#--}
            selected=$study ;;
        --freeze=?*) freeze=${arg#*=} ;;
        --vote) if [[ $vote != --rq ]]; then vote=--vote; fi ;;
        --rq) vote=--rq ;;
        --allow-switch) allow=true ;;
        --preview) preview=true ;;
        *) echo "未知选项 $arg" >&2; exit 2 ;;
    esac
done
python3 -S -m Tests.preload.preload_study "$study" ${vote:+"$vote"} --preview "$candidate"
if "$preview"; then exit 0; fi
if ! "$allow" || [[ ! -t 0 || ! -t 1 ]]; then
    echo '请在 Fedora 桌面终端中显式指定 --allow-switch，或仅使用 --preview。' >&2
    exit 2
fi
if [[ $study == blind && -z $freeze || $study != blind && -n $freeze ]]; then
    echo '只有盲测需要 --freeze=已完成三轮同协议对照的本地归档目录' >&2
    exit 2
fi
probe=$(python3 -S -m Tests.calibration.transition_probe)
[[ -n "$probe" ]] || { echo '请先在宿主准备固定版本的 schbench.c' >&2; exit 2; }
cache=$PWD/bench/preload
mkdir -p "$cache" TestData/overnight
if [[ -z $freeze ]]; then
    echo '先在 Fedora 核验 SCX 源码、补丁和依赖，尚未连接来宾。'
    bash Agent/Preload/build.sh --prepare "$cache"
fi
tmp=$(mktemp -d /tmp/wisp-preload.XXXXXXXX)
guest=${WISP_GUEST:-root@192.168.122.220}
ssh_args=(-o ServerAliveInterval=30 -o ServerAliveCountMax=6 -S "$tmp/ssh")
cleanup() {
    ssh -o BatchMode=yes -S "$tmp/ssh" -O exit -- "$guest" &>/dev/null || true
    rm -rf -- "$tmp"
}
trap cleanup EXIT
python3 -S - "$candidate" "$tmp" "$freeze" "$cache" "$vote" <<'PY'
from pathlib import Path
import sys
from Tests.preload.preload_study import binding, plan, contract, EXTRA
candidate, tmp, freeze, cache, vote = sys.argv[1:]
key = plan.identity(binding(Path(candidate), vote=vote=='--vote', rq=vote=='--rq'))
Path(tmp, 'execution.id').write_text(key)
files = set(contract.sources()) | set(EXTRA) | {str(contract.CONFIG)}
Path(tmp, 'files').write_text(''.join(f+'\n' for f in sorted(files)))
if freeze:
    old = plan.read(Path(freeze)/'preload.json')
    if old['study'] != 'compare' or not old['evidence_complete'] or key != old['execution_id']:
        raise SystemExit('需要同一份执行协议且证据完整的三轮对照，请核对 --rq、--vote 和归档')
    if vote == '--rq':
        from Tests.preload.runnable_study import verify_freeze
        verify_freeze(Path(freeze), old)
    from hashlib import sha256
    binary = Path(cache)/old['binary_sha256']/'scx_lavd_wisp'
    if sha256(binary.read_bytes()).hexdigest() != old['binary_sha256']:
        raise SystemExit('冻结制品摘要不同')
    Path(tmp, 'frozen').write_text(str(binary))
PY
echo '启动认证 1/2，按 SSH 提示输入来宾 root 密码。'
ssh -MNf -o ControlPersist=15h "${ssh_args[@]}" -- "$guest"
ssh_args+=(-o BatchMode=yes)
setup=$(
    tar -cf - -T "$tmp/files" "$probe" -C "$tmp" execution.id -C "$(realpath "$candidate")" \
        protocol.json policy/policy.json policy/model/{model,model_metadata,feature_schema}.json |
    ssh -T "${ssh_args[@]}" -- "$guest" '
        set -eu
        test "$(uname -r)" = 6.18.66-wisp618
        grep -Fq "openEuler 24.03 (LTS-SP3)" /etc/os-release
        cd /opt/Wisp
        schbench=/opt/Wisp/Tests/Bench/Schbench/bench
        if ! test -x "$schbench/build/schbench"; then schbench=/opt/Wisp/Bench/Schbench/bench; fi
        test -x "$schbench/build/schbench"
        command -v gcc >/dev/null
        command -v make >/dev/null
        runuser -u wisp -- mkdir -p bench/overnight
        work=$(runuser -u wisp -- mktemp -d /opt/Wisp/bench/overnight/showcase.XXXXXXXX)
        runuser -u wisp -- tar -xf - -C "$work"
        cd "$work"
        runuser -u wisp -- mkdir -p Tests/Bench/Schbench/bench
        runuser -u wisp -- ln -sT "$schbench/build" Tests/Bench/Schbench/bench/build
        test -f Agent/Collector/Makefile
        runuser -u wisp -- cp docs/openeuler-sp3-wisp618/mixtest.vm.json Tests/Bench/Mixbench/
        echo "$work $(date -u +%FT%T.%NZ)"
    '
)
[[ $setup =~ ^(/opt/Wisp/bench/overnight/showcase\.[a-zA-Z0-9]{8})\ ([0-9T:.-]+Z)$ ]] ||
    { echo "未收到有效来宾目录 $setup" >&2; exit 1; }
work=${BASH_REMATCH[1]}
guest_time=${BASH_REMATCH[2]}
run=${work##*/}
local_dir=TestData/overnight/$run
echo "手动取回命令 python3 Tests/after_night1.py fetch $run" | tee "$local_dir.txt"

build_and_ship() {
    if [[ -s $tmp/frozen ]]; then
        binary=$(cat "$tmp/frozen")
    else
        export WISP_GUEST_SYSROOT="$tmp/sysroot"
        mkdir -p "$WISP_GUEST_SYSROOT/usr/lib64"
        ln -s usr/lib64 "$WISP_GUEST_SYSROOT/lib64"
        ssh -n "${ssh_args[@]}" -- "$guest" 'tar -C /usr/lib64 -chf - -- libc.so libc.so.6 \
            libc_nonshared.a libm.so libm.so.6 libmvec.so.1 ld-linux-x86-64.so.2 Scrt1.o crti.o crtn.o \
            libgcc_s.so.1 libelf.so libelf.so.1 libz.so libz.so.1 libzstd.so.1 liblzma.so.5 libbz2.so.1' |
            tar -xf - -C "$WISP_GUEST_SYSROOT/usr/lib64"
        # Reuse Cargo dependencies only across identical guest link libraries.
        abi=$(cd "$WISP_GUEST_SYSROOT/usr/lib64" && sha256sum -- * | sha256sum | cut -d' ' -f1)
        CARGO_NET_OFFLINE=true CARGO_TARGET_DIR="$cache/targets/$abi" \
            bash Agent/Preload/build.sh "$cache/$run"
        binary="$cache/$run/scx_lavd_wisp"
    fi
    sum=$(sha256sum "$binary" | cut -d' ' -f1)
    if [[ ! -e $cache/$sum/scx_lavd_wisp ]]; then
        install -D -m 755 "$binary" "$cache/$sum/scx_lavd_wisp"
    fi
    # Deliver the binary last. A partial upload never becomes executable.
    ssh -T "${ssh_args[@]}" -- "$guest" "set -eu; cd '$work'
        runuser -u wisp -- sh -ec 'cat > lavd.tmp
            chmod 755 lavd.tmp
            echo $sum > binary.sha256
            mv lavd.tmp scx_lavd_wisp'" < "$binary"
}
# Compile while the guest refreshes the initial sudo ticket, so there is no
# delayed password prompt after the Rust build.
(
    trap 'ssh -n "${ssh_args[@]}" -- "$guest" "runuser -u wisp -- touch $work/build.failed"' ERR
    set -E
    build_and_ship
) > "$local_dir.build.log" 2>&1 &
build_pid=$!
echo "启动认证 2/2，按 sudo 提示输入来宾 wisp 密码。构建日志 $local_dir.build.log"
status=0
python3 Tests/host_capacity.py --guest-time "$guest_time" "$local_dir.host.jsonl" \
    systemd-inhibit --no-ask-password --what=idle:sleep --mode=block --who=Wisp --why='Wisp preload' -- \
    gnome-session-inhibit --inhibit=idle --inhibit=suspend --app-id=Wisp --reason='Wisp preload' \
    ssh -t "${ssh_args[@]}" -- "$guest" "systemd-run --quiet --wait --pty --collect \
        -p User=wisp -p Delegate=yes -p DelegateSubgroup=manager -p RuntimeMaxSec=14h \
        -p TimeoutStopSec=90s -p KillMode=mixed --working-directory=$work \
        --setenv=PATH=/usr/local/bin:/usr/sbin:/usr/bin /usr/bin/python3 -u -m Tests.preload.preload_study \
        $study $vote --allow-switch" || status=$?
wait "$build_pid" || { tail -20 "$local_dir.build.log"; status=1; }
WISP_GUEST="$guest" WISP_SSH_CONTROL="$tmp/ssh" python3 Tests/after_night1.py fetch "$run" ||
    { cat "$local_dir.txt"; exit 1; }
if [[ -f $local_dir/preload.json ]]; then
    python3 -S -m Tests.preload.preload_study "$study" --report "$local_dir" || status=1
elif [[ -f $local_dir/compare/preload.md ]]; then
    echo "已保存切换对照 $local_dir/compare/preload.md，具体进度见 $local_dir/status.json"
fi
if [[ $study == compare && $status == 0 ]]; then
    echo "先复核 $local_dir/preload.md，决定冻结后再单独启动盲测。"
    printf 'bash Tests/preload.sh %s --candidate=%q --blind --freeze=%q --allow-switch\n' "$vote" "$candidate" "$local_dir"
fi
exit "$status"
