"""查询 openEuler 队列或取回一次训练采集、最终泛化测试的结果。"""
# Fetch into a new local directory so a repeated retrieval cannot overwrite original evidence.
import argparse
import os
from pathlib import Path
import re
import subprocess
import tempfile

if __package__:
    from .origins import annotate
else:
    from origins import annotate


ROOT = Path(__file__).resolve().parents[1]
REMOTE = '/opt/Wisp/bench/overnight'
SSH = ['ssh', '-o', 'ServerAliveInterval=30', '-o', 'ServerAliveCountMax=6']


def guest_address():
    return os.environ.get('WISP_GUEST') or 'root@192.168.122.220'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('status', 'fetch'))
    parser.add_argument('run', nargs='?', help='night1.XXXXXXXX 或 showcase.XXXXXXXX')
    args = parser.parse_args()
    guest = guest_address()
    if args.action == 'status':
        if args.run:
            parser.error('status 不需要额外参数')
        command = f'''cd {REMOTE} || exit 1
for d in night1.*/output showcase.*/output; do
    test -f "$d/status.json" || continue
    echo "=== $d ==="
    cat "$d/status.json"
    test ! -f "$d/summary.txt" || tail -n 4 "$d/summary.txt"
    echo "取回命令  python3 Tests/after_night1.py fetch ${{d%/output}}"
done'''
        return subprocess.call([*SSH, '--', guest, command])
    if not re.fullmatch(r'(night1|showcase)\.[a-zA-Z0-9_]{8}', args.run or ''):
        parser.error('fetch 需要 status 中列出的完整目录名')
    dest = ROOT / 'TestData/overnight' / args.run
    if dest.exists():
        parser.error(f'结果已存在，拒绝覆盖 {dest}')
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
        folder = f'{args.run}/output'
        socket = os.environ.get('WISP_SSH_CONTROL')
        options = (['-B', '-o', f'ControlPath={socket}', '-o', 'ConnectTimeout=15',
                    '-o', 'ServerAliveInterval=30', '-o', 'ServerAliveCountMax=6'] if socket else [])
        code = subprocess.call(['scp', *options, '-r', '--', f'{guest}:{REMOTE}/{folder}', tmp])
        if code:
            return code
        (Path(tmp) / Path(folder).name).rename(dest)
    annotate(dest)
    print('结果目录', dest)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
