"""The same preloaded, four-action Agent for production and closed-loop trials."""
# Production and workload-driven evaluation use the same controller and switching gate.
from contextlib import ExitStack, closing, contextmanager
import time
from types import SimpleNamespace

from Agent import main
from Tests.Bench.Mixbench.mixbench_runner import collector
from Agent.Preload.four.controller import FourController
from .gate import FourSwitcher


# Register cleanup before opening the controller so partial startup is covered.
@contextmanager
def activated(config, folder, interrupts, paths):
    controller = FourController(config['schedulers'], folder, interrupts, paths,
                                timeout=config['scheduler_timeout_s'], settle=config['scheduler_settle_s'])
    with ExitStack() as stack:
        stack.callback(controller.close)
        controller.open()
        yield controller
        error = controller.stop()
        if error:
            raise RuntimeError(error)


# Share the production monitor loop with optional workload-driven evaluation.
def run(policy, folder, config, options, interrupts, paths, *, seconds=0, driver=None):
    main.check_environment(policy.predictor, config['cpus'], automatic=True)
    start = time.monotonic()
    with activated(config, folder, interrupts, paths) as controller, ExitStack() as stack:
        startup = time.monotonic() - start
        owner = FourSwitcher(controller, folder / 'scheduler.log', mapping=policy.mapping,
                               predictor=policy.predictor)
        tick = None
        if driver is not None:
            sequence = stack.enter_context(closing(driver(owner)))
            tick = lambda: next(sequence, False)
        # The C median sampler consumes four quarter-second snapshots per 1 s tick.
        # Custom subsecond streams instead use the model_samples aggregation path.
        cfg = dict(cpus=config['cpus'], sample_interval_s=policy.interval_ms / 1000,
                   collector=dict(options, runnable_median=policy.interval_ms == 1000))
        main.monitor(SimpleNamespace(seconds=seconds, mode='auto'), policy.predictor, folder, owner,
                     collector, interrupts, cfg, keep_running=tick)
        controller.verify(owner.state)
    return dict(startup_s=startup, wall_s=time.monotonic() - start)
