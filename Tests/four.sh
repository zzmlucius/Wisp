#!/usr/bin/env bash
# Keep one SSH control connection for authentication, execution and retrieval of the complete batch.
# Fedora launches the batch. Only the dedicated openEuler guest can switch.
set -euo pipefail
cd "$(dirname "$0")/.."
SECONDS=0
budget=$((11*3600+50*60))
allow=false
preview=()
mode=()
for arg in "$@"; do
    case "$arg" in
        --allow-switch) allow=true ;;
        --plan|--preview) preview+=("$arg") ;;
        --smoke) mode=(--smoke) ;;
        *) echo "未知选项 $arg" >&2; exit 2 ;;
    esac
done
if (( ${#preview[@]} )); then
    exec python3 -S -m Tests.four.four_run "${mode[@]}" "${preview[@]}"
fi
if ! "$allow" || [[ ! -t 0 || ! -t 1 ]]; then
    echo '请在 Fedora 终端指定 --allow-switch，或仅使用 --preview。' >&2
    exit 2
fi
# Include both initial prompts and retrieval in the wall-clock budget.
limited() {
    local left=$((budget-SECONDS))
    if ((left<=0)); then echo '整批时间预算已用完' >&2; return 124; fi
    timeout --foreground --kill-after=15s "$left" "$@"
}
tmp=$(mktemp -d /tmp/wisp-four.XXXXXXXX)
guest=${WISP_GUEST:-root@192.168.122.220}
# DesktopGuard uses the guest's system PyGObject. Disable only user packages.
guest_python='/usr/bin/python3 -s -u'
ssh_args=(-o ServerAliveInterval=30 -o ServerAliveCountMax=6 -S "$tmp/ssh")
cleanup() {
    if [[ -S $tmp/ssh ]]; then
        timeout 5 ssh -o BatchMode=yes -S "$tmp/ssh" -O exit -- "$guest" &>/dev/null || true
    fi
    rm -rf -- "$tmp"
}
trap cleanup EXIT
mkdir -p TestData/overnight
limited python3 -S -m Tests.four.four_run "${mode[@]}" --stage "$tmp"
echo '启动认证 1/2，按 SSH 提示输入来宾 root 密码。'
limited ssh -MNf -o ControlPersist=12h "${ssh_args[@]}" -- "$guest" ||
    { echo '来宾 SSH 连接未建立，测试未启动。' >&2; exit 1; }
ssh_args+=(-o BatchMode=yes)
echo '正在核对来宾内核、系统 Python 及测试依赖。'
limited ssh -T "${ssh_args[@]}" -- "$guest" "cd / && runuser -u wisp -- $guest_python -" \
    < Tests/four/four_preflight.py ||
    { echo '来宾预检失败，尚未上传或启动测试。' >&2; exit 1; }
setup=$(
    tar -cf - -T "$tmp/files" -C "$tmp" execution.id |
    limited ssh -T "${ssh_args[@]}" -- "$guest" '
        set -eu
        cd /opt/Wisp
        schbench=/opt/Wisp/Tests/Bench/Schbench/bench
        if ! test -x "$schbench/build/schbench"; then schbench=/opt/Wisp/Bench/Schbench/bench; fi
        runuser -u wisp -- mkdir -p bench/overnight
        work=$(runuser -u wisp -- mktemp -d /opt/Wisp/bench/overnight/showcase.XXXXXXXX)
        runuser -u wisp -- tar -xf - -C "$work"
        cd "$work"
        runuser -u wisp -- mkdir -p Tests/Bench/Schbench/bench
        runuser -u wisp -- ln -sT "$schbench/build" Tests/Bench/Schbench/bench/build
        runuser -u wisp -- cp docs/openeuler-sp3-wisp618/mixtest.vm.json Tests/Bench/Mixbench/
        echo "$work $(date -u +%FT%T.%NZ)"
    '
) || { echo '来宾上传或解包失败，测试未启动。' >&2; exit 1; }
[[ $setup =~ ^(/opt/Wisp/bench/overnight/showcase\.[a-zA-Z0-9]{8})\ ([0-9T:.-]+Z)$ ]] ||
    { echo "未收到有效来宾目录 $setup" >&2; exit 1; }
work=${BASH_REMATCH[1]}
guest_time=${BASH_REMATCH[2]}
run=${work##*/}
local_dir=TestData/overnight/$run
echo "手动取回命令 python3 Tests/after_night1.py fetch $run" | tee "$local_dir.txt"
# Keep a reserve for default restoration and archive retrieval even on a slow host.
limit=$((budget-SECONDS-15*60))
if ((limit>41400)); then limit=41400; fi
if ((limit<60)); then echo '时间不足，未启动来宾任务' >&2; exit 1; fi
echo '启动认证 2/2，按 sudo 提示输入来宾 wisp 密码。'
status=0
limited python3 Tests/host_capacity.py --guest-time "$guest_time" "$local_dir.host.jsonl" \
    systemd-inhibit --no-ask-password --what=idle:sleep --mode=block --who=Wisp --why='Wisp four' -- \
    gnome-session-inhibit --inhibit=idle --inhibit=suspend --app-id=Wisp --reason='Wisp four' \
    ssh -t "${ssh_args[@]}" -- "$guest" "systemd-run --quiet --wait --pty --collect \
        -p User=wisp -p Delegate=yes -p DelegateSubgroup=manager -p RuntimeMaxSec=${limit}s \
        -p TimeoutStopSec=90s -p KillMode=mixed --working-directory=$work \
        --setenv=PATH=/usr/local/bin:/usr/sbin:/usr/bin $guest_python -m Tests.four.four_run \
        ${mode[*]} --allow-switch" || status=$?
limited env WISP_GUEST="$guest" WISP_SSH_CONTROL="$tmp/ssh" python3 Tests/after_night1.py fetch "$run" ||
    { cat "$local_dir.txt"; exit 1; }
if [[ -f $local_dir/freeze.json ]]; then
    limited python3 -S -m Tests.four.four_report "$local_dir" || status=1
else
    cat "$local_dir/status.json"
fi
exit "$status"
