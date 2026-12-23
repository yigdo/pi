"""Supervise the API and a single cooperative worker in one container."""
from __future__ import annotations

import fcntl
import logging
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from .access import AccessConfig
from .state import Store


def cgroup_limits():
    root = Path("/sys/fs/cgroup")
    result = {"cpu_limit_cores": None, "memory_limit_bytes": None, "worker_nice": 19}
    try:
        quota, period = (root / "cpu.max").read_text().split()
        if quota != "max":
            result["cpu_limit_cores"] = int(quota)/int(period)
    except (OSError, ValueError, ZeroDivisionError):
        pass
    try:
        value = (root / "memory.max").read_text().strip()
        if value != "max":
            result["memory_limit_bytes"] = int(value)
    except (OSError, ValueError):
        pass
    return result


def main():
    logging.basicConfig(level=logging.INFO)
    # Refuse to launch without a configured credential.
    AccessConfig.from_env()
    root = os.getenv("PI_DATA_DIR", "/data")
    store = Store(root)
    with (store.root / "service.lock").open("a+b") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            logging.error("Another supervisor owns this data directory")
            return 1
        return supervise(store)


def supervise(store):
    store.set_draining(False)
    store.update(resources=cgroup_limits(), status="idle", phase="service_starting")
    env = dict(os.environ, PI_DATA_DIR=str(store.root), PI_MANAGED_SERVICE="1")
    shutdown_timeout = max(1, int(os.getenv("PI_SHUTDOWN_TIMEOUT", "240")))
    stopping = False
    def request_shutdown(*_):
        nonlocal stopping
        stopping = True
    signal.signal(signal.SIGTERM, request_shutdown)
    signal.signal(signal.SIGINT, request_shutdown)

    api = subprocess.Popen([
        sys.executable, "-m", "uvicorn", "pi_calc.api:app",
        "--host", os.getenv("PI_HOST", "0.0.0.0"),
        "--port", os.getenv("PI_PORT", "8000"),
        "--limit-concurrency", os.getenv("PI_HTTP_CONCURRENCY", "32"),
        "--timeout-graceful-shutdown", "10",
        "--no-proxy-headers",
    ], env=env)
    # The worker has no need for the HTTP password.
    worker_env = dict(os.environ, PI_LOW_PRIORITY="1")
    for key in ("PI_AUTH_USER", "PI_AUTH_PASSWORD", "PI_AUTH_PASSWORD_FILE"):
        worker_env.pop(key, None)
    worker = None
    handled_revision = None
    pause_sent = False
    try:
        while not stopping:
            if api.poll() is not None:
                return api.returncode or 1
            control = store.control()
            if worker is not None and worker.poll() is not None:
                rc = worker.returncode
                if pause_sent:
                    # A stop can arrive even before the signal handler installs.
                    if store.progress()["status"] != "paused":
                        store.update(status="interrupted" if rc else "paused",
                                     phase="shutdown_interrupted" if rc else "paused",
                                     error="Stopped before a graceful pause completed" if rc else None)
                elif rc:
                    store.update(status="failed", phase="error",
                                 error=store.progress().get("error") or f"Worker exited ({rc})")
                worker = None
                pause_sent = False
            if not control["desired_running"]:
                handled_revision = control["revision"]
                if worker is not None and not pause_sent:
                    worker.terminate()
                    pause_sent = True
                elif worker is None and store.progress()["status"] not in ("paused", "interrupted"):
                    store.update(status="paused", phase="paused")
            elif worker is None and handled_revision != control["revision"]:
                handled_revision = control["revision"]
                store.update(status="starting", phase="loading_checkpoint", error=None)
                worker = subprocess.Popen(
                    [sys.executable, "-m", "pi_calc.cli", "worker", "--data-dir", str(store.root)],
                    env=worker_env)
            elif worker is not None and not pause_sent:
                handled_revision = control["revision"]
            # A start during an in-flight stop waits for the old process to exit.
            time.sleep(0.2)
        return 0
    finally:
        # Docker stop never changes the persistent user's desired_running intent.
        # It requests the same cooperative worker pause as POST /stop.
        store.set_draining(True)
        if worker is not None and worker.poll() is None:
            if not pause_sent:
                worker.terminate()
            try:
                worker.wait(timeout=shutdown_timeout)
            except subprocess.TimeoutExpired:
                worker.kill()
                worker.wait()
                store.update(status="interrupted", phase="shutdown_timeout",
                             error="Grace period exceeded; resume from last durable checkpoint")
            else:
                if store.progress()["status"] not in ("paused", "idle"):
                    store.update(status="interrupted", phase="shutdown",
                                 error="Worker exited before confirming pause; last checkpoint retained")
        if api.poll() is None:
            api.terminate()
            try:
                api.wait(timeout=15)
            except subprocess.TimeoutExpired:
                api.kill()
                api.wait()


if __name__ == "__main__":
    sys.exit(main())
