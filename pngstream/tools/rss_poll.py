#!/usr/bin/env python3 -I
"""External RSS sampler.

Runs a command as a child process and samples its resident set size from
/proc/<pid>/status as fast as the kernel allows, reporting the peak in
KiB.  Only the child (the PNG consumer under test) is measured; this
sampler is a separate process and is excluded from the reported number.
"""
import os
import subprocess
import sys


def main(argv):
    if len(argv) < 1:
        print("usage: INPUT_FILE=path rss_poll.py <command...>",
              file=sys.stderr)
        return 2
    in_path = os.environ.get("INPUT_FILE", "/dev/null")
    with open(in_path, "rb") as fin, open(
        "/tmp/consumer.out", "wb"
    ) as out:
        proc = subprocess.Popen(argv, stdin=fin, stdout=out)
        peak = 0
        status_path = f"/proc/{proc.pid}/status"
        while True:
            try:
                with open(status_path) as f:
                    for line in f:
                        if line.startswith("VmRSS:"):
                            kb = int(line.split()[1])
                            if kb > peak:
                                peak = kb
                            break
            except FileNotFoundError:
                break
            rc = proc.poll()
            if rc is not None:
                # One last read in case the mapping vanished between
                # the status read and poll().
                break
        proc.wait()
    print(
        f"external sampled peak VmRSS: {peak} KiB (~{peak // 1024} MiB); "
        f"child rc={proc.returncode}"
    )
    return proc.returncode


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
