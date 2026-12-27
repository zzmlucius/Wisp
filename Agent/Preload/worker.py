"""One-shot LAVD supervisor. The child accepts activation only on its private fd 0."""
# The private control channel separates preparation from activation and tracks child ownership.
import json
import os
import resource
import select
import signal
import socket
import subprocess
import sys
import time


class Supervisor:
    def __init__(self, binary):
        self.binary = binary
        self.child = self.peer = None
        self.ready = self.requested = self.armed = self.attached = False
        self.events = []
        self.buffer = b''

    def event(self, kind, **data):
        self.events.append(dict(event=kind, ns=time.monotonic_ns(), pid=self.child.pid, **data))

    def launch(self, how):
        if self.child is not None:
            raise ValueError('previous instance still owned')
        self.before = resource.getrusage(resource.RUSAGE_CHILDREN)
        parent, child = socket.socketpair()
        try:
            with child:
                self.child = subprocess.Popen([self.binary, '--wisp-preload'], stdin=child,
                                              stdout=sys.stderr, start_new_session=True)
        except BaseException:
            parent.close()
            raise
        self.peer = parent
        self.event('spawn', how=how)

    def arm(self):
        if self.requested and self.ready and not self.armed:
            self.armed = True  # Never retry a possibly delivered activation.
            self.event('activate')
            os.write(self.peer.fileno(), b'A')

    def receive(self):
        try:
            data = os.read(self.peer.fileno(), 1024)
        except ConnectionResetError:
            data = b''
        if not data:
            self.peer.close()
            self.peer = None
            self.event('disconnected')
            return
        self.buffer += data
        if len(self.buffer) > 1024:
            raise ValueError('oversized LAVD response')
        while b'\n' in self.buffer:
            line, self.buffer = self.buffer.split(b'\n', 1)
            kind, *args = line.split()
            if any(not x.isdigit() for x in args):
                raise ValueError('invalid timing')
            if kind == b'READY' and not self.ready and len(args) == 3:
                init, load, arena = map(int, args)
                self.ready = True
                self.event('ready', init_us=init, load_us=load, arena_us=arena)
                self.arm()
            elif kind == b'ATTACHED' and self.armed and not self.attached and len(args) == 1:
                self.attached = True
                self.event('attached', attach_us=int(args[0]))
            else:
                raise ValueError('unexpected LAVD response')

    # Stop and reap only the owned child before acknowledging the release.
    def stop(self):
        if not self.child:
            return dict(unexpected_exit=False, exit_code=None)
        child = self.child
        unexpected = child.poll() is not None
        if self.peer:
            self.peer.close()  # EOF cancels preparation or requests clean shutdown.
            self.peer = None
        if not unexpected:
            # Don't race the EOF handler with a signal during detach.
            for sig, timeout in ((None, 1.5), (signal.SIGINT, 3), (signal.SIGTERM, 2), (signal.SIGKILL, 2)):
                try:
                    if sig:
                        os.killpg(child.pid, sig)
                except ProcessLookupError:
                    break
                try:
                    child.wait(timeout=timeout)
                    break
                except subprocess.TimeoutExpired:
                    continue
        code = child.wait(timeout=1)
        after = resource.getrusage(resource.RUSAGE_CHILDREN)
        cpu = after.ru_utime + after.ru_stime - self.before.ru_utime - self.before.ru_stime
        self.event('stopped', exit_code=code, unexpected=unexpected, child_cpu_s=cpu)
        self.child = None
        self.buffer = b''
        self.ready = self.requested = self.armed = self.attached = False
        return dict(unexpected_exit=unexpected, exit_code=code)

    def handle(self, request):
        action = request['action']
        if action == 'stop':
            return self.stop()
        if action == 'prepare':
            self.launch('prepare')
        elif action == 'start':
            if request.get('index') != 0 or self.requested:
                raise ValueError('only one activation of LAVD is allowed')
            if self.child and (self.child.poll() is not None or not self.peer):
                self.event('cold_fallback')
                self.stop()
            if not self.child:
                self.launch('cold')
            self.event('request', hit=self.ready)
            self.requested = True
            self.arm()
        elif action != 'status':
            raise ValueError('unknown action')
        code = self.child.poll() if self.child else None
        alive = self.peer is not None and code is None
        return dict(running=self.requested and alive, prepared=alive and self.ready and not self.requested,
                    attached=alive and self.attached, exit_code=code, alive=alive)


def serve(binary):
    supervisor = Supervisor(binary)
    stopping = False

    def cancel(*_):
        nonlocal stopping
        stopping = True

    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, cancel)
    try:
        print(json.dumps(dict(ready=True, pid=os.getpid(), euid=os.geteuid())), flush=True)
        while not stopping:
            peer = supervisor.peer
            inputs = [sys.stdin, peer] if peer else [sys.stdin]
            readable = select.select(inputs, [], [], .25)[0]
            # Process cancellation/EOF before a queued READY.
            if sys.stdin in readable:
                line = sys.stdin.buffer.readline(4096)
                if not line or stopping:
                    break
                request = json.loads(line)
                try:
                    result = dict(ok=True, **supervisor.handle(request))
                except Exception as exc:
                    result = dict(ok=False, error=str(exc))
                print(json.dumps(dict(result, id=request['id'], events=supervisor.events)), flush=True)
                supervisor.events.clear()
            if not stopping and peer in readable and peer is supervisor.peer:
                supervisor.receive()
    finally:
        supervisor.stop()


if __name__ == '__main__':
    serve(sys.argv[1])
