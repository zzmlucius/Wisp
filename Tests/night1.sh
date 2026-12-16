#!/usr/bin/env bash
# Fedora desktop launcher. Only the guest runs benchmarks or changes schedulers.
set -euo pipefail
cd -- "$(dirname -- "$0")/.."

mode=()
preview=false
limit=4h30min
for option in "$@"; do
    case "$option" in
        --preview) preview=true ;;
        --pilot-only) mode+=("$option"); limit=75min ;;
        --two-blocks) mode+=("$option"); limit=8h ;;
        -h|--help)
            echo 'bash Tests/night1.sh [--pilot-only | --two-blocks] [--preview]'
            echo '默认初测加粗测。--preview 只打印计划。可用 WISP_GUEST 指定来宾 root SSH 地址。'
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
work=$(
    tar -cf - Tests/{night1,Finegraintest,finegrain_queue,staged,stage_report}.py \
        Agent/Model/{features,predictor,sampling,data/evidence,data/records,pairwise/prepare_pairwise,pairwise/rules}.py \
        Bench/Compile/compilebench_runner/*.py Bench/Schbench/schbench_runner/*.py \
        Bench/Mixbench/mixbench_runner/*.py docs/openeuler-sp3-wisp618/mixtest.vm.json |
    ssh -T "${ssh_args[@]}" -- "$guest" '
        set -eu
        export PATH=/usr/local/bin:/usr/sbin:/usr/bin
        test "$(uname -r)" = 6.18.66-wisp618 && grep -Fq "openEuler 24.03 (LTS-SP3)" /etc/os-release ||
            { echo "需要 openEuler 24.03 LTS-SP3 和 6.18.66-wisp618" >&2; exit 2; }
        cd /opt/Wisp
        test -x Bench/Schbench/bench/build/schbench && test -r Bench/Schbench/bench/build/provenance.json &&
            test -r Agent/Collector/bench/build/scheduler.bpf.o ||
            { echo "请先在来宾 /opt/Wisp 构建 schbench 和 BPF 采集器" >&2; exit 2; }
        runuser -u wisp -- mkdir -p bench/overnight
        work=$(runuser -u wisp -- mktemp -d /opt/Wisp/bench/overnight/night1.XXXXXXXX)
        runuser -u wisp -- tar -xf - -C "$work"
        cd "$work"
        runuser -u wisp -- ln -s /opt/Wisp/Bench/Schbench/bench Bench/Schbench/bench
        runuser -u wisp -- ln -s /opt/Wisp/Agent/Collector Agent/Collector
        runuser -u wisp -- cp docs/openeuler-sp3-wisp618/mixtest.vm.json Bench/Mixbench/
        echo "$work"
    '
)
if [[ ! $work =~ ^/opt/Wisp/bench/overnight/night1\.[a-zA-Z0-9]{8}$ ]]; then
    echo "来宾返回了意外的工作目录，停止启动。$work" >&2
    exit 2
fi
mkdir -p bench/overnight
show_night1_location() {
    echo "来宾结果目录 $work/output"
    printf '取回结果请在仓库根目录执行\nscp -r %q %q\n' "$guest:$work/output" "bench/overnight/${work##*/}"
}
show_night1_location | tee "bench/overnight/${work##*/}.txt"
trap show_night1_location EXIT
echo "请输入来宾 wisp 的 sudo 密码完成首次认证。请保持终端和 SSH 连接。"
systemd-inhibit --no-ask-password --what=idle:sleep --mode=block \
    --who=Wisp-Night1 --why='openEuler Wisp benchmark' -- \
    gnome-session-inhibit --inhibit=idle --inhibit=suspend \
    --app-id=Wisp-Night1 --reason='openEuler Wisp benchmark' \
    ssh -t "${ssh_args[@]}" -- "$guest" "systemd-run --quiet --wait --pty --collect \
        -p User=wisp -p Delegate=yes -p DelegateSubgroup=manager \
        -p RuntimeMaxSec=$limit -p TimeoutStopSec=90s -p KillMode=mixed \
        --working-directory=$work --setenv=PATH=/usr/local/bin:/usr/sbin:/usr/bin \
        /usr/bin/python3 -u -m Tests.night1 --output $work/output ${mode[*]}"
