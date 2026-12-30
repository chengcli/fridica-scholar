"""Run a persistent query encoder locally or over an operator-configured SSH pipe."""

import argparse
import json
import os
import shlex
import subprocess
import sys
import threading
from contextlib import closing, suppress

from .models import load_encoder


class PipeEncoder:
    """Only the question goes to the encoder. No shell interpolation or API tokens."""

    def __init__(self, command, timeout=120):
        self.command = shlex.split(command)
        if not self.command:
            raise ValueError("Specify a query encoder command")
        self.process = None
        self.timeout = timeout
        self.lock = threading.Lock()

    def close(self):
        proc, self.process = self.process, None
        if proc:
            with suppress(BrokenPipeError):
                proc.stdin.close()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            proc.stdout.close()

    def query(self, text):
        with self.lock:
            if self.process is None:
                self.process = subprocess.Popen(
                    self.command,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    env={k: v for k, v in os.environ.items() if not k.startswith("SCHOLAR_")},
                )
            proc = self.process
            timeout = threading.Timer(self.timeout, proc.kill)
            timeout.start()
            try:
                proc.stdin.write(json.dumps(text).encode() + b"\n")
                proc.stdin.flush()
                result = json.loads(proc.stdout.readline(1024 * 1024))
                self.profile = result["profile"]
                return result["vector"]
            except (OSError, TypeError, KeyError, ValueError):
                self.close()
                raise
            finally:
                timeout.cancel()


def main(args=None):
    parser = argparse.ArgumentParser(prog="fridica-scholar query-encoder", description=__doc__)
    parser.add_argument("--model", required=True)
    parser.add_argument("--device", default="cpu")
    parser.add_argument("--dimensions", type=int)
    parser.add_argument(
        "--bfloat16", action="store_true", help="Use a bfloat16 index on a compatible CPU"
    )
    with closing(load_encoder(**vars(parser.parse_args(args)))) as encoder:
        for line in sys.stdin:
            query = json.loads(line)
            if not isinstance(query, str) or not 1 <= len(query) <= 2048:
                raise ValueError("Invalid question")
            vector = encoder.query(query)
            print(
                json.dumps({"vector": vector, "profile": encoder.profile}, allow_nan=False),
                flush=True,
            )
    return 0


if __name__ == "__main__":
    sys.exit(main())
