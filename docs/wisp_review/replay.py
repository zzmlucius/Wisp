"""Read-only Wisp review. Run from repository root with python -m docs.wisp_review.replay.

Compares static outcomes, never loads a scheduler. The early/late split is an
exploratory diagnostic specific to the December TestData archive.
"""
import argparse
from collections import Counter, defaultdict
from pathlib import Path
from statistics import mean, median

import numpy as np
from sklearn.ensemble import RandomForestClassifier, RandomForestRegressor

from Agent.Model.data.records import observation, read_csv
from Agent.Model.features import POLICIES, UnusableWindow, read_json, window_vector
from Agent.Model.pairwise.rules import candidate_vector, recommendation
from Agent.Model.pairwise.train_pairwise import (
    PARAMETERS, fit, interval, load_features, read_evidence, score_windows,
)

DEFAULT, LAVD, BPFLAND, RUSTY = POLICIES
SPLIT = '20261208T081038'


def round_key(r):
    return r['config_id'], r['batch_id'], r['round']


def audit(runs, raw):
    capacity = defaultdict(list)
    for r in runs.values():
        a = read_json(raw / r['run_id'] / 'attempt.json')
        cpu = a['execution']['children']['back']['resources']['cpu_time_s']
        capacity[r['queue']].append(a['back_native']['total_events'] / cpu)
    print('Queue, n, background events per CPU second (min/median/max)')
    for q in sorted(capacity):
        values = capacity[q]
        print(q, len(values), *[round(f(values), 1) for f in (min, median, max)])
    for late in (False, True):
        data = [v for q, values in capacity.items() if (q >= SPLIT) == late for v in values]
        print('late' if late else 'early', len(data), min(data), median(data), max(data))


def windows_by_size(runs, raw, spec):
    """Use only the exact trailing chunk. No carrying over stale observations."""
    result = {n: {} for n in (1, 3, 5, 8)}
    for uid, r in runs.items():
        samples, bounds = observation(raw / uid, spec)
        for n in result:
            schema = {**spec, 'window': dict(spec['window'], samples=n, duration_s=n)}
            series = []
            for end in range(n, len(samples) + 1):
                chunk = samples[end - n:end]
                if not 0.7 * n <= sum(x.dt_s for x in chunk) <= 1.3 * n:
                    continue
                try:
                    vec, (_, right) = window_vector(r['scheduler'], chunk, schema, bounds=bounds)
                except UnusableWindow:
                    continue
                series.append(dict(run_id=(uid, end), current_policy=r['scheduler'],
                                   elapsed=(right - bounds[0]) / 1e9, vector=vec))
            if not series:
                raise ValueError(f'No {n}s window for {uid}, compare on a common subset')
            result[n][uid] = series
    return result


def filtered(series, scores, alpha, votes):
    """Shadow decisions with contiguous evidence. No feedback after a recommendation."""
    last_index, state, previous, streak = None, {}, None, 0
    policy = series[0]['current_policy']
    for w in series:
        uid, index = w['run_id']
        if last_index != index - 1:
            state, previous, streak = {}, None, 0
        raw = scores[uid, index]
        state = {p: alpha * x + (1 - alpha) * state.get(p, x)
                 for p, x in raw.items() if x is not None}
        pick = recommendation(policy, state)[0]
        streak = streak + 1 if pick == previous else 1
        previous, last_index = pick, index
        yield index, w['elapsed'], pick if streak >= votes else policy


def pair_study(runs, pairs, schema, windows, folds, filters):
    picks = defaultdict(dict)
    changes, edges, changed_runs = Counter(), Counter(), Counter()
    exit_lavd, lavd_windows = Counter(), Counter()
    for f in sorted(set(folds.values())):
        training = [dict(p, vector=candidate_vector(windows[p['run_id']][0]['vector'],
                                                   p['candidate_policy']))
                    for p in pairs if folds[p['config_id']] != f]
        model = fit(training, schema, 'forest')
        held = [uid for uid, r in runs.items() if folds[r['config_id']] == f]
        scores = score_windows(model, [w for uid in held for w in windows[uid]])
        for uid in held:
            current = runs[uid]['scheduler']
            for name, alpha, votes in filters:
                seq = list(filtered(windows[uid], scores, alpha, votes))
                # Exclude first pending -> confirmed transitions at startup/after a gap.
                adjacent = [(seq[i - 1], seq[i]) for i in range(votes, len(seq))
                            if seq[i][0] - seq[i - votes][0] == votes]
                if current == LAVD:
                    exit_lavd[name] += sum(p != current for _, _, p in seq)
                    lavd_windows[name] += len(seq)
                count = sum(a[2] != b[2] for a, b in adjacent)
                changes[name] += count
                edges[name] += len(adjacent)
                changed_runs[name] += int(count > 0)
                # Compare each method at its first opportunity to act.
                early = seq[:votes]
                available = len(early) == votes and early[-1][0] - early[0][0] == votes - 1
                picks[name][uid] = early[-1][2] if available else current
    for name in picks:
        print(name, 'flips/adjacent:', changes[name], edges[name], 'runs with flip:', changed_runs[name],
              'leave LAVD/windows:', exit_lavd[name], lavd_windows[name],
              'first destinations when switching:', dict(Counter(p for uid, p in picks[name].items()
                                                          if p != runs[uid]['scheduler'])))
    return picks


def delta_policy(runs, matrix, vectors, folds):
    """One regression per challenger, using strict pass(B)-pass(A) in {-1,0,1}.

    Observations come only from A. No technical failure labels or throughput
    objective in this diagnostic. The margin is fixed, not optimized.
    """
    estimates = defaultdict(dict)
    for f in sorted(set(folds.values())):
        for b in POLICIES:
            train, test, targets = [], [], []
            for uid, r in runs.items():
                if r['scheduler'] == b:
                    continue
                if folds[r['config_id']] == f:
                    test.append(uid)
                elif b in matrix[round_key(r)]:
                    other = matrix[round_key(r)][b]
                    train.append(uid)
                    targets.append(int(other['strict_front_met']) - int(r['strict_front_met']))
            counts = Counter(runs[u]['config_id'] for u in train)
            weights = [1 / counts[runs[u]['config_id']] for u in train]
            model = RandomForestRegressor(**PARAMETERS['forest'])
            model.fit([vectors[u] for u in train], targets, sample_weight=weights)
            for uid, score in zip(test, model.predict([vectors[u] for u in test]), strict=True):
                estimates[uid][b] = float(score)
    return {uid: recommendation(r['scheduler'], estimates[uid], threshold=0.10)[0]
            for uid, r in runs.items()}


def strict_winner(runs, matrix, vectors, folds):
    """Direct four-class control. Never relax the SLO or impute a failed action.

    On complete training rounds, label a unique pass or a strict throughput
    leader among passers. Exclude ambiguous rounds only from training.
    """
    winners = {}
    for key, group in matrix.items():
        if len(group) < len(POLICIES):
            continue
        feasible = sorted((r for r in group.values() if r['strict_front_met']),
                          key=lambda r: r['back_events_s'], reverse=True)
        if len(feasible) == 1 or (feasible and feasible[0]['back_events_s'] * 100 > feasible[1]['back_events_s'] * 105):
            winners[key] = feasible[0]['scheduler']
    picks = {}
    for f in sorted(set(folds.values())):
        train = [u for u, r in runs.items() if folds[r['config_id']] != f and round_key(r) in winners]
        test = [u for u, r in runs.items() if folds[r['config_id']] == f]
        counts = Counter(runs[u]['config_id'] for u in train)
        model = RandomForestClassifier(**PARAMETERS['forest'])
        model.fit([vectors[u] for u in train], [winners[round_key(runs[u])] for u in train],
                  sample_weight=[1 / counts[runs[u]['config_id']] for u in train])
        for u, scores in zip(test, model.predict_proba([vectors[u] for u in test]), strict=True):
            best = np.flatnonzero(scores == max(scores))
            picks[u] = str(model.classes_[best[0]]) if len(best) == 1 else runs[u]['scheduler']
    print('Strict winner labeled rounds, configs', len(winners), len({key[0] for key in winners}),
          dict(Counter(winners.values())))
    return picks


def compare(runs, matrix, choices, ids, baseline=LAVD):
    """One vote per config. Missing outcomes count as failures only for sensitivity."""
    print('n =', len(ids), ' configs =', len({runs[u]['config_id'] for u in ids}))
    print('method | pass count | macro % | delta vs', baseline,
          '(pp, 95% config bootstrap) | missing | changes | rescued | harmed | common pass n, median back % vs baseline')
    for name, decisions in choices.items():
        by_cfg = defaultdict(list)
        count = missing = changes = rescued = harmed = 0
        back = []
        for u in ids:
            r = runs[u]
            group = matrix[round_key(r)]
            dest = decisions[u]
            other = group.get(dest)
            ref = group.get(baseline)
            met = int(other is not None and other['strict_front_met'])
            ref_met = int(ref is not None and ref['strict_front_met'])
            by_cfg[r['config_id']].append((met, met - ref_met))
            count += met
            missing += other is None
            changes += dest != r['scheduler']
            rescued += met and not r['strict_front_met']
            harmed += not met and r['strict_front_met']
            if met and ref_met:
                back.append(float(other['back_events_s'] / ref['back_events_s'] - 1) * 100)
        rates, deltas = np.array([np.mean(by_cfg[k], axis=0) for k in sorted(by_cfg)]).T * 100
        print(name, count, round(mean(rates), 2), round(mean(deltas), 2), np.round(interval(deltas.tolist()), 2),
              missing, changes, rescued, harmed, len(back), round(median(back), 2) if back else None)


def transitions(runs, matrix, choices, complete):
    """Count missed recoveries by current scheduler, with all actions observable."""
    for policy in POLICIES:
        rows = [u for u in complete if runs[u]['scheduler'] == policy]
        possible = [u for u in rows if not runs[u]['strict_front_met']
                    and any(a['strict_front_met'] for a in matrix[round_key(runs[u])].values())]
        for name in ('forest_S', 'delta_main', 'delta_cgroup'):
            selected = choices[name]
            recovered = sum(matrix[round_key(runs[u])][selected[u]]['strict_front_met'] for u in possible)
            print(policy, name, 'rescued / possible', recovered, len(possible),
                  'destinations', dict(Counter(selected[u] for u in rows)))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data', type=Path, default=Path('TestData'))
    parser.add_argument('--dataset', type=Path, default=Path('Agent/Model/results/pairwise/dataset'))
    parser.add_argument('--eval', type=Path, default=Path('Agent/Model/results/pairwise/evaluation'))
    args = parser.parse_args()
    PARAMETERS['forest']['n_jobs'] = 1
    ds = args.dataset
    mixed = {k: v for k, v in read_evidence(ds).items() if v['case'] == 'mixed'}
    runs = {k: v for k, v in mixed.items() if not v['main_window_issue'] and v['strict_front_met'] is not None}
    matrix = defaultdict(dict)
    for r in mixed.values():
        if r['strict_front_met'] is not None:
            matrix[round_key(r)][r['scheduler']] = r
    print('Mixed attempts / technical failures / timing failures / valid / strict pass',
          len(mixed), sum(not r['technical_valid'] for r in mixed.values()),
          sum('计时预算' in r['technical_error'] for r in mixed.values()),
          sum(r['valid'] == 'True' for r in mixed.values()),
          sum(r['strict_front_met'] is True for r in mixed.values()))
    print('Failures by policy', dict(Counter(r['scheduler'] for r in mixed.values() if not r['technical_valid'])))
    audit(runs, args.data)
    folds = read_json(ds / 'folds.json')['mixed']
    cohort = {r['config_id']: int(r['queue'] >= SPLIT) for r in runs.values()}
    assert all(cohort[r['config_id']] == int(r['queue'] >= SPLIT) for r in runs.values())
    schema = read_json(ds / 'main/feature_schema.json')
    pairs = [p for p in read_csv(ds / 'main/pairs.csv') if p['case'] == 'mixed' and p['tier'] == 'S']
    windows = windows_by_size(runs, args.data, schema['observation'])
    choices = {p: dict.fromkeys(runs, p) for p in POLICIES}
    choices['keep'] = {u: r['scheduler'] for u, r in runs.items()}
    for row in read_csv(args.eval / 'heldout_replay.csv'):
        if row['method'] in ('forest_S', 'forest_SMR', 'forest_multiclass', 'tree_S', 'policy_S', 'forest_SMR_cgroup'):
            assert folds[row['config_id']] == int(row['fold'])
            choices.setdefault(row['method'], {})[row['run_id']] = row['recommended_policy']
    for n, data in windows.items():
        print('window length:', n, 'median/p95 first valid time:',
              np.round(np.percentile([s[0]['elapsed'] for s in data.values()], [50, 95]), 2))
        filters = [(f'S{n}', 1, 1)]
        if n == 5:
            filters.extend([('ema', 0.4, 1), ('two', 1, 2), ('ema_two', 0.4, 2)])
        choices.update(pair_study(runs, pairs, schema, data, folds, filters))
    if choices['forest_S'] != choices.pop('S5'):
        raise ValueError('5s predictions differ from the saved OOF run')
    choices.update(pair_study(runs, pairs, schema, windows[5], cohort, [('S_cross', 1, 1)]))
    for variant in ('main', 'cgroup'):
        spec = read_json(ds / variant / 'feature_schema.json')['observation']
        vectors = {r['run_id']: r['vector'] for r in load_features(ds / variant / 'windows.csv', spec['feature_names'])}
        choices['delta_' + variant] = delta_policy(runs, matrix, vectors, folds)
        choices['delta_cross_' + variant] = delta_policy(runs, matrix, vectors, cohort)
        if variant == 'main':
            choices['strict_winner'] = strict_winner(runs, matrix, vectors, folds)
            choices['strict_winner_cross'] = strict_winner(runs, matrix, vectors, cohort)
            # Low-cost counters vs added host IO/memory and scheduler tracepoints.
            for label, exclude in [('cpu_sched', {'IO_PSI', 'MEM'}), ('cpu', {'IO_PSI', 'MEM', 'SCHED'})]:
                names = spec['feature_names']
                keep = [i for i, name in enumerate(names)
                        if spec['metrics'].get(name, {}).get('source') not in exclude
                        and name != 'cpu_iowait_ratio_stddev']
                subset = {u: [v[i] for i in keep] for u, v in vectors.items()}
                choices['delta_' + label] = delta_policy(runs, matrix, subset, folds)
                choices['delta_cross_' + label] = delta_policy(runs, matrix, subset, cohort)
    complete = [u for u, r in runs.items() if len(matrix[round_key(r)]) == len(POLICIES)]
    cold = [u for u in complete if runs[u]['scheduler'] == DEFAULT]
    transitions(runs, matrix, choices, complete)
    print('Complete rounds, starting in default. Static hindsight pass count:',
          sum(any(x['strict_front_met'] for x in matrix[round_key(runs[u])].values()) for u in cold))
    compare(runs, matrix, choices, cold)
    print('Same rounds vs default')
    core = {k: choices[k] for k in (LAVD, 'forest_S', 'delta_main', 'delta_cgroup')}
    compare(runs, matrix, core, cold, DEFAULT)
    print('All starting in default, missing recommendation outcomes counted as failures')
    compare(runs, matrix, choices, [u for u, r in runs.items() if r['scheduler'] == DEFAULT])
    print('All starting policies, complete rounds')
    compare(runs, matrix, choices, complete)
    print('All starting policies, missing outcomes counted as failures')
    compare(runs, matrix, choices, list(runs))
    for group in (0, 1):
        print('Test cohort:', group, '(cross methods trained only on the opposite cohort)')
        compare(runs, matrix, {k: choices[k] for k in (DEFAULT, LAVD, RUSTY, 'forest_S', 'S_cross',
                                                       'delta_main', 'delta_cross_main', 'delta_cross_cgroup',
                                                       'delta_cross_cpu_sched', 'delta_cross_cpu', 'strict_winner',
                                                       'strict_winner_cross')},
                [u for u in cold if cohort[runs[u]['config_id']] == group])


if __name__ == '__main__':
    main()
