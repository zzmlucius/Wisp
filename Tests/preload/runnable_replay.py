"""Measure sensitivity to the sampling origin using existing 250 ms default-only observations."""
import argparse
from collections import defaultdict
from dataclasses import replace
from pathlib import Path
from statistics import median_low, median

from Agent.Model.features import UnusableWindow, window_vector
from Agent.Model.policy import load_frozen
from Agent.Model.sampling import merge_ticks
from Agent.Switcher.mapping import select
from Agent.Switcher.online import raw_rows
from Tests.competition import plan, response


def compare(folder, policy):
    data = plan.read(folder/'plan.json')
    if data['mode'] != 'observe' or policy.predictor.model_name != 'dual-pressure':
        raise ValueError('需要观察模式采集归档和 dual-pressure 候选')
    obs = policy.predictor.schema['observation']
    result = []
    for block in data['blocks']:
        arm = folder/f"block-{block['id']:02}"/'250'
        meta = plan.read(arm/'workload-meta.json')
        if (meta['interval_ns'] != 250000000 or meta.get('runnable_sampling')
                or plan.read(arm/'result.json')['plan_id'] != plan.identity(data)
                or plan.read(arm/'observation.json')['current'] != 'default'):
            raise ValueError('需要未聚合的 250 ms 默认调度器记录')
        ticks = list(raw_rows(arm, [c['name'] for c in meta['columns']], None))
        periods = response.boundaries(arm, len(block['scenario']))
        for i, (start, end) in enumerate(periods, 1):
            # For each second compare the four possible choices of a single instantaneous
            # sample. Use identical CPU/PSI and identical time boundaries for all choices.
            inside = [t for t in ticks if start <= t.timestamp_monotonic_ns-round(t.dt_s*1e9)
                      and t.timestamp_monotonic_ns < end]
            seconds = []
            for j in range(0, len(inside)-3, 4):
                group = inside[j:j+4]
                if (any(not .125 <= t.dt_s <= .375 for t in group)
                        or any(not 125000000 <= b.timestamp_monotonic_ns-a.timestamp_monotonic_ns <= 375000000
                               for a, b in zip(group, group[1:]))):
                    raise ValueError('采样时钟异常')
                sample = merge_ticks(group, obs['metrics'])
                name = 'runnable_per_cpu'
                if sample.values[name] is None:
                    raise ValueError('缺少队列读数')
                values = [t.values[name] for t in group]
                seconds.append([replace(sample, values=dict(sample.values, runnable_per_cpu=v))
                                for v in [*values, median_low(values)]])
            for j in range(4, len(seconds)):
                windows = list(zip(*seconds[j-4:j+1]))
                try:
                    vectors = [window_vector('default', list(t), obs, bounds=(start, end))[0]
                               for t in windows]
                except UnusableWindow:
                    continue
                support = [not policy.predictor.long.outside('default', v) for v in vectors]
                proposals = [select(policy.predictor.score_actions('default', t, bounds=(start, end)),
                                    policy.mapping)['predicted_policy'] for t in windows]
                result.append(dict(point=block['scenario'][i-1], block=block['id'], phase=i,
                                   snapshot_hits=sum(support[:4]), median_hit=support[4],
                                   snapshot_lavd=proposals[:4].count('scx_lavd'),
                                   median_lavd=proposals[4] == 'scx_lavd',
                                   snapshot_spread=max(v[1] for v in vectors[:4])-min(v[1] for v in vectors[:4]),
                                   median_runnable=vectors[4][1]))
    if not result:
        raise ValueError('没有完整的五秒观察窗口')
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('sampling', type=Path)
    parser.add_argument('--policy', type=Path, default=Path('TestData/models/night1.wXmuQLQn/dual-rc1-rq/policy'))
    args = parser.parse_args()
    groups = defaultdict(list)
    for row in compare(args.sampling, load_frozen(args.policy)):
        groups[row['point']].append(row)
    print('default 历史观察，五秒窗口有重叠。另列双窗模型在平滑、投票和驻留判断前的建议，不能推断切换效果。')
    for point, group in sorted(groups.items()):
        n = len(group)
        print(point, f"快照支持 {sum(r['snapshot_hits'] for r in group)}/{4*n}，"
              f"聚合支持 {sum(r['median_hit'] for r in group)}/{n}，"
              f"四个时点的队列特征极差中位数 {median(r['snapshot_spread'] for r in group):.3f}")
        print(point, f"建议切入 LAVD 的窗口，快照 {sum(r['snapshot_lavd'] for r in group)}/{4*n}，"
              f"聚合 {sum(r['median_lavd'] for r in group)}/{n}")
