"""Command-line interface for pi-calc."""
from __future__ import annotations

import argparse
import contextlib
import json
import logging
import os
import signal
import sys
import tempfile
import time
from pathlib import Path

from .engine import HAS_GMPY2, write_pi_to_txt
from .search import PiSearchEngine
from .state import Store

WS = b" \r\n\t\v\f"


@contextlib.contextmanager
def search_file(filename, force_wrapped=False):
    """Support old wrapped files without loading all digits into Python."""
    path = Path(filename)
    with path.open("rb") as source:
        sample = source.read(65536)
        if not force_wrapped and (not sample or sample.isdigit()):
            yield path
            return
        source.seek(0)
        with tempfile.TemporaryDirectory(prefix="pi-normalize-") as temp:
            target = Path(temp) / "digits.txt"
            first = True
            with target.open("wb") as out:
                while raw := source.read(8*1024**2):
                    block = raw.translate(None, WS)
                    if not block:
                        continue
                    if first and block.startswith(b"3."):
                        block = block[2:]
                    first = False
                    if block and not block.isdigit():
                        raise ValueError("Input contains characters other than digits or whitespace")
                    out.write(block)
            yield target


def calculate(args):
    if not args.stdlib and not HAS_GMPY2:
        print("Warning: gmpy2 is not installed; using Python integers.", file=sys.stderr)
    start = time.perf_counter()
    write_pi_to_txt(args.digits, args.output, args.line_width, not args.stdlib, print)
    print(f"Elapsed: {time.perf_counter()-start:.3f}s")


def search(args):
    with search_file(args.file, args.wrapped) as path, PiSearchEngine(path) as engine:
        if args.count:
            t = time.perf_counter()
            result = {"sequence": args.sequence, "count": engine.count(args.sequence),
                      "elapsed_ms": (time.perf_counter()-t)*1000}
        else:
            result = engine.search(args.sequence, args.cursor, args.limit)
        print(json.dumps(result, indent=2))


def worker(args):
    from .worker import run_worker
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if os.getenv("PI_LOW_PRIORITY") == "1":
        try:
            os.nice(19)
        except (AttributeError, OSError):
            logging.warning("Unable to lower CPU priority")
    stopping = False
    # Only set a flag in signal handlers; never write checkpoints there.
    def request_stop(*_):
        nonlocal stopping
        stopping = True
    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    run_worker(args.data_dir, args.initial_digits, args.max_digits,
               args.growth, args.checkpoint_terms, args.stdlib,
               args.once, args.pause, stop_requested=lambda: stopping)


def serve(args):
    import uvicorn
    from .api import create_app
    uvicorn.run(create_app(args.data_dir), host=args.host, port=args.port, proxy_headers=False)


def run_service(args):
    from .service import main as service_main
    os.environ.update(PI_DATA_DIR=args.data_dir, PI_HOST=args.host, PI_PORT=str(args.port))
    sys.exit(service_main())


def status(args):
    print(json.dumps(Store(args.data_dir).progress(), indent=2))


def main():
    parser = argparse.ArgumentParser(prog="pi-calc", description="Calculate, archive and explore pi.")
    subs = parser.add_subparsers(dest="command", required=True)

    calc = subs.add_parser("calc", help="Compute an exact decimal dataset")
    calc.add_argument("digits", type=int)
    calc.add_argument("-o", "--output", default="pi_digits.txt")
    calc.add_argument("-w", "--line-width", type=int, default=0,
                      help="Digits per line; 0 is raw ASCII (default)")
    calc.add_argument("--stdlib", action="store_true")
    calc.set_defaults(handler=calculate)

    query = subs.add_parser("search", help="Search an existing digit file")
    query.add_argument("sequence")
    query.add_argument("-f", "--file", default="pi_digits.txt")
    query.add_argument("--wrapped", action="store_true", help="Force normalization of a legacy wrapped file")
    options = query.add_mutually_exclusive_group()
    options.add_argument("-l", "--limit", type=int, default=100)
    options.add_argument("-c", "--count", action="store_true")
    query.add_argument("--cursor", type=int, default=0)
    query.set_defaults(handler=search)

    root_default = os.getenv("PI_DATA_DIR", "./data")
    work = subs.add_parser("worker", help="Continuously compute and publish generations")
    work.add_argument("--data-dir", default=root_default)
    work.add_argument("--initial-digits", type=int, default=int(os.getenv("PI_INITIAL_DIGITS", "1000000")))
    work.add_argument("--max-digits", type=int, default=int(os.getenv("PI_MAX_DIGITS", "100000000")))
    work.add_argument("--growth", type=int, default=int(os.getenv("PI_GROWTH_FACTOR", "2")))
    work.add_argument("--checkpoint-terms", type=int, default=int(os.getenv("PI_CHECKPOINT_TERMS", "50000")))
    work.add_argument("--pause", type=float, default=float(os.getenv("PI_PAUSE_SECONDS", "5")))
    work.add_argument("--stdlib", action="store_true", default=os.getenv("PI_STDLIB", "0") == "1")
    work.add_argument("--once", action="store_true", help="Publish at most one generation, then exit")
    work.set_defaults(handler=worker)

    api = subs.add_parser("serve", help="Serve published digit generations")
    api.add_argument("--data-dir", default=root_default)
    api.add_argument("--host", default="127.0.0.1")
    api.add_argument("--port", type=int, default=8000)
    api.set_defaults(handler=serve)

    managed = subs.add_parser("run", help="Supervise the API and controllable worker together")
    managed.add_argument("--data-dir", default=root_default)
    managed.add_argument("--host", default="127.0.0.1")
    managed.add_argument("--port", type=int, default=8000)
    managed.set_defaults(handler=run_service)

    stat = subs.add_parser("status", help="Show persisted worker progress")
    stat.add_argument("--data-dir", default=root_default)
    stat.set_defaults(handler=status)

    argv = sys.argv[1:]
    if argv and argv[0].lstrip("+-").isdigit():
        argv = ["calc", *argv]
    args = parser.parse_args(argv)
    try:
        args.handler(args)
    except (ValueError, OSError, ArithmeticError, RuntimeError) as exc:
        parser.exit(1, f"Error: {exc}\n")
    except KeyboardInterrupt:
        parser.exit(130, "\nInterrupted.\n")


if __name__ == "__main__":
    main()
