"""Build a diagnostic schbench copy, leaving the competition binary untouched."""
import hashlib
from pathlib import Path
import subprocess
import sys


DEFAULT_SOURCE = Path("Bench/Schbench/bench/src/schbench-24e32b8ef67cbafb0761aed68747d90a291767ae/schbench.c")
SOURCE_HASH = "18720ce0a70b115f70fcae309ef9a70c98b005f6a7b0cdcf7a4fbf298b14795b"
HEADER = Path(__file__).with_name("transition_trace.h")


def checked_source(source):
    try:
        raw = source.read_bytes()
    except FileNotFoundError as exc:
        raise ValueError(f"缺少 {source}，请在仓库根目录执行 ./Bench/Schbench/build-schbench 准备源码") from exc
    if hashlib.sha256(raw).hexdigest() != SOURCE_HASH:
        raise ValueError("schbench 源码与固定提交不符")
    return raw.decode()


def build(source, folder):
    text = checked_source(source)
    # Keep native histogram updates, request counting and all workload parameters intact.
    for before, after in (
        ("unsigned long *data;\n};", "unsigned long *data;\n\tstruct wisp_page *wisp_trace;\n};\n"
                                      + HEADER.read_text()),
        ("add_lat(&td->request_stats, delta);",
         "{ add_lat(&td->request_stats, delta); wisp_request(td, delta); }"),
        ("loops_per_sec = loop_count * USEC_PER_SEC;",
         "wisp_flush(message_threads_mem);\n\tloops_per_sec = loop_count * USEC_PER_SEC;"),
    ):
        if text.count(before) != 1:
            raise ValueError("无法定位固定版本的观测点")
        text = text.replace(before, after)
    binary = folder / "schbench-trace"
    command = ["gcc", "-Wall", "-O2", "-g", "-W", "-D_LARGEFILE_SOURCE", "-D_FILE_OFFSET_BITS=64",
               "-x", "c", "-", "-o", str(binary), "-lpthread", "-lm"]
    with (folder / "probe-build.log").open("xb") as log:
        subprocess.run(command, input=text.encode(), stdout=log, stderr=subprocess.STDOUT, check=True)
    return binary, dict(source=str(source), sha256=SOURCE_HASH, command=command,
                        instrumented_sha256=hashlib.sha256(text.encode()).hexdigest())


def host_source():
    """Return one relative tar member, or use the guest's own source tree."""
    if not DEFAULT_SOURCE.is_file():
        print("Fedora 未找到 schbench.c，将使用来宾源码。若来宾也缺少源码，"
              "请在 Fedora 仓库根目录执行 ./Bench/Schbench/build-schbench。", file=sys.stderr)
        return None
    checked_source(DEFAULT_SOURCE)
    return DEFAULT_SOURCE


if __name__ == "__main__":
    try:
        source = host_source()
    except (OSError, ValueError) as exc:
        raise SystemExit(str(exc))
    if source:
        print(source)
