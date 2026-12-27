#!/usr/bin/env bash
# Stage sources into a fresh guest directory and preserve the original training archive on retrieval.
# Fedora desktop launcher. Only the guest runs benchmarks or changes schedulers.
set -euo pipefail
cd -- "$(dirname -- "$0")/.."

mode=()
preview=false
kind=night1
limit=4h30min
for option in "$@"; do
    case "$option" in
        --preview) preview=true ;;
        --pilot-only) mode+=("$option"); limit=75min ;;
        --two-blocks) mode+=("$option"); limit=8h ;;
        --boundary) mode+=("$option"); limit=2h30min ;;
        -h|--help)
            echo 'bash Tests/night1.sh [--pilot-only | --two-blocks | --boundary] [--preview]'
            echo '默认采集一轮初测和粗测。--two-blocks 追加反序复测。--boundary 单独采集两轮边界点。'
            echo '--preview 只打印计划。可用 WISP_GUEST 指定来宾 root SSH 地址。'
            exit 0 ;;
        *) echo "未知参数 $option" >&2; exit 2 ;;
    esac
done
if (( ${#mode[@]} > 1 )); then
    echo '只能选择一种时长' >&2
    exit 2
fi
if "$preview"; then
    exec python3 -m Tests.night1 --preview "${mode[@]}"
fi

guest=${WISP_GUEST:-root@192.168.122.220}
ssh_args=(-o ServerAliveInterval=30 -o ServerAliveCountMax=6)
if [[ ! -t 0 || ! -t 1 ]]; then
    echo '请在 Fedora 桌面终端中直接启动，SSH 和 sudo 需要交互终端。' >&2
    exit 2
fi

# Copy the local runner and audit sources, never host binaries or credentials.
# Reuse the guest's schbench build and native Collector in an isolated run tree.
echo "目标 $guest，检查 Wisp 来宾并准备独立目录。"
setup=$(
    tar -cf - Tests/{night1,Finegraintest,finegrain_queue,staged,stage_report}.py \
        Agent/Model/{features,predictor,sampling,data/evidence,data/records,pairwise/prepare_pairwise,pairwise/rules}.py \
        Tests/Bench/Compile/compilebench_runner/*.py Tests/Bench/Schbench/schbench_runner/*.py \
        Tests/Bench/Mixbench/mixbench_runner/*.py docs/openeuler-sp3-wisp618/mixtest.vm.json |
    ssh -T "${ssh_args[@]}" -- "$guest" '
        set -eu
        export PATH=/usr/local/bin:/usr/sbin:/usr/bin
        test "$(uname -r)" = 6.18.66-wisp618 && grep -Fq "openEuler 24.03 (LTS-SP3)" /etc/os-release ||
            { echo "需要 openEuler 24.03 LTS-SP3 和 6.18.66-wisp618" >&2; exit 2; }
        cd /opt/Wisp
        schbench=/opt/Wisp/Tests/Bench/Schbench/bench
        if ! test -x "$schbench/build/schbench"; then schbench=/opt/Wisp/Bench/Schbench/bench; fi
        test -x "$schbench/build/schbench" && test -r "$schbench/build/provenance.json" &&
            test -r Agent/Collector/bench/build/scheduler.bpf.o ||
            { echo "请先在来宾 /opt/Wisp 构建 schbench 和 BPF 采集器" >&2; exit 2; }
        runuser -u wisp -- mkdir -p bench/overnight
        work=$(runuser -u wisp -- mktemp -d /opt/Wisp/bench/overnight/'"$kind"'.XXXXXXXX)
        runuser -u wisp -- tar -xf - -C "$work"
        cd "$work"
        runuser -u wisp -- ln -sT "$schbench" Tests/Bench/Schbench/bench
        runuser -u wisp -- ln -s /opt/Wisp/Agent/Collector Agent/Collector
        runuser -u wisp -- cp docs/openeuler-sp3-wisp618/mixtest.vm.json Tests/Bench/Mixbench/
        echo "$work $(date -u +%FT%T.%NZ)"
    '
)
if [[ ! $setup =~ ^(/opt/Wisp/bench/overnight/$kind\.[a-zA-Z0-9]{8})\ ([0-9T:.-]+Z)$ ]]; then
    echo "来宾返回了意外的工作目录或时钟，停止启动。$setup" >&2
    exit 2
fi
work=${BASH_REMATCH[1]}
guest_time=${BASH_REMATCH[2]}
mkdir -p TestData/overnight
fetch=(python3 Tests/after_night1.py fetch "${work##*/}")
runner=(Tests.night1 --output "$work/output" "${mode[@]}")
show_night1_location() {
    echo "来宾结果目录 $work/output"
    printf '手动取回命令（在仓库根目录执行）\nWISP_GUEST=%q' "$guest"
    printf ' %q' "${fetch[@]}"
    printf '\n'
}
show_night1_location | tee "TestData/overnight/${work##*/}.txt"
trap 'show_night1_location' EXIT
echo "先按 SSH 提示输入来宾 root 密码，出现 sudo 提示时再输入 wisp 密码。请保持终端和 SSH 连接。"
python3 Tests/host_capacity.py --guest-time "$guest_time" "TestData/overnight/${work##*/}.host.jsonl" \
    systemd-inhibit --no-ask-password --what=idle:sleep --mode=block \
    --who=Wisp-Night1 --why='openEuler Wisp benchmark' -- \
    gnome-session-inhibit --inhibit=idle --inhibit=suspend \
    --app-id=Wisp-Night1 --reason='openEuler Wisp benchmark' \
    ssh -t "${ssh_args[@]}" -- "$guest" "systemd-run --quiet --wait --pty --collect \
        -p User=wisp -p Delegate=yes -p DelegateSubgroup=manager \
        -p RuntimeMaxSec=$limit -p TimeoutStopSec=90s -p KillMode=mixed \
        --working-directory=$work --setenv=PATH=/usr/local/bin:/usr/sbin:/usr/bin \
        /usr/bin/python3 -u -m ${runner[*]}"
