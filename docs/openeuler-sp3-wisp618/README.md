# Wisp 评测环境复现手册

环境核验日期为 2026-12-05（北京时间）。这套测试环境的负载进程运行在 **openEuler 24.03 LTS SP3 x86_64 来宾**，Linux 内核为在该来宾编译安装的 **上游 6.18.66 + `-wisp618` 本地版本名**。宿主 Fedora 仅负责虚拟化、SSH 和 SCX 编译。正式矩阵和训练结果应按来宾内核、CPU 范围和 SCX 版本标注来源。

**当前启用版本。** 来宾默认路径 `/usr/local/bin/scx_bpfland` 已启用官方 v1.1.4 正式版，提交 `e7b3a219617472cf78880ac424714e52c932db61`。lavd 和 rusty 使用 `c8ab7bd73b98702e6c49264c774e1b8d48a75886`。已通过顺序切换、三组短负载和默认配置的控制器加载检查；完整性能矩阵仍待正式运行，见第 5 节。

## 1. 固定环境和附件

| 项目 | 实际记录 |
| --- | --- |
| 宿主 | Fedora 44，`7.3.4-200.fc44.x86_64`，Intel Core Ultra 5 225H |
| 虚拟化 | GNOME Boxes 50.0，QEMU 10.2.2，libvirt 12.0.0，KVM，`pc-i440fx-10.2`，BIOS 启动 |
| 虚拟硬件 | CPU host-passthrough，1 插槽 × 14 核 × 1 线程，16 GiB RAM，40 GiB 虚拟磁盘；来宾看到 14 个逻辑 CPU，测试允许范围 0–13 |
| 来宾用户态 | openEuler 24.03 LTS SP3 x86_64，glibc `2.38-137.oe2403sp3`，systemd `255-50.oe2403sp3`，Python `3.11.6-46.oe2403sp3` |
| 来宾内核工具链 | GCC `12.3.1-111.oe2403sp3`，GNU Binutils 2.41，make 4.4.1，pahole 1.28，dracut `059-18.oe2403sp3` |
| Collector 工具链 | 来宾 GCC 12.3.1、Clang 17.0.6、bpftool 7.2.0（`/usr/sbin/bpftool`）、libbpf `1.2.2-11.oe2403sp3` |
| 负载程序 | schbench 固定提交 `24e32b8ef67cbafb0761aed68747d90a291767ae`，sysbench `1.0.20-4.oe2403sp3` |
| Wisp 代码 | GitHub 仓库 `zzmlucius/Wisp`，基线 `6c84cbfbc06a89828f6004a979883d8630ffa2f8` 加本目录的来宾适配补丁 |
| scx_bpfland | 官方 v1.1.4 正式版，提交 `e7b3a219617472cf78880ac424714e52c932db61`，重构前的 vruntime 实现，实际路径 `/usr/local/bin/scx_bpfland`。未修改上游源码。 |
| scx_lavd、scx_rusty | 均为 1.1.4，固定提交 `c8ab7bd73b98702e6c49264c774e1b8d48a75886`。Rusty 含上游对失效任务记录的修复。[修复记录](https://github.com/sched-ext/scx/pull/3936) |

- [kernel-6.18.66-wisp618.config](kernel-6.18.66-wisp618.config) 是正在使用的完整内核配置，从来宾 `/boot` 导出。
- [mixtest.vm.json](mixtest.vm.json) 是来宾实际使用的 Mixbench 本地配置。
- [wisp-vm.patch](wisp-vm.patch) 是从来宾工作树导出的精确差异，包含无桌面模式、就绪检查和 systemd 255 的兼容处理。
- [49-wisp-benchmark-inhibit.rules](49-wisp-benchmark-inhibit.rules) 仅允许专用 `wisp` 用户持有 logind 的空闲和休眠抑制锁。
- [scx-1.1.4-openEuler-x86_64-current.tar.zst](scx-1.1.4-openEuler-x86_64-current.tar.zst) 保存当前启用的三个可执行文件和 bpfland 的 `manifest.json`，正式复现使用这个归档。
- [scx-1.1.4-openEuler-x86_64.tar.zst](scx-1.1.4-openEuler-x86_64.tar.zst) 保存故障诊断前的三个原始可执行文件，用于追溯版本差异。
- [guest-rpm-versions.txt](guest-rpm-versions.txt) 是来宾实测的 466 个 RPM 版本清单，可用于核对依赖漂移。
- [SHA256SUMS](SHA256SUMS) 可在本目录用 `sha256sum -c SHA256SUMS` 核对上述附件。

复现时准备独立测试来宾，参照上述虚拟硬件安装 SP3 x86_64。确认宿主允许 KVM 加速。40 GiB 是实测虚拟盘大小，当前机器保留源码和构建产物后只剩约 4 GiB；从头搭建可给 60 GiB 或单独给源码和结果挂盘。来宾网卡要能访问 openEuler 软件源、kernel.org、GitHub 和 Cargo 依赖源。评委需对 Wisp 仓库有读取权限，或者使用随提交提供的对应完整提交包。[openEuler 安装镜像说明](https://docs.openeuler.org/en/docs/24.03_LTS_SP3/server/releasenotes/releasenotes/os_installation.html)

## 2. 构建并启动来宾内核

这一节在 **openEuler 来宾的管理员终端**执行。先把本目录附件放入 `/var/tmp/wisp-repro`，并保证 `wisp` 用户可读。使用 SP3 的软件源，按 RPM 清单核对版本。测试未使用 Fedora RPM 或 COPR 安装来宾依赖。

```bash
dnf install -y git ca-certificates curl gcc binutils make bc bison flex \
  openssl openssl-devel elfutils-libelf-devel dwarves dracut perl tar xz zstd grubby \
  clang bpftool libbpf-devel glibc-devel zlib-devel pkgconf \
  python3 python3-gobject polkit sysbench sudo

cd /var/tmp/wisp-repro
sha256sum -c SHA256SUMS
curl -fLO https://cdn.kernel.org/pub/linux/kernel/v6.x/linux-6.18.66.tar.xz
printf '%s  %s\n' \
  ec20b4abccab56c0656ae93aa869d650b3436edb6a88cf557b66fb44911811a9 \
  linux-6.18.66.tar.xz | sha256sum -c -
tar -xJf linux-6.18.66.tar.xz
cd linux-6.18.66
cp ../kernel-6.18.66-wisp618.config .config
make olddefconfig
cmp .config ../kernel-6.18.66-wisp618.config
test "$(make -s kernelrelease)" = 6.18.66-wisp618
make -j"$(nproc)" bzImage modules
make modules_install
kernel_release=$(make -s kernelrelease)
install -m 0644 arch/x86/boot/bzImage "/boot/vmlinuz-$kernel_release"
install -m 0644 System.map "/boot/System.map-$kernel_release"
install -m 0644 .config "/boot/config-$kernel_release"
dracut --force "/boot/initramfs-$kernel_release.img" "$kernel_release"
```

如需核验发布签名，按 kernel.org 指南验证解压后的 tar 与同版本 `.tar.sign`。本次归档的 SHA-256 同时匹配来宾保存的发布校验清单。上面的 `cmp` 也已用来宾工具链从干净解包验证通过。[内核原始归档](https://cdn.kernel.org/pub/linux/kernel/v6.x/) · [kernel.org 签名验证](https://www.kernel.org/signature.html)

启用 BIOS GRUB 启动项时先留备份，保留原内核用于回退。若该版本的内核项已存在，只执行更新参数分支。下面的路径适用于本次复现的 BIOS 启动方式。

```bash
kernel_release=6.18.66-wisp618
grub_config=/boot/grub2/grub.cfg
image="/boot/vmlinuz-$kernel_release"
flags='cgroup_no_v1=all systemd.unified_cgroup_hierarchy=1 psi=1'
cp "$grub_config" "$grub_config.before-wisp618"
if grubby --grub2 --config-file="$grub_config" --info="$image" | grep -q '^kernel='; then
  grubby --grub2 --config-file="$grub_config" --update-kernel="$image" --args="$flags"
else
  grubby --grub2 --config-file="$grub_config" --add-kernel="$image" \
    --initrd="/boot/initramfs-$kernel_release.img" \
    --title="openEuler LTS SP3 (6.18.66-wisp618)" --copy-default --args="$flags"
fi
grub2-script-check "$grub_config"
grubby --grub2 --config-file="$grub_config" --info="$image"
```

在 Boxes 控制台重启并从 GRUB 菜单选中 `6.18.66-wisp618`。原虚拟机的长期默认项保留为旧内核。原机 BIOS 启动配置末尾还有一个固定选择旧内核的 `set default`，曾覆盖单次启动设置。**每次重启后必须以 `uname -r` 和实际内核参数为准**。未显式给 `grubby` 指定 BIOS 配置时，原机曾误改 EFI 配置，重启没有应用参数。

```bash
set -e
test "$(uname -r)" = 6.18.66-wisp618
for flag in cgroup_no_v1=all systemd.unified_cgroup_hierarchy=1 psi=1; do
  tr ' ' '\n' </proc/cmdline | grep -Fx "$flag"
done
findmnt /sys/fs/cgroup -n -o TARGET,FSTYPE           # cgroup2
cat /sys/fs/cgroup/cgroup.controllers               # 至少需要 cpu、memory
test -r /proc/pressure/cpu
test -r /proc/pressure/io
test -r /sys/kernel/btf/vmlinux
grep ext.enabled /proc/$$/sched
test "$(cat /sys/kernel/sched_ext/state)" = disabled
```

完整配置启用了 `CONFIG_SCHED_CLASS_EXT`、BPF、BPF JIT、BTF、CPU 与内存 cgroup。其 `CONFIG_PSI_DEFAULT_DISABLED=y`，所以必须传 `psi=1`。cgroup v1 虽能启动系统，但没有脚本需要的统一委派和前后台 PSI。原机的 6.6 内核无法运行三种 SCX 1.1.4。

## 3. 安装固定版本的 SCX

按当前来宾版本复现时，使用名称带 `current` 的二进制归档。先执行 `sha256sum -c SHA256SUMS`，再在来宾 root 终端运行：

```bash
cd /var/tmp/wisp-repro
mkdir -p scx-current
tar --zstd -xf scx-1.1.4-openEuler-x86_64-current.tar.zst -C scx-current
for s in scx_lavd scx_bpfland scx_rusty; do
  install -m 0755 "scx-current/$s" "/usr/local/bin/$s"
  "/usr/local/bin/$s" --version
done
sha256sum /usr/local/bin/scx_{lavd,bpfland,rusty}
```

用页末原机哈希核对。若需要审计或从源码重建，使用下面的固定提交配方。

### 从源码重建

本次在 **Fedora 宿主**编译。lavd 和 rusty 原制品使用 Rust/Cargo 1.99.1，bpfland 正式版使用 Rust/Cargo 1.100.0；Clang 均为 22.1.8，GCC 16.2.1，binutils 2.46.1。调度器的目标是 openEuler 的 glibc 2.38。直接复制 Fedora 软件包或直接用宿主 glibc 链接，可能因依赖 `GLIBC_2.39` 而无法执行。以下在宿主构建，通过 SSH 从来宾读取开发链接库，不更改双方的系统库。将 `GUEST` 设置为自己已授权的来宾管理员 SSH 目标或 SSH 别名。

```bash
# 这些包装在 Fedora 宿主，Clang 需包含 BPF 目标
sudo dnf install git cargo rust gcc clang clang-devel llvm make \
  pkgconf-pkg-config elfutils-libelf-devel zlib-devel libzstd-devel

export GUEST=root@OPENEULER_VM
workdir_scx=$(mktemp -d)
export WISP_GUEST_SYSROOT="$workdir_scx/sysroot"
mkdir -p "$WISP_GUEST_SYSROOT/usr/lib64"
ln -s usr/lib64 "$WISP_GUEST_SYSROOT/lib64"
set -o pipefail
ssh "$GUEST" 'tar -C /usr/lib64 -chf - -- libc.so libc.so.6 libc_nonshared.a libm.so libm.so.6 libmvec.so.1 ld-linux-x86-64.so.2 Scrt1.o crti.o crtn.o libgcc_s.so.1 libelf.so libelf.so.1 libz.so libz.so.1 libzstd.so.1 liblzma.so.5 libbz2.so.1' |
  tar -xf - -C "$WISP_GUEST_SYSROOT/usr/lib64"

cat > "$workdir_scx/guest-gcc" <<'SH'
#!/bin/sh
set -eu
sysroot="${WISP_GUEST_SYSROOT:?}"
exec /usr/bin/gcc --sysroot="$sysroot" -B"$sysroot/usr/lib64/" \
  -L"$sysroot/usr/lib64" -Wl,-rpath-link,"$sysroot/usr/lib64" "$@"
SH
chmod +x "$workdir_scx/guest-gcc"
git clone https://github.com/sched-ext/scx.git "$workdir_scx/scx"
cd "$workdir_scx/scx"
git checkout --detach c8ab7bd73b98702e6c49264c774e1b8d48a75886
CARGO_TARGET_X86_64_UNKNOWN_LINUX_GNU_LINKER="$workdir_scx/guest-gcc" \
  cargo build --locked --release --target x86_64-unknown-linux-gnu \
  -p scx_lavd -p scx_rusty

stage_scx=target/x86_64-unknown-linux-gnu/release
scp "$stage_scx/scx_lavd" "$stage_scx/scx_rusty" "$GUEST:/var/tmp/"

# bpfland 使用独立固定的官方正式版提交
git checkout --detach e7b3a219617472cf78880ac424714e52c932db61
CARGO_TARGET_X86_64_UNKNOWN_LINUX_GNU_LINKER="$workdir_scx/guest-gcc" \
  cargo build --locked --release --target x86_64-unknown-linux-gnu -p scx_bpfland
scp "$stage_scx/scx_bpfland" "$GUEST:/var/tmp/"
ssh "$GUEST" 'set -e; for s in scx_lavd scx_bpfland scx_rusty; do
  install -m 0755 "/var/tmp/$s" "/usr/local/bin/$s"
  "/usr/local/bin/$s" --version
done'
```

已按这套配方重建三个 x86_64 1.1.4 程序，最高 glibc 符号版本均为 2.38。部署后以实际加载核验为准。即使版本相同，编译路径、工具链和链接方式也可能改变二进制 SHA-256。三个程序的提交分别固定，仅凭 `1.1.4` 版本字符串无法区分 bpfland 的两种实现，也无法确认 rusty 的修复。[sched-ext 项目](https://github.com/sched-ext/scx)

## 4. 检出 Wisp 并运行评测

在来宾创建专用普通用户 `wisp`，加入 `wheel` 并按本机策略授予 sudo。通过 `sudo -l -U wisp` 核对。给 `/opt/Wisp` 目录赋予普通用户写权限。若 sudo 检查没有列出许可，用 `visudo` 核对专用虚拟机的 `wheel` 授权。来宾无 GNOME，安装附件里的 polkit 规则以授权由普通用户持有 logind 抑制锁。

```bash
# 来宾管理员终端
id wisp >/dev/null 2>&1 || useradd -m -G wheel wisp
passwd wisp                 # 已设置密码时可跳过
sudo -l -U wisp
install -m 0644 /var/tmp/wisp-repro/49-wisp-benchmark-inhibit.rules \
  /etc/polkit-1/rules.d/49-wisp-benchmark-inhibit.rules
install -d -o wisp -g wisp /opt/Wisp
runuser -u wisp -- systemd-inhibit --what=sleep:idle --mode=block /usr/bin/true
```

使用有读权限的账号获取代码。以下在来宾 **普通用户 `wisp`** 的终端执行。只在基线提交上应用补丁一次。若仓库需要认证，在 GitHub 上为评委授予权限或提供该提交的归档。

```bash
git clone https://github.com/zzmlucius/Wisp.git /opt/Wisp
cd /opt/Wisp
git checkout --detach 6c84cbfbc06a89828f6004a979883d8630ffa2f8
git apply --check /var/tmp/wisp-repro/wisp-vm.patch
git apply /var/tmp/wisp-repro/wisp-vm.patch
cp /var/tmp/wisp-repro/mixtest.vm.json Bench/Mixbench/mixtest.json
./Bench/Schbench/build-schbench
make -C Agent/Collector bpf BPFTOOL=/usr/sbin/bpftool
```

换内核后若复用旧构建目录，给最后一条加 `-B`，从当前来宾的 `/sys/kernel/btf/vmlinux` 重新生成头文件和探针。不要使用宿主 BTF。

使用来宾 root 的 SSH 终端启动委派服务。服务本体明确以 `wisp` 运行，带伪终端供 sudo 初次认证。当前 SP3 来宾的 `user@1000.service` 启动检查失败，下面的系统级委派服务入口已实测通过。测试期间保持 SSH 连接，另确保 Fedora 宿主机保持唤醒。来宾持有的 logind 锁只能阻止来宾休眠。

```bash
# 来宾 root 终端。每次将最后一个参数按下文选择
systemd-run --quiet --wait --pty --collect \
  -p User=wisp -p Delegate=yes -p DelegateSubgroup=manager \
  --working-directory=/opt/Wisp --setenv=PATH=/usr/local/bin:/usr/sbin:/usr/bin \
  /opt/Wisp/Tests/Finegraintest.py --headless --check
```

1. `--headless --check` 生成矩阵、验证普通用户 cgroup 委派、PSI、采集器基础向量和 logind 锁。
2. 将末尾的 `--check` 换为 `--check-ready`，按提示在终端完成 `wisp` 的 sudo 认证。它短跑一次以验证调度探针采集及卸载，并逐个加载、卸载三种 SCX。确认结束后 `sched_ext/state` 恢复为 `disabled`。
3. 就绪检查通过后，去掉 `--check-ready` 启动正式矩阵。完整矩阵是 72 批、每批 3 轮、每轮 4 策略，共 864 次。前后台同时运行 30 秒，每次冷却 30 秒，批间另休息 45 秒。负载和等待至少约 15 小时 17 分钟。
4. 保留 `Bench/Mixbench/bench/results/finegraintest/` 下整批目录。按批次、轮次、调度器关联 `summary.csv`、生效配置和逐次的 `finegrain-workload.csv`、状态与元数据。

正式矩阵的前台 worker 和后台线程各取 4、8、14，目标 RPS 为 250 到 2000、步长 250。前台 p99 上限 30 ms，目标 RPS 容差 ±2%，后台 `cpu-max-prime=20000`。采样周期约 1 秒，`runqueue_verified=false`。无温度传感器时记为空，保留定时冷却，避免把虚拟温度混入报告。硬件和宿主负荷会影响时序与吞吐，虚拟机与裸机数据分开比较。

默认 `mixtest.json` 通过 `/usr/local/bin/scx_bpfland` 使用已启用的正式版。测试配置内容保持原哈希；程序版本通过二进制哈希区分。故障原因、安装备份和验证记录见 [bpfland 故障与兼容版本](BPFLAND.md)。本节的固定 Wisp 基线提供完整矩阵入口；当前工作树按小时分组的用法见 [Tests 说明](../../Tests/README.md)。

## 5. 已核验的复现范围

- 对照源码归档核验了实际构建树内的 91,188 个归档常规文件，内容一致。在来宾从原始 tar 干净解包，应用附件的内核配置并运行 `olddefconfig` 后，配置逐字节一致，`kernelrelease` 为 `6.18.66-wisp618`。在当前内核中核对了 PSI、cgroup v2、BTF 和实际调度器加载能力。
- 在来宾新建干净克隆，检出固定提交，应用附件补丁，重建 schbench 和 Collector，再跑 `--headless --check`。通过 **72 批、864 次**的配置预检。
- 原来宾运行过独立的 eBPF 探针检查，得到 4 项调度指标并确认 5 个探针卸载。三种 SCX 1.1.4 曾在新内核初次核验中实际加载并卸载。
- **bpfland 故障及处理**。原 `c8ab7bd` 版本在切换后触发 Arena 访问错误，已定位到它的 `dsq_vtime` 地址缓存对当前内核字段清理行为的依赖。正式版 `e7b3a21` 已启用为 `/usr/local/bin/scx_bpfland`，原程序备份在 `/opt/wisp-schedulers/backups/scx_bpfland-c8ab7bd-original`。
- 正式版完成 9 次顺序加载，其中 bpfland 5 次；普通用户 `wisp` 下的三组 30 秒混合负载均完整结束，调度器持续 enabled，卸载后退出 0 并恢复 disabled。启用默认路径后，又用原 `mixtest.json` 调用现有 `scheduler_preflight()`，依次核验 lavd、bpfland、rusty 的加载和卸载，监督进程退出 0。控制器检查由 root 发起，普通用户 cgroup 委派与 Collector 的完整就绪检查仍应按第 4 节运行。
- 来宾用默认调度器做了 30 秒短测，前 4 / 后 4 / 250 RPS，实测 250 RPS、请求 p99 10.416 ms、后台 5705.53 events/s。该记录是功能校验，正式比较需重新生成完整矩阵。
- 本次记录未在一台全新的 openEuler 虚拟机完成从 ISO 到 864 次的整链重放。未逐字节复建启动镜像或 SCX 二进制。原始 SCX 制品已随包固定。构建时间、路径、模块签名及 initramfs 生成环境均可能改变制品哈希。已验证的内核配置及附件哈希用于审计，评委应实际执行就绪检查后再启动矩阵。

### 当前环境产物 SHA-256

| 产物 | SHA-256 |
| --- | --- |
| `linux-6.18.66.tar.xz` | `ec20b4abccab56c0656ae93aa869d650b3436edb6a88cf557b66fb44911811a9` |
| `/boot/config-6.18.66-wisp618` | `4743530ef772e0466a92902705dada3c0023311df385526874d608bd6c6e8fb5` |
| `vmlinuz-6.18.66-wisp618` | `c8660d4573b6227c5235344f214d8c408c1523166732970ad0dbcfe9027b178f` |
| `initramfs-6.18.66-wisp618.img` | `ffb12f9fae2ab53d58248ce41a48a478cf8e4c95a7e69239413c4c998f42c023` |
| `scx_lavd` | `49889c8925ce3373fc50c3560feddb72d61e858004408e205d3190d0dd61ddb6` |
| `scx_bpfland`（当前正式版） | `a6db9743fa48b541d105ec56938fc2f6d75cf8f344ae7ea5992430db98b2de37` |
| `scx_bpfland`（历史故障版本） | `1832fd8de360ada90b6b1f2f780f60416bb19ac2135ed6ac3f969660cdca6885` |
| `scx_rusty` | `afc958f880588a4f13b213ca97dd43b814332b90048f28199623d17ae8c0cfd7` |
| `schbench` | `5f378cab3d6a6b7d6c79398bca81128979852b34eb527411c73dcd1d1cd1f132` |
| `scheduler.bpf.o` | `938f7d810dc571498816e5654cbdc090f5d97d46111c94ab40f52efe1cb765fd` |
