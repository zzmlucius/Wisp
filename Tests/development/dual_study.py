"""Refit both pressure heads on boundary development runs, then rehearse on real epochs."""
import argparse
from dataclasses import asdict, replace
from math import isclose
from pathlib import Path
from statistics import median

from Agent.Model.features import UnusableWindow, read_json, write_json
from Agent.Model.outcomes.dual_pressure import DualPressure, PressureHead, short_vector
from Agent.Model.outcomes.models import LocalPressure
from Agent.Model.outcomes.replay import runtime_action
from Agent.Model.pairwise.prepare_pairwise import observed_window
from Agent.Model.policy import freeze, load_frozen
from Agent.Model.predictor import DUAL_FORMAT, OutcomePredictor

from Tests.development.boundary_study import CHECKS, development, partitions, representatives
from Tests.calibration.calibration import combine
from Tests.competition import selection, contract
from Tests.development.policy_report import read_stage
from Tests.development.review_rebase import select_blocks
from Tests.development.stage_evaluation import point_name
from Tests.calibration.transition_report import audit_all
from Tests.preload.window_replay import compare


def short_row(row, raw, obs):
    ticks, bounds = raw
    vectors = []
    for i in range(2, len(ticks)+1):
        try:
            v, _ = short_vector(row.current, ticks[i-2:i], obs, bounds)
            vectors.append(v)
        except UnusableWindow:
            continue
    if not vectors:
        raise ValueError(f"No usable short windows in {row.run_id}")
    return replace(row, vector=[median(c) for c in zip(*vectors, strict=True)])


def fit(train, short, long, ref):
    obs = ref.schema['observation']
    args = obs['feature_names'], len(ref.environment['cpus'])
    a, b = ([table[r.run_id] for r in train] for table in (short, long))
    return DualPressure(PressureHead(a, *args), PressureHead(b, *args), ref.schema, ref.environment)


def validation(rows, short, long, raw, reference, attempts):
    ref = reference.predictor
    meta = read_json(reference.directory / 'model_metadata.json')
    results = []
    for split in CHECKS:
        for fold, train, held in partitions(rows, split):
            dual = fit(train, short, long, ref)
            prior = LocalPressure([long[r.run_id] for r in train], dual.long.names, len(ref.environment['cpus']))
            baseline = OutcomePredictor(prior, ref.schema, 'local-pressure', meta)
            for model in (baseline, dual):
                for row in held:
                    choice = runtime_action(model, reference.mapping, row.current, raw[row.run_id])
                    target = choice['target']
                    delay = choice['first_ready_s']
                    supported = choice['scored_windows'] > choice['unsupported_windows']
                    after = row.passed if target == row.current else bool(row.targets[target].candidate_score)
                    results.append(dict(split=split, fold=fold, run=row.run_id, model=model.model_name,
                                        point=point_name(attempts[row.run_id]), current=row.current,
                                        before=row.passed, after=after, target=target, delay_s=delay,
                                        supported=supported))
    return results


def same_pair(row, saved):
    # The Fedora and guest Python builds can sum rate estimates differently.
    tolerance = {'net_events_est': 1e-8, 'back_loss_s_est': 1e-10}
    return row.keys() == saved.keys() and all(
        isclose(value, saved[k], rel_tol=0, abs_tol=tolerance[k]) if k in tolerance
        else type(value) is type(saved[k]) and value == saved[k] for k, value in row.items())


def costs(root, binding, mapping):
    report = combine(root/'sampling', [root/'transitions'], expected_policy_id=binding['source_policy_id'])
    if report != read_json(root/'calibration/report.json') or binding['sample_interval_ms'] != 1000:
        raise ValueError("标定报告或采集间隔不符")
    _, _, rebuilt, errors, missing = audit_all(root/'transitions')
    pairs = read_json(root/'transitions/report.json')['pairs']
    if (errors or missing or len(rebuilt) != len(pairs)
            or not all(same_pair(r, p) for r, p in zip(rebuilt, pairs))):
        raise ValueError('切换原始记录未通过复核，不能导出切换成本')
    out = {}
    for direction in ('default->scx_lavd', 'scx_lavd->default'):
        # Only use repeated *beneficial* destinations, not an average including
        # deliberately harmful changes. The measured loss already includes setup.
        selected = [r for r in pairs if r['direction'] == direction and r['horizon_s'] == mapping.horizon_s]
        groups = [[r for r in selected if r['point'] == p] for p in binding['points']]
        wins = [g for g in groups if len(g) >= 3 and sum(r['net_win'] for r in g) > len(g)/2]
        if len(wins) != 1:
            raise ValueError('没有唯一且可重复获益的目标负载')
        out[direction] = dict(front_loss_s=median(r['front_loss_s'] for r in wins[0]),
                              back_loss_s=median(r['back_loss_s_est'] for r in wins[0]))
    return replace(mapping, switch_costs=out)


def study(archive, reference, calibration, out):
    if out.exists():
        raise ValueError(f'请使用新目录 {out}')
    folders = select_blocks(archive)
    original = load_frozen(reference)
    rows, _, traces, attempts, quality = development(folders, [original])
    binding = selection.selected(calibration)
    prior = load_frozen(calibration/'policy')
    if prior.mapping != original.mapping or prior.predictor.environment != original.predictor.environment:
        raise ValueError('标定基线与开发环境不符')
    obs = prior.predictor.schema['observation']
    _, _, cfgs, _ = read_stage(folders, allow_blind=False)
    raw = {r.run_id: observed_window(folders[0].parent/r.run_id, cfgs[r.config_id], obs) for r in rows}
    short = {r.run_id: short_row(r, raw[r.run_id], obs) for r in rows}
    long = {r.run_id: r for r in representatives(rows, traces)}
    dual = fit(rows, short, long, prior.predictor)
    if dual.long.to_portable() != prior.predictor.model.to_portable():
        raise ValueError('五秒窗未复现标定基线')
    # All folds use the original mapping. Full-development calibration must not leak into held groups.
    checks = validation(rows, short, long, raw, prior, attempts)
    calibrated = costs(calibration, binding, prior.mapping)
    folder = out/'training'
    folder.mkdir(parents=True)
    ids = sorted({r.config_id for r in rows})
    write_json(folder/'model.json', dual.to_portable())
    write_json(folder/'feature_schema.json', dual.schema)
    write_json(folder/'model_metadata.json', dict(model_name=dual.model_name, serialization=DUAL_FORMAT,
               view='main', features='pressure', task='outcomes', environment=dual.environment,
               training_config_ids=ids, archive_config_ids=sorted(cfgs), training_rows=len(rows),
               training_windows=dict(samples=[2, 5], aggregation='median_per_run'), archive=archive))
    write_json(out/'mapping.json', asdict(calibrated))
    key = freeze(folder, out/'policy', mapping_path=out/'mapping.json')
    candidate = load_frozen(out/'policy')
    replay = compare(calibration, candidate)
    unpriced = compare(calibration, replace(candidate, mapping=prior.mapping))
    data = dict(scope='development', split_mapping=asdict(prior.mapping), policy_id=key, calibration=binding, quality=quality,
                held=checks, replay=replay, unpriced=unpriced['results'][-1])
    write_json(out/'development.json', data)
    print('冻结协议', contract.create(out)['id'])
    print('开发候选', key, '代价', calibrated.switch_costs)
    for split in CHECKS:
        for name in ('local-pressure', 'dual-pressure'):
            part = [r for r in checks if r['split'] == split and r['model'] == name]
            print(split, name, '达标', sum(r['after'] for r in part), '/', len(part),
                  '误伤', sum(r['before'] and not r['after'] for r in part),
                  '无支持', sum(not r['supported'] for r in part))
    for label, item in zip(('原策略', '双窗未扣费', '双窗扣费'), [replay['results'][0], data['unpriced'], replay['results'][1]]):
        print(label, 'B', item['matched_B'], item['median_B_s'], '其他变化',
              [(r['block'], r['phase'], r['status'], r['target']) for r in item['records'] if r['status'] != 'matched'])


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--archive', default='night1.wXmuQLQn')
    parser.add_argument('--reference', type=Path, default=Path('TestData/models/night1.Lz0E9F7Q/policy-rehearsal/local-pressure'))
    parser.add_argument('--calibration', type=Path, default=Path('TestData/overnight/calibration.0rAF1i92'))
    parser.add_argument('--output', dest='out', type=Path, required=True)
    study(**vars(parser.parse_args()))
