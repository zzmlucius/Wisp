"""Identify the producer of a fetched archive without changing its evidence."""
import json
from pathlib import Path


def origin(folder):
    run = folder.name.removesuffix('-review')
    try:
        state = json.loads((folder/'status.json').read_text())
    except (OSError, ValueError):
        state = {}
    study = state.get('study') if isinstance(state, dict) else None
    if run.startswith('showcase.'):
        if study in ('four-retest', 'four-smoke') or (folder/'matrix').is_dir():
            return 'Tests/four.sh', 'Tests/four', '四调度器交接、标定与五方对照'
        if study or (folder/'preload.json').is_file():
            return 'Tests/preload.sh', 'Tests/preload', '双调度器预加载与盲测'
        return 'Tests/night1.sh', 'Tests/competition', '五方闭环对照'
    if run.startswith('calibration.'):
        return 'Tests/night1.sh', 'Tests/calibration', '周期与切换成本标定'
    if run.startswith(('capacity.', 'next.')):
        return 'Tests/after_night1.py', 'Tests', '容量复核与后续采集'
    if run.startswith('night1.'):
        return 'Tests/night1.sh', 'Tests', '分阶段采集'
    return 'Tests/Bench', 'Tests/Bench', '历史混合与编译基准，详见批次原始记录'


def annotate(folder):
    note = folder/'SOURCE.txt'
    if note.exists():
        return
    original = folder.with_name(folder.name.removesuffix('-review'))
    script, source, study = origin(original if original.is_dir() else folder)
    with note.open('x', encoding='utf-8') as out:
        print(study, '测试目录  '+source, '入口  '+script, '批次  '+folder.name, sep='\n', file=out)


if __name__ == '__main__':
    for folder in (Path(__file__).resolve().parents[1]/'TestData/overnight').iterdir():
        if folder.is_dir() and not folder.is_symlink():
            annotate(folder)
