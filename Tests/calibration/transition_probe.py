"""Build a diagnostic schbench copy, leaving the competition binary untouched."""
# Keep the upstream source pinned and inject tracing only into a separate diagnostic build.
import hashlib
from pathlib import Path
import subprocess


DEFAULT_SOURCE = Path("Tests/Bench/Schbench/upstream/schbench.c")
SOURCE_HASH = "18720ce0a70b115f70fcae309ef9a70c98b005f6a7b0cdcf7a4fbf298b14795b"
HEADER = Path(__file__).with_name("transition_trace.h")


def checked_source(source):
    try:
        raw = source.read_bytes()
    except FileNotFoundError as exc:
        raise ValueError(f"缺少 {source}，请恢复固定源码后执行 ./Tests/Bench/Schbench/build-schbench") from exc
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
