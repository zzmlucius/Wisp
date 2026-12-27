"""Scheduler identities shared by build, calibration, deployment and audit."""
# Displayed scheduler versions are insufficient; compatibility depends on pinned commits and digests.
from hashlib import sha256
from pathlib import Path
import re

from Agent.Model.features import POLICIES

PINS = Path(__file__).with_name('scx.rev')
PRELOAD = Path('bench/preload/four')
BPFLAND_COMPATIBILITY = (
    '6.18.66-wisp618 切换后可能保留 dsq_vtime。Bpfland 使用 e7b3a21 的 task storage，'
    '禁用会将残留值解释为 Arena 地址的 c8ab7bd 实现。两个版本均显示 1.1.4。'
)


def revisions():
    pins = {}
    for line in PINS.read_text().splitlines():
        commit, *names = line.split()
        for name in names:
            policy = 'scx_' + name
            if policy in pins or not re.fullmatch('[0-9a-f]{40}', commit):
                raise ValueError('SCX 固定提交无效')
            pins[policy] = commit
    if set(pins) != set(POLICIES[1:]):
        raise ValueError('缺少 SCX 固定提交')
    return pins


def scheduler_manifest(hashes, specs):
    """Derive both arms from the captured artifact inventory, never current host binaries."""
    if hashes.get(str(PRELOAD/'scx.rev')) != sha256(PINS.read_bytes()).hexdigest():
        raise ValueError('预加载版本与 Wisp 内核的固定提交不符')
    result = {}
    for policy, commit in revisions().items():
        fixed, *args = specs[policy]['command']
        path = str(PRELOAD/f'{policy}_wisp')
        result[policy] = dict(preload_commit=commit, effective_args=args,
                              preload_sha256=hashes[path], fixed_sha256=hashes[fixed])
    result['scx_bpfland']['compatibility'] = BPFLAND_COMPATIBILITY
    validate_manifest(result)
    return result


def validate_manifest(manifest):
    pins = revisions()
    if not isinstance(manifest, dict) or set(manifest) != set(pins):
        raise ValueError('冻结配置需要三种 SCX 的版本、参数与制品摘要')
    for policy, commit in pins.items():
        record = manifest[policy]
        # The Bpfland adapter sets this internally before initializing its domains.
        args = ['--primary-domain', 'all'] if policy == 'scx_bpfland' else []
        if (not isinstance(record, dict) or record.get('preload_commit') != commit
                or record.get('effective_args') != args
                or not all(isinstance(record.get(key), str) and re.fullmatch('[0-9a-f]{64}', record[key])
                           for key in ('preload_sha256', 'fixed_sha256'))):
            raise ValueError(f'{policy} 的冻结版本、运行参数或摘要不符')
