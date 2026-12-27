"""Shared configuration, environment and exclusive scheduler lock."""
# Use the shared lock to prevent overlapping controllers from changing scheduler state.
import fcntl
import math
import os
from pathlib import Path
import re
import shutil


class ConfigError(ValueError):
    pass


def resolve_command(value, name):
    if not isinstance(value, list) or not value or not all(isinstance(x, str) and x for x in value):
        raise ConfigError(f"{name} 必须是非空字符串数组")
    executable = shutil.which(value[0])
    if not executable:
        raise ConfigError(f"缺少工具 {value[0]}；请安装对应软件包并检查 PATH")
    return [str(Path(executable).resolve()), *value[1:]]


def build_environment(cfg):
    # Do not inherit MAKEFLAGS, KBUILD_OUTPUT, CC or compiler cache wrappers.
    environment = {key: os.environ[key] for key in ("PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "TMPDIR")
                   if key in os.environ}
    environment.update(CCACHE_DISABLE="1", SCCACHE_DISABLE="1", RUSTC_WRAPPER="",
                       KBUILD_BUILD_USER="compiletest", KBUILD_BUILD_HOST="compiletest",
                       KBUILD_BUILD_TIMESTAMP="Thu Jan 1 00:00:00 UTC 1970", KBUILD_BUILD_VERSION="1")
    return environment


def acquire_lock():
    # Use the same lock as older versions of the runner.
    runtime = Path(os.environ.get("XDG_RUNTIME_DIR", "/tmp"))
    try:
        fd = os.open(runtime / f"compiletest-{os.getuid()}.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    except (PermissionError, OSError) as exc:
        if runtime == Path("/tmp") or exc.errno not in {13, 30}:
            raise
        fd = os.open(f"/tmp/compiletest-{os.getuid()}.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    if os.fstat(fd).st_uid != os.getuid():
        os.close(fd)
        raise ConfigError("锁文件属主不匹配")
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as exc:
        os.close(fd)
        raise ConfigError("已有同用户 compiletest 正在运行") from exc
    return fd


def scheduler_specs(cfg):
    from .control import POLICIES
    specs = {}
    for policy in POLICIES[1:]:
        spec = dict(cfg.get("schedulers", {}).get(policy, {}))
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", spec.get("ops", "")):
            raise ConfigError(f"schedulers.{policy} 需要填写完整、精确的 root/ops")
        spec["command"] = resolve_command(spec.get("command", [policy]), policy)
        specs[policy] = spec
    for key, default in (("scheduler_timeout_s", 30), ("scheduler_settle_s", 5)):
        value = cfg.get(key, default)
        if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
            raise ConfigError(f"{key} 必须为有限非负数")
    if cfg.get("scheduler_timeout_s", 30) <= cfg.get("scheduler_settle_s", 5):
        raise ConfigError("scheduler_timeout_s 必须大于 scheduler_settle_s")
    return specs
