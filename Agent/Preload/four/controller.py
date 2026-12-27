"""One private prepare/activate channel per SCX scheduler, one kernel owner."""
# Candidates may be prepared concurrently, but only one scheduler may own the kernel attachment.
from contextlib import ExitStack
from hashlib import sha256
import json
import time

from Agent.Model.features import POLICIES
from Agent.Preload.controller import LavdController
from Tests.Bench.Compile.compilebench_runner.control import BatchScheduler, ControlError
from Tests.Bench.Compile.compilebench_runner.policy import PolicyError, Scheduler
from .artifacts import PINS, validate_manifest


# Verify content digests as well as commits; identical display versions can hide incompatible BPF code.
def binaries(directory, frozen=None):
    if (directory/'scx.rev').read_bytes() != PINS.read_bytes():
        raise ValueError('预加载版本不匹配，Wisp 的 Bpfland 需要 e7b3a21，请重新构建 Agent/Preload/four/build.sh')
    if frozen is not None:
        validate_manifest(frozen)
    expected = {}
    for line in (directory / 'SHA256SUMS').read_text().splitlines():
        digest, name = line.split()
        if name in expected:
            raise ValueError('重复的预加载制品')
        expected[name] = digest
    paths = {p: directory / f'{p}_wisp' for p in POLICIES[1:]}
    if set(expected) != {p.name for p in paths.values()}:
        raise ValueError('需要三种预加载制品')
    for policy, path in paths.items():
        image = path.read_bytes()
        digest = sha256(image).hexdigest()
        if digest != expected[path.name]:
            raise ValueError(f'预加载制品已变化 {path}')
        # The incompatible 1.1.4 also has task storage. Its embedded BPF
        # object links EDQ, even if a stale build has the new manifest.
        if policy == 'scx_bpfland' and b'scx_edq_insert\0' in image:
            raise ValueError('检测到与 Wisp 不兼容的 Bpfland EDQ 制品，请用 e7b3a21 重建')
        if frozen is not None and digest != frozen[policy]['preload_sha256']:
            raise ValueError(f'{policy} 与标定时冻结的预加载制品不同')
    return paths


class Slot(LavdController):
    """Reuse the one-binary worker protocol, keeping exact kernel ops checks."""

    def __init__(self, policy, *args, **kwargs):
        self.policy = policy
        super().__init__(*args, **kwargs)

    def call(self, action, **params):
        if action == 'start':
            # Each worker only owns its registered binary at local index zero.
            if params.get('index') != POLICIES[1:].index(self.policy):
                raise ControlError('预加载请求与注册调度器不符')
            params['index'] = 0
        return super().call(action, **params)

    def select(self, policy, logfile):
        if policy not in (self.policy, 'default'):
            raise ControlError('错误的预加载实例')
        try:
            state = BatchScheduler.select(self, policy, logfile)
        except PolicyError as exc:
            if policy == 'default' or self.attempt_log is None:
                raise
            path = self.directory/'scheduler-controller.log'
            with path.open('rb') as log:
                log.seek(self.offset)
                lines = log.read(65536).decode(errors='replace').splitlines()
            detail = next((s[:240] for s in lines if s.startswith(('ERROR:', 'FATAL:', 'Error:'))), '')
            reason = str(exc).replace('；见 scheduler.log', '')
            raise ControlError(f'{policy} {reason} {detail}，见 {path}') from exc
        if policy != 'default' and not self.call('status')['attached']:
            raise ControlError(f'{policy} 缺少挂载回执')
        return state


class FourController(Scheduler):
    def __init__(self, specs, folder, interrupts, paths, **options):
        super().__init__()
        self.folder, self.interrupts = folder, interrupts
        self.slots = {}
        self.owner = None
        self.stack = ExitStack()
        self.pending = None
        for p in POLICIES[1:]:
            directory = folder / p
            directory.mkdir()
            self.slots[p] = Slot(p, specs, directory, interrupts, binary=paths[p], **options)

    @property
    def active(self):
        return self.owner is not None and self.owner.active

    # Prepare every candidate while verifying that none has acquired the kernel attachment.
    def open(self):
        initial = self.initial()
        if self.stack is None or initial['state'] != 'disabled' or initial['ops'] is not None or initial['switch_all'] != '0':
            raise ControlError('需要空闲的 default 内核状态')
        for slot in self.slots.values():
            self.stack.callback(slot.close)
            slot.open()
            self.verify(initial)

    def verify(self, expected, pid=None):
        super().verify(expected, pid)
        if self.owner is not None:
            self.owner.verify(expected, pid)
        if any(s.active for s in self.slots.values() if s is not self.owner):
            raise ControlError('另一个实例处于活动状态')

    def stop(self):
        if self.owner is None:
            return None
        previous = self.owner
        self.pending = (previous.policy, time.monotonic_ns())
        issue = previous.stop()
        self.disabled_observed_ns = previous.disabled_observed_ns
        self.owner = None
        return issue

    # Return through default before activation; recreate the consumed standby for a later handoff.
    def select(self, target, logfile):
        if target not in POLICIES or self.active or self.initial()['state'] != 'disabled':
            raise ControlError('切换前要求已恢复 default')
        source, begin = self.pending or ('default', time.monotonic_ns())
        self.pending = None
        # A consumed standby is recreated while the new scheduler settles.
        # Loading it never sends the activation byte.
        if source in self.slots:
            self.slots[source].call('prepare')
        if target == 'default':
            slot = self.slots[source] if source in self.slots else next(iter(self.slots.values()))
        else:
            slot = self.slots[target]
            self.owner = slot
        state = slot.select(target, logfile)
        self.first_observed_ns = slot.first_observed_ns
        self.verify(state)
        observed = self.disabled_observed_ns if target == 'default' and source != 'default' else self.first_observed_ns
        with (self.folder / 'handoffs.jsonl').open('a') as log:
            print(json.dumps(dict(source=source, target=target, begin_ns=begin,
                                  observed_ns=observed, confirmed_ns=time.monotonic_ns())), file=log)
        return state

    def close(self):
        if self.stack is None:
            return
        stack, self.stack = self.stack, None
        with self.interrupts.defer(), stack:
            if self.active:
                self.stop()
