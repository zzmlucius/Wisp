"""Short, counterbalanced blocks for the 14-vCPU openEuler Wisp guest."""
from itertools import product
import random


ANCHOR = (None, 8, None)
FULL_ANCHOR = (None, 14, None)
# Independent development check on a changed host. Keep one common RPS for
# light/heavy background comparison and one overlap with the original sweep.
REBASE = ((14, 14, 300), (14, 14, 650), (14, 14, 1050), (14, 4, 650))
# After rebase, 14/14 failed the latency target even at 300 RPS. Vary the
# competing thread counts at fixed RPS and retain the observed return case.
BOUNDARY = ((4, 8, 300), (4, 14, 300), (8, 8, 300), (8, 14, 300), (8, 4, 300), (14, 4, 650))
INDEPENDENT = {'rebase': REBASE, 'boundary': BOUNDARY}
STAGES = ('pilot', 'coarse', 'refine', 'holdout', 'transfer', *INDEPENDENT)
PILOT = tuple((14, 4, r) for r in (500, 625, 1500, 1625))
# Deliberately cover the mixed-workload knee, well below front-only saturation.
COARSE = {4: (220, 450, 800), 8: (350, 800, 1250), 14: (450, 1050, 1800)}
HOLDOUT = {(6, 10): (280, 620, 960), (10, 6): (410, 910, 1410),
           (12, 12): (430, 980, 1530)}
MAX_FOCUS = 6


def grid():
    return tuple((f, b, r) for f, b in product(COARSE, (4, 8, 14)) for r in COARSE[f])


def configurations(stage, block, focus=()):
    """Reverse each even block to balance time position. Mixbench shuffles policies."""
    if stage not in STAGES or block < 1:
        raise ValueError('无效的阶段或时段编号')
    if stage != 'refine' and focus:
        raise ValueError('--focus 仅用于 --stage refine')
    if stage in INDEPENDENT:
        points = list(INDEPENDENT[stage])
    elif stage == 'pilot':
        points = list(PILOT)
    elif stage == 'coarse':
        points = list(grid())
    elif stage in ('holdout', 'transfer'):
        points = [(f, b, r) for (f, b), rates in HOLDOUT.items() for r in rates]
    else:
        allowed = {f'{f}/{b}/{r}': (f, b, r) for f, b, r in grid()}
        if (not 1 <= len(focus) <= MAX_FOCUS or len(set(focus)) != len(focus)
                or any(key not in allowed for key in focus)):
            raise ValueError(f'请用 --focus 指定 1 到 {MAX_FOCUS} 个不同的粗测点，例如 8/14/800')
        points = [(f, b, r + delta) for f, b, r in sorted(allowed[key] for key in focus)
                  for delta in (-r // 10, 0, r // 10)]
    random.Random(61800 + (block - 1) // 2).shuffle(points)
    if block % 2 == 0:
        points.reverse()
    anchor = FULL_ANCHOR if stage in INDEPENDENT else ANCHOR
    return (anchor, *points, anchor)


def budget_seconds(batches):
    # Historical 12-attempt batches include one 45 s rest. Allow 375 s per
    # four-policy batch including that rest, plus 5 min per queue for checks.
    return 300 + 375 * batches


def preview(stage, block, points):
    print(f'{stage} #{block}  {len(points) - 2} 个混合点 + 2 个 {points[0][1]} 线程纯后台对照，'
          f'共 {4 * len(points)} 次，预算 {budget_seconds(len(points))/60:g} 分钟')
    if stage == 'transfer':
        print('混合负载关闭 schbench locking')
    print('序号  前台  后台   RPS')
    for i, (f, b, r) in enumerate(points, 1):
        print(f'{i:4}  {f or "-":>4}  {b:>4}  {r or "-":>4}')
