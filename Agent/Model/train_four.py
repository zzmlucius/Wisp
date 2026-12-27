"""Rebuild the four-way weights from the original development queues only."""
# Only the named development archives may contribute examples to the released model banks.
import argparse
from collections import defaultdict
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory

from Agent.Model.features import POLICIES, UnusableWindow, read_json, write_json
from Agent.Model.four import BANKS, DIRECTORY, ROOT, load
from Agent.Model.outcomes.dataset import Example, targets
from Agent.Model.outcomes.dual_pressure import DualPressure, PressureHead, short_vector
from Agent.Model.outcomes.replay import rolling_windows
from Agent.Model.pairwise.prepare_pairwise import observed_window, read_attempts
from Agent.Model.policy import identity
from Tests.stage_report import block_rows, summarize

ARCHIVES = ROOT / 'TestData/overnight'
STAGES = {'boundary': ('night1.wXmuQLQn', ('boundary',)),
          'coarse': ('night1.Lz0E9F7Q', ('pilot', 'coarse'))}
HISTORY = '3abdd04aafd6212c4496112b83e5c433af3e974c38418cfdcaaf9ca77b21c7b0'


# The fixed allowlist prevents later evaluation archives from entering a model rebuild.
def sources(name):
    """Use a fixed allowlist. Never discover queues by scanning the results tree."""
    if name == 'historical':
        root = (ROOT / 'TestData/historical').resolve()
        if sha256((root / 'round-results.csv').read_bytes()).hexdigest() != HISTORY:
            raise ValueError('历史开发索引发生变化')
        configs, attempts = read_attempts(root)
        yield root, configs, {uid: a for uid, a in attempts.items() if a['case'] == 'mixed'}
        return
    archive, stages = STAGES[name]
    root = (ARCHIVES / archive / 'queues').resolve()
    if read_json(root.parent / 'status.json')['status'] != 'completed':
        raise ValueError(f'未完成的开发归档 {archive}')
    for stage in stages:
        configs, attempts, speeds = {}, {}, []
        for i in (1, 2):
            folder = root / f'{stage}-block-{i:02}'
            plan = read_json(folder / 'group.json')
            if plan['stage'] != stage or plan['block'] != i:
                raise ValueError('开发阶段不匹配')
            settings, rows = read_attempts(root, rows=block_rows(folder, plan))
            anchors, complete, total = summarize(root, rows)
            if len(complete) < .7 * total or len(anchors) != 2 or not all(anchors):
                raise ValueError(f'{folder} 四方可比率低于 70% 或对照缺失')
            speeds.extend(anchors)
            configs.update(settings)
            attempts.update(rows)
        if max(speeds) > 1.10 * min(speeds):
            raise ValueError(f'{stage} 纯后台对照相差超过 10%')
        yield root, configs, attempts


# Summarize overlapping windows per run so long traces do not receive extra training weight.
def vectors(root, config, row, obs):
    """Represent each run once per head, independent of how many windows overlap."""
    samples, bounds = observed_window(root / row['run_id'], config, obs)
    long = [w[0] for w in rolling_windows(row['scheduler'], samples, obs, bounds) if w is not None]
    short = []
    for end in range(2, len(samples) + 1):
        try:
            v, _ = short_vector(row['scheduler'], samples[end-2:end], obs, bounds)
            short.append(v)
        except UnusableWindow:
            continue
    if not long or not short:
        raise UnusableWindow('缺少可用观测窗口')
    return tuple([median(col) for col in zip(*windows, strict=True)] for windows in (short, long))


# Keep complete matched rounds together when constructing the three directional labels.
def train_bank(name, schema, environment):
    obs = schema['observation']
    short, long, ids = [], [], set()
    total = 0
    for root, configs, attempts in sources(name):
        rounds = defaultdict(dict)
        for row in attempts.values():
            cfg = configs[row['config_id']]
            if dict(kernel=cfg['kernel'][2], os_release=cfg['os_release'], cpus=cfg['cpus']) != environment:
                raise ValueError(f"训练环境不一致 {row['run_id']}")
            if row['case'] != 'mixed':
                continue
            if row['latency_limit_us'] != 30000 or float(row['rps_tolerance']) != .02:
                raise ValueError('前台目标不一致')
            total += 1
            rounds[row['batch_id'], row['round']][row['scheduler']] = row
        for group in rounds.values():
            if set(group) != set(POLICIES):
                raise ValueError('调度器组不完整')
            if any(row['strict_front_met'] is None for row in group.values()):
                continue
            # A missing window invalidates the entire matched round, never just one arm.
            try:
                views = [vectors(root, configs[r['config_id']], r, obs) for r in group.values()]
            except (FileNotFoundError, UnusableWindow):
                continue
            for row, (fast, slow) in zip(group.values(), views, strict=True):
                ids.add(row['config_id'])
                sample = Example(row['run_id'], row['config_id'], row['scheduler'], fast,
                                 row['strict_front_met'], targets(row, group), row['queue'])
                short.append(sample)
                long.append(replace(sample, vector=slow))
    if not short or len({r.run_id for r in short}) != len(short):
        raise ValueError(f'{name} 缺少可比数据或存在重复运行')
    args = obs['feature_names'], len(environment['cpus'])
    model = DualPressure(PressureHead(short, *args), PressureHead(long, *args), schema, environment)
    meta = dict(view='main', features='pressure', environment=environment, training_config_ids=sorted(ids),
                source='TestData' if name == 'historical' else STAGES[name][0], mixed=total,
                used=len(short), configs=len(ids), directed_pairs=3*len(short))
    return dict(metadata=meta, weights=model.to_portable())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=ROOT / 'TestData/models/four-study')
    folder = parser.parse_args().output.resolve()
    if folder.exists():
        parser.error('请使用新目录，保留已有候选')
    # Preserve the development schema and initial mapping. Refit every bank.
    template = DIRECTORY / 'four.json'
    environment = load(template).predictor.environment
    settings = read_json(template)
    expected = settings.pop('policy_id')
    settings['banks'] = {name: train_bank(name, settings['schema'], environment) for name in BANKS}
    key = identity(settings)
    if key != expected:
        raise ValueError(f'开发模型重建结果与原快照不一致 {key}')
    folder.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=folder.parent) as tmp:
        stage = Path(tmp) / 'candidate'
        stage.mkdir()
        write_json(stage / 'four.json', dict(policy_id=key, **settings))
        load(stage / 'four.json')
        stage.rename(folder)
    print(key, folder)


if __name__ == '__main__':
    main()
