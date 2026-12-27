#!/usr/bin/env bash
# Fedora desktop launcher. Only the guest runs benchmarks or changes schedulers.
set -euo pipefail
cd -- "$(dirname -- "$0")/.."

mode=()
preview=false
snapshots=
study=
resume=
resume_args=()
showcase=
candidate=
deliver=false
delivery_args=()
rounds=1
allow_switch=false
kind=night1
extra_files=()
limit=4h30min
for option in "$@"; do
    case "$option" in
        --preview) preview=true ;;
        --pilot-only) mode+=("$option"); limit=75min ;;
        --two-blocks) mode+=("$option"); limit=8h ;;
        --rebase) mode+=("$option"); limit=2h ;;
        --boundary) mode+=("$option"); limit=2h30min ;;
        --calibrate=?*) study=${option#--calibrate=}; limit=2h30min ;;
        --resume=?*) resume=${option#--resume=} ;;
        --showcase=?*) showcase=${option#--showcase=} ;;
        --candidate=?*) candidate=${option#--candidate=} ;;
        --deliver) deliver=true ;;
        --three-rounds) rounds=3 ;;
        --allow-switch) allow_switch=true ;;
        --review=?*) snapshots=${option#--review=} ;;
        -h|--help)
            echo 'bash Tests/night1.sh [--pilot-only | --two-blocks | --rebase | --boundary] [--review=快照目录] [--preview]'
            echo '--rebase 独立检查当前容量及四个混合点，双时段，不写训练索引。'
            echo '--boundary 独立测六种混合负载，寻找前台达标边界，双时段，不写训练索引。'
            echo '--review=本地可信快照目录  仅供 --rebase 和 --boundary 在队列结束后取回并复核。'
            echo '--calibrate=本地开发对照目录 --allow-switch  先测真实双向切换，再观察三档采集间隔。'
            echo '--resume=calibration.XXXXXXXX  配合 --calibrate 复用已取回的切换对照，结果另存。'
            echo '--deliver  配合 --calibrate，标定通过后自动冻结策略、实测三轮五方闭环并整理交付包。'
            echo '--candidate=冻结目录 [--three-rounds] --allow-switch  运行双窗候选，含稳定、双向变化与控制场景。'
            echo '--showcase=已完成的标定目录 [--three-rounds] --allow-switch  运行一轮或三轮五方闭环。'
            echo '默认初测加粗测。--preview 只打印计划。可用 WISP_GUEST 指定来宾 root SSH 地址。'
            exit 0 ;;
        *) echo "未知参数 $option" >&2; exit 2 ;;
    esac
done
if [[ -n $candidate ]]; then
    if [[ -n $showcase || -n $study || $deliver == true ]]; then
        echo '候选实测不能与标定、旧闭环或标定交付混用' >&2
        exit 2
    fi
    showcase=$candidate
fi
if "$deliver"; then
    if [[ -z $study || -n $showcase ]]; then
        echo '--deliver 需要 --calibrate=开发对照目录，自动使用新标定结果。' >&2
        exit 2
    fi
    delivery_args=(--deliver)
    limit=6h30min
fi
if [[ $rounds == 3 && -z $showcase && $deliver == false ]]; then
    echo '--three-rounds 需要 --showcase 或 --candidate' >&2
    exit 2
fi
if [[ -n $resume ]]; then
    resume=${resume#TestData/overnight/}
    if [[ -z $study || ! $resume =~ ^calibration\.[a-zA-Z0-9]{8}$ ]]; then
        echo '--resume 仅与 --calibrate 一起使用，请指定 calibration.XXXXXXXX' >&2
        exit 2
    fi
    resume="TestData/overnight/$resume"
    resume_args=(--resume "$resume")
fi
if [[ -n $study || -n $showcase ]]; then
    if (( ${#mode[@]} )) || [[ -n $snapshots || ( -n $study && -n $showcase ) || ( $preview == false && $allow_switch == false ) ]]; then
        echo '请选择一个实验入口。实测请加 --allow-switch，预览请加 --preview。' >&2
        exit 2
    fi
    extra_files=(Tests/competition/{__init__,plan,live,selection}.py Agent/main.py
        Agent/Model/{policy,scoring}.py Agent/Switcher/{mapping,online,online_demo,switcher,shadow,observe_replay}.py
        Agent/Model/outcomes/{base,models,pressure_tail,joint,pass_set,dataset,partitions}.py)
    if [[ -n $study ]]; then
        python3 -S -m Tests.calibration.calibration_run --study "$study" "${resume_args[@]}" "${delivery_args[@]}" --preview
        kind=calibration
        probe_source=$(python3 -S -m Tests.calibration.transition_probe)
        if [[ -n $probe_source ]]; then
            echo '已校验 Fedora 的 schbench.c，标定时随包传入来宾。'
            extra_files+=("$probe_source")
        fi
        if [[ -n $resume ]]; then
            extra_files+=("$resume/status.json" "$resume/transitions/"{config,machine,plan}.json
                "$resume/transitions"/block-[0-9][0-9])
        fi
        if "$deliver"; then
            extra_files+=(Tests/delivery.py Tests/competition/{__main__,report,response,showcase,dashboard}.py)
        fi
        extra_files+=(Tests/calibration/{calibration,calibration_run,calibration_window,sampling_study,sampling_report,transition_study,transition_report,transition_probe,transition_resume}.py
            Tests/calibration/transition_trace.h -C "$study" report.json)
    elif [[ -n $candidate ]]; then
        python3 -S -m Tests.competition plan --profile showcase --rounds "$rounds" --candidate "$candidate"
        kind=showcase
        limit=2h
        if [[ $rounds == 3 ]]; then limit=5h30min; fi
        probe_source=$(python3 -S -m Tests.calibration.transition_probe)
        if [[ -n $probe_source ]]; then extra_files+=("$probe_source"); fi
        extra_files+=(Tests/competition/{__main__,report,response,showcase,dashboard,contract,recovery}.py
            Tests/night1.sh Tests/calibration/{calibration_window,transition_probe}.py Tests/calibration/transition_trace.h
            Agent/Model/outcomes/dual_pressure.py -C "$candidate" protocol.json)
    else
        python3 -S -m Tests.competition plan --profile showcase --rounds "$rounds" --calibrated "$showcase"
        kind=showcase
        limit=1h30min
        if [[ $rounds == 3 ]]; then limit=4h; fi
        extra_files+=(Tests/competition/{__main__,report,response,showcase,dashboard}.py
            -C "$showcase" status.json calibration/report.json)
    fi
    if "$preview"; then exit 0; fi
    extra_files+=(policy/policy.json policy/model/{model,model_metadata,feature_schema}.json)
elif "$allow_switch"; then
    echo '--allow-switch 仅与 --calibrate、--showcase 或 --candidate 一起使用' >&2
    exit 2
fi
if (( ${#mode[@]} > 1 )); then
    echo '只能选择一种时长' >&2
    exit 2
fi
if [[ -n $snapshots && ${mode[0]-} != --rebase && ${mode[0]-} != --boundary ]]; then
    echo '--review 只能用于 --rebase 或 --boundary' >&2
    exit 2
fi
if "$preview"; then
    exec python3 -m Tests.night1 --preview "${mode[@]}"
fi
if [[ -n $snapshots ]]; then
    review_python=${PYTHON:-.venv/bin/python}
    if [[ -z ${PYTHON:-} && ! -x $review_python ]]; then
        review_python=Agent/Model/results/.venv/bin/python
        [[ -x $review_python ]] || review_python=python3
    fi
    for model in forest-xgboost outcome-forest pass-set-forest joint-lightgbm-3; do
        "$review_python" -m Agent.Model.policy verify "$snapshots/$model"
    done
fi

guest=${WISP_GUEST:-root@192.168.122.220}
ssh_args=(-o ServerAliveInterval=30 -o ServerAliveCountMax=6)
if [[ ! -t 0 || ! -t 1 ]]; then
    echo '请在 Fedora 桌面终端中直接启动，SSH 和 sudo 需要交互终端。' >&2
    exit 2
fi

cleanup_ssh() {
    if [[ -n ${control_dir:-} ]]; then
        ssh -o BatchMode=yes -S "$control_dir/socket" -O exit -- "$guest" >/dev/null 2>&1 || true
        rmdir "$control_dir" 2>/dev/null || true
    fi
}
control_dir=
if [[ $deliver == true || -n $candidate ]]; then
    control_dir=$(mktemp -d /tmp/wisp-ssh.XXXXXXXX)
    trap cleanup_ssh EXIT
    ssh_args+=(-o ControlMaster=auto -o ControlPersist=90 -S "$control_dir/socket")
    echo '启动认证 1/2，按 SSH 提示输入来宾 root 密码。请等到显示“启动认证完成，可以离开”。'
fi
# Copy the local runner and audit sources, never host binaries or credentials.
# Reuse the guest's schbench build and native Collector in an isolated run tree.
echo "目标 $guest，检查 Wisp 来宾并准备独立目录。"
setup=$(
    tar -cf - Tests/{night1,Finegraintest,finegrain_queue,staged,stage_report}.py \
        Agent/Model/{features,predictor,sampling,data/evidence,data/records,pairwise/prepare_pairwise,pairwise/rules}.py \
        Tests/Bench/Compile/compilebench_runner/*.py Tests/Bench/Schbench/schbench_runner/*.py \
        Tests/Bench/Mixbench/mixbench_runner/*.py docs/openeuler-sp3-wisp618/mixtest.vm.json "${extra_files[@]}" |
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
        # A calibration bundle can own bench/src. Link only the installed
        # build in that case, never write into the shared guest tree.
        bench=Tests/Bench/Schbench/bench
        if test -d "$bench/src"; then
            bench="$bench/build"
            schbench="$schbench/build"
        fi
        runuser -u wisp -- ln -sT "$schbench" "$bench"
        if test -f Tests/calibration/transition_probe.py; then
            command -v gcc >/dev/null || { echo "切换代价标定需要来宾安装 gcc" >&2; exit 2; }
        fi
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
if [[ -n $study ]]; then
    runner=(Tests.calibration.calibration_run --study . "${resume_args[@]}" "${delivery_args[@]}" --output "$work/output" --allow-switch)
elif [[ -n $candidate ]]; then
    runner=(Tests.competition run --profile showcase --rounds "$rounds" --candidate . --output "$work/output" --allow-switch)
elif [[ -n $showcase ]]; then
    runner=(Tests.competition run --profile showcase --rounds "$rounds" --calibrated . --output "$work/output" --allow-switch)
fi
if [[ -n $snapshots ]]; then
    fetch=("$review_python" -m Tests.development.review_rebase "${work##*/}" --fetch --snapshots "$snapshots")
fi
show_night1_location() {
    echo "来宾结果目录 $work/output"
    printf '手动取回命令（在仓库根目录执行）\nWISP_GUEST=%q' "$guest"
    printf ' %q' "${fetch[@]}"
    printf '\n'
}
show_night1_location | tee "TestData/overnight/${work##*/}.txt"
trap 'show_night1_location; cleanup_ssh' EXIT
if [[ $deliver == true || -n $candidate ]]; then
    # Only the initial connection can ask for SSH credentials. Leave the guest
    # PTY available for the one sudo validation at the start of delivery.run.
    if ! ssh -o BatchMode=yes -S "$control_dir/socket" -O check -- "$guest"; then
        echo 'SSH 连接复用检查失败，尚未开始实测。' >&2
        exit 1
    fi
    ssh_args+=(-o BatchMode=yes)
    echo '启动认证 2/2，按 sudo 提示输入来宾 wisp 密码。'
else
    echo "先按 SSH 提示输入来宾 root 密码，出现 sudo 提示时再输入 wisp 密码。请保持终端和 SSH 连接。"
fi
status=0
python3 Tests/host_capacity.py --guest-time "$guest_time" "TestData/overnight/${work##*/}.host.jsonl" \
    systemd-inhibit --no-ask-password --what=idle:sleep --mode=block \
    --who=Wisp-Night1 --why='openEuler Wisp benchmark' -- \
    gnome-session-inhibit --inhibit=idle --inhibit=suspend \
    --app-id=Wisp-Night1 --reason='openEuler Wisp benchmark' \
    ssh -t "${ssh_args[@]}" -- "$guest" "systemd-run --quiet --wait --pty --collect \
        -p User=wisp -p Delegate=yes -p DelegateSubgroup=manager \
        -p RuntimeMaxSec=$limit -p TimeoutStopSec=90s -p KillMode=mixed \
        --working-directory=$work --setenv=PATH=/usr/local/bin:/usr/sbin:/usr/bin \
        /usr/bin/python3 -u -m ${runner[*]}" || status=$?
if [[ ( -n $snapshots || -n $study || -n $showcase ) &&
      ( $status == 0 || $status == 1 || ( $deliver == true && $status == 2 ) ) ]]; then
    review_status=0
    if [[ $deliver == true || -n $candidate ]]; then
        echo '正在免交互取回本次归档并复核。'
        WISP_GUEST="$guest" WISP_SSH_CONTROL="$control_dir/socket" "${fetch[@]}" || review_status=$?
        if (( review_status != 0 )); then
            echo '自动取回未成功。来宾归档保留，可稍后按下方命令手动取回。' >&2
        fi
    else
        echo '取回本次归档并复核，SSH 可能再次要求输入来宾密码。'
        WISP_GUEST="$guest" "${fetch[@]}" || review_status=$?
    fi
    # A diagnostic-only report returns 1, but the archive is already local.
    if [[ -f TestData/overnight/${work##*/}/status.json || -f TestData/overnight/${work##*/}/delivery.json ]]; then
        trap cleanup_ssh EXIT
        if "$deliver"; then
            python3 -S -m Tests.delivery "TestData/overnight/${work##*/}" || review_status=$?
        elif [[ -n $study && -f TestData/overnight/${work##*/}/calibration/report.md ]]; then
            cat "TestData/overnight/${work##*/}/calibration/report.md"
            if [[ $status == 0 ]]; then
                echo "下一步在 Fedora 运行一轮闭环，预计 50 分钟，另计初始化、切换和恢复。"
                printf 'WISP_GUEST=%q bash Tests/night1.sh --showcase=TestData/overnight/%s --allow-switch\n' "$guest" "${work##*/}"
            fi
        elif [[ -n $showcase && -f TestData/overnight/${work##*/}/plan.json ]]; then
            check_args=()
            if [[ -n $candidate ]]; then check_args=(--candidate "$candidate"); fi
            python3 -S -m Tests.competition report "TestData/overnight/${work##*/}" "${check_args[@]}" || review_status=$?
        fi
    fi
    if (( status == 0 )); then
        status=$review_status
    fi
fi
exit "$status"
