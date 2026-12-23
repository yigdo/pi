"""Low-priority resumable worker with cooperative pause boundaries."""
from __future__ import annotations

import fcntl
import logging
import time
from pathlib import Path
from typing import Callable

from .engine import Arithmetic, HAS_GMPY2, fsync_dir, load_checkpoint, save_checkpoint, write_fractional
from .state import Store

log = logging.getLogger(__name__)


class PauseRequested(Exception):
    """Abort only unpublished decimal conversion, never an atomic checkpoint."""


def checked_config(initial: int, maximum: int, growth: int, checkpoint_terms: int):
    if not 1 <= initial <= maximum or growth < 2 or checkpoint_terms < 1:
        raise ValueError("Require 1 <= initial <= maximum, growth >= 2, checkpoint terms >= 1")
    if maximum > 2**63-1:
        raise ValueError("Maximum exceeds SQLite integer range")


def run_worker(root: str | Path, initial: int, maximum: int, growth: int = 2,
               checkpoint_terms: int = 50_000, stdlib: bool = False,
               once: bool = False, pause: float = 5,
               stop_requested: Callable[[], bool] | None = None):
    checked_config(initial, maximum, growth, checkpoint_terms)
    if pause < 0:
        raise ValueError("Pause must be non-negative")
    if not stdlib and not HAS_GMPY2:
        raise RuntimeError("Install pi-calc[fast] or explicitly pass --stdlib for small tests")
    store = Store(root)
    stop = stop_requested or (lambda: False)
    with (store.root / "worker.lock").open("a+b") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("Another worker owns this data directory") from None
        try:
            _run(store, initial, maximum, growth, checkpoint_terms, stdlib, once, pause, stop)
        except Exception as exc:
            log.exception("Worker failed; existing generations remain available")
            store.update(status="failed", phase="error", error=str(exc))
            raise


def _run(store, initial, maximum, growth, checkpoint_terms, stdlib, once, pause, stop):
    ar = Arithmetic(not stdlib)
    n, triple = load_checkpoint(store.checkpoint, ar)
    log.info("Loaded checkpoint with %s terms", f"{n:,}")

    def mark_paused():
        current = store.progress()
        elapsed = max(0, time.time()-current.get("started_at", time.time()))
        store.update(status="paused", phase="paused", checkpoint_terms=n,
                     terms_completed=n, digits_written=0, elapsed_seconds=elapsed,
                     progress_percent=None, error=None)
        log.info("Paused safely at %s checkpointed terms", f"{n:,}")

    while True:
        if stop():
            return mark_paused()
        prev = store.generation()
        available = prev["digits"] if prev else 0
        if available >= maximum:
            store.update(status="idle", phase="maximum_reached", target_digits=available, error=None)
            return
        target = min(maximum, max(initial, available*growth))
        store.update(status="computing", phase="binary_splitting", target_digits=target,
                     terms_completed=n, checkpoint_terms=n, digits_written=0,
                     started_at=time.time(), error=None)
        log.info("Computing %s decimal digits", f"{target:,}")
        scaled = None
        for guard in (20, 40, 80, 160):
            goal = max(n, ar.terms_for(target, guard))
            store.update(phase="binary_splitting", terms_total=goal, progress_percent=100*n/goal)
            last_update = time.monotonic()
            def splitting_progress(done):
                nonlocal last_update
                if done % 1024 == 0 and time.monotonic()-last_update >= 1:
                    store.update(terms_completed=done, progress_percent=100*done/goal)
                    last_update = time.monotonic()
            while n < goal:
                if stop():
                    return mark_paused()
                end = min(goal, n+max(checkpoint_terms, n//2))
                completed, piece = ar.split_prefix(n, end, stop, splitting_progress)
                if piece is not None:
                    triple = piece if n == 0 else ar.merge(triple, piece)
                    del piece
                    n = completed
                    store.update(phase="checkpointing", terms_completed=n, progress_percent=100*n/goal)
                    save_checkpoint(store.checkpoint, n, triple, ar)
                    store.update(phase="binary_splitting", checkpoint_terms=n)
                    log.info("Checkpoint: %s / %s terms", f"{n:,}", f"{goal:,}")
                if stop():
                    return mark_paused()
            if stop():
                return mark_paused()
            store.update(phase="certifying", terms_completed=n, progress_percent=100.0)
            scaled = ar.certified_integer(target, n, triple, guard)
            if stop():
                return mark_paused()
            if scaled is not None:
                break
        if scaled is None:
            raise ArithmeticError("Exact precision bounds did not converge")

        store.update(phase="converting", digits_written=0, progress_percent=0.0)
        filename = f"pi-{target}.txt"
        temp = store.datasets / (filename + ".partial")
        final = store.datasets / filename
        last_update = time.monotonic()
        def writing_progress(done):
            nonlocal last_update
            if stop():
                raise PauseRequested()
            if done == target or time.monotonic()-last_update >= 1:
                store.update(digits_written=done, progress_percent=100*done/target)
                last_update = time.monotonic()
        try:
            digest = write_fractional(temp, ar, scaled, target,
                previous=store.datasets / prev["filename"] if prev else None,
                progress=writing_progress)
            del scaled
            if stop():
                raise PauseRequested()
            # Once publication starts, finish the atomic transaction.
            store.update(phase="publishing", progress_percent=100.0)
            temp.replace(final)
            fsync_dir(store.datasets)
            store.publish(target, filename, digest)
            log.info("Published %s digits, SHA-256 %s", f"{target:,}", digest)
        except PauseRequested:
            return mark_paused()
        finally:
            temp.unlink(missing_ok=True)
        if stop():
            return mark_paused()
        if once:
            return
        if pause:
            store.update(phase="between_generations")
            until = time.monotonic()+pause
            while not stop() and (remaining := until-time.monotonic()) > 0:
                time.sleep(min(0.2, remaining))
