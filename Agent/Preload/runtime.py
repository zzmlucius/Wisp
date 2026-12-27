"""One real Wisp Agent lifetime, with an optional workload driver."""
# The context-managed controller restores scheduler state even when its workload driver fails.
from contextlib import ExitStack, closing
from types import SimpleNamespace
import time

from Agent import main
from Agent.Switcher.switcher import Switcher
from Tests.Bench.Compile.compilebench_runner.cli import scheduler_specs
from Tests.Bench.Mixbench.mixbench_runner import collector
from .controller import LavdController


def run(policy, folder, config, options, interrupts, binary, *, warm=True, seconds=0, driver=None,
        vote=False, runnable_median=False):
    if set(policy.mapping.switch_costs) != {'default->scx_lavd', 'scx_lavd->default'}:
        raise ValueError('策略必须限定在 default 与 LAVD 之间')
    if vote and (not warm or policy.interval_ms != 1000 or policy.predictor.model_name != 'dual-pressure'
                 or policy.mapping.confirmations != 2):
        raise ValueError('投票候选要求预加载、1 秒采集及双窗确认的 dual-pressure 策略')
    if runnable_median and not vote:
        raise ValueError('运行队列聚合候选需要预加载与投票')
    options = dict(options, runnable_median=runnable_median)
    main.check_model(policy.predictor, policy.interval_ms)
    main.check_environment(policy.predictor, config['cpus'], automatic=True)
    controller = LavdController(scheduler_specs(config), folder, interrupts, binary=binary, warm=warm,
                                timeout=config['scheduler_timeout_s'], settle=config['scheduler_settle_s'])
    start = time.monotonic()
    with ExitStack() as stack:
        stack.callback(controller.close)
        controller.open()
        startup = time.monotonic() - start
        if vote:
            from Agent.Switcher.voting import VotingSwitcher
            owner = VotingSwitcher(controller, folder / 'scheduler.log', mapping=policy.mapping,
                                   predictor=policy.predictor)
        else:
            owner = Switcher(controller, folder / 'scheduler.log', mapping=policy.mapping)
        tick = None
        if driver is not None:
            sequence = stack.enter_context(closing(driver(owner)))
            tick = lambda: next(sequence, False)
        cfg = dict(cpus=config['cpus'], sample_interval_s=policy.interval_ms / 1000, collector=options)
        main.monitor(SimpleNamespace(seconds=seconds, mode='auto'), policy.predictor, folder, owner,
                     collector, interrupts, cfg, keep_running=tick)
        controller.verify(owner.state)
        issue = controller.stop()
        if issue:
            raise RuntimeError(issue)
    return dict(startup_s=startup, wall_s=time.monotonic() - start)
