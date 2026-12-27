"""Rebind a frozen RC1 policy to a new measurement harness without retraining."""
import argparse
from dataclasses import asdict
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory

from Agent.Model.policy import load_frozen
from Tests.competition import contract, plan

DEFAULT = Path('TestData/models/night1.wXmuQLQn/dual-rc1')
MEASUREMENT = {
    'Tests/Bench/Mixbench/mixbench_runner/worker.py',
    'Tests/Bench/Mixbench/mixbench_runner/collector.py',
    *('Tests/competition/' + name + '.py' for name in ('live', 'recovery', 'response', 'report', 'dashboard')),
}


def original(folder):
    """For offline replay and migration only. Live runs still require contract.selected."""
    item = plan.read(folder/'protocol.json')
    contract.verify(item)
    policy = load_frozen(folder/'policy')
    current = contract.sources()
    changed = {p for p in set(current) | set(item['sources']) if current.get(p) != item['sources'].get(p)}
    if (changed - MEASUREMENT or item['config_id'] != plan.identity(plan.read(contract.CONFIG))
            or policy.policy_id != item['policy_id'] or policy.predictor.model_name != 'dual-pressure'
            or asdict(policy.mapping) != item['mapping'] or policy.interval_ms != item['sample_interval_ms']
            or item['development_id'] != plan.identity(plan.read(folder/'development.json'))):
        raise ValueError('原候选的运行逻辑、模型、配置或开发记录已变化')
    return item


def prepare(source, target):
    parent = original(source)
    if target.exists():
        raise ValueError(f'拒绝覆盖已有候选 {target}')
    with TemporaryDirectory(dir=target.parent) as tmp:
        folder = Path(tmp)/'candidate'
        shutil.copytree(source/'policy', folder/'policy')
        shutil.copy2(source/'development.json', folder)
        item = contract.create(folder)
        if any(item[k] != v for k, v in parent.items() if k not in ('id', 'sources')):
            raise ValueError('新候选改变了原策略或开发协议')
        folder.rename(target)
    return item


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, default=DEFAULT)
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    target = args.output or args.source.with_name(args.source.name + '-window')
    item = prepare(args.source, target)
    print('独立评测候选', target, '策略', item['policy_id'], '基础协议', item['id'])
