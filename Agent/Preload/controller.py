"""Opt-in Switcher backend for default ↔ LAVD. Use with a batch authorization."""
# Separate a prepared process from the active kernel scheduler and confirm each handoff.
import json
from pathlib import Path
import subprocess
import sys
import time

from Tests.Bench.Compile.compilebench_runner.control import BatchScheduler, ControlError


class LavdController(BatchScheduler):
    def __init__(self, specs, directory, interrupts, *, binary, warm=True, **kwargs):
        super().__init__(specs, directory, interrupts, inhibit=False, **kwargs)
        self.binary = Path(binary).resolve(strict=True)
        self.warm = warm

    def call(self, action, **parameters):
        reply = super().call(action, **parameters)
        if reply['events']:
            with (self.directory / 'preload.jsonl').open('a') as log:
                for event in reply['events']:
                    print(json.dumps(event), file=log)
        return reply

    def open(self):
        initial = self.initial()
        if self.process is not None or initial['state'] != 'disabled':
            raise ControlError('已有监督进程或外部调度器，拒绝接管')
        worker = Path(__file__).with_name('worker.py').resolve()
        command = [*self.prefix, sys.executable, '-I', str(worker), str(self.binary)]
        self.log = (self.directory / 'scheduler-controller.log').open('ab', buffering=0)
        with self.interrupts.defer():
            self.process = subprocess.Popen(command, stdin=subprocess.PIPE,
                                            stdout=subprocess.PIPE, stderr=self.log)
        ready = self._receive(time.monotonic() + 15)
        if not ready.get('ready'):
            raise ControlError('预加载监督进程初始化失败')
        self.info.update(status='ready', command=command, supervisor=ready)
        if self.warm:
            self.call('prepare')
            deadline = time.monotonic() + self.timeout
            while True:
                self.interrupts.check()
                status = self.call('status')
                if status['prepared']:
                    break
                if not status['alive'] or time.monotonic() >= deadline:
                    raise ControlError('首次预加载未就绪，请检查 scheduler-controller.log')
                time.sleep(.05)
        # Loading must not change enable_seq, ops, or switch_all.
        self.verify(initial)

    def select(self, policy, logfile):
        if policy not in ('default', 'scx_lavd'):
            raise ControlError('预加载候选仅允许 default 与 scx_lavd')
        if self.warm and policy == 'default':
            if self.active or self.initial()['state'] != 'disabled':
                raise ControlError('尚未恢复 default，拒绝重建')
            # Overlap fresh verification with the existing default settle period.
            self.call('prepare')
        state = super().select(policy, logfile)
        if policy == 'scx_lavd' and not self.call('status')['attached']:
            raise ControlError('内核状态与 LAVD 挂载回执不一致')
        return state

    def close(self):
        try:
            # Collect final resource use even on trajectories with zero activations.
            if (self.info['status'] == 'ready' and not self.active
                    and not self.interrupts.requested and self.process.poll() is None):
                self.call('stop')
        finally:
            super().close()
