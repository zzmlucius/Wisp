"""Read-only guest checks. Stream over the existing SSH session before uploading."""
# Reject incompatible guest environments before uploading a batch or acquiring scheduler ownership.
import os
from pathlib import Path
import shutil
import sys


def check():
    kernel = os.uname().release
    if kernel != '6.18.66-wisp618':
        raise SystemExit(f'当前内核为 {kernel}。请重启来宾，在 GRUB 选择 6.18.66-wisp618。')
    if 'openEuler 24.03 (LTS-SP3)' not in Path('/etc/os-release').read_text():
        raise SystemExit('需要 openEuler 24.03 LTS-SP3。')
    if os.sched_getaffinity(0) != set(range(14)):
        raise SystemExit('来宾需提供 CPU 0–13。')
    # Existing guests may still have the original installation layout.
    for prefix in ('/opt/Wisp/Tests', '/opt/Wisp'):
        build = Path(prefix)/'Bench/Schbench/bench/build'
        if shutil.which(str(build/'schbench')):
            if not (build/'provenance.json').is_file():
                raise SystemExit(f'缺少 {build}/provenance.json')
            break
    else:
        raise SystemExit('来宾需先运行 Tests/Bench/Schbench/build-schbench')
    for tool in ('gcc', 'make', '/usr/bin/sysbench'):
        if not shutil.which(tool):
            raise SystemExit(f'来宾缺少可执行文件 {tool}')
    if sys.flags.no_site:
        raise SystemExit('来宾 Python 禁用了系统包目录，请移除大写 -S。')
    try:
        import gi
        gi.require_version('Gio', '2.0')
        from gi.repository import Gio, GLib
    except (ImportError, ValueError) as exc:
        raise SystemExit(f'来宾 {sys.executable} 加载防休眠依赖 gi/Gio 失败，{exc}') from exc
    print(f'来宾预检通过，内核 {kernel}，已加载 {Gio.__name__} 和 {GLib.__name__}。')


if __name__ == '__main__':
    check()
