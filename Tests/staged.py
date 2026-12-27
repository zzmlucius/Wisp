"""Short, counterbalanced blocks for the 14-vCPU openEuler Wisp guest."""
# Balance time order with reversed even blocks while keeping workload points deterministic.
from itertools import product
import random


ANCHOR = (None, 8, None)
FULL_ANCHOR = (None, 14, None)
BOUNDARY = ((4, 8, 300), (4, 14, 300), (8, 8, 300), (8, 14, 300), (8, 4, 300), (14, 4, 650))
INDEPENDENT = {'boundary': BOUNDARY}
STAGES = ('pilot', 'coarse', *INDEPENDENT)
PILOT = tuple((14, 4, r) for r in (500, 625, 1500, 1625))
# Deliberately cover the mixed-workload knee, well below front-only saturation.
COARSE = {4: (220, 450, 800), 8: (350, 800, 1250), 14: (450, 1050, 1800)}


def grid():
    return tuple((f, b, r) for f, b in product(COARSE, (4, 8, 14)) for r in COARSE[f])


def configurations(stage, block, focus=()):
    """Reverse each even block to balance time position. Mixbench shuffles policies."""
    if stage not in STAGES or block < 1:
        raise ValueError('无效的阶段或时段编号')
    if focus:
        raise ValueError('训练数据不包含额外细测点')
    if stage in INDEPENDENT:
        points = list(INDEPENDENT[stage])
    elif stage == 'pilot':
        points = list(PILOT)
    elif stage == 'coarse':
        points = list(grid())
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
    print('序号  前台  后台   RPS')
    for i, (f, b, r) in enumerate(points, 1):
        print(f'{i:4}  {f or "-":>4}  {b:>4}  {r or "-":>4}')
