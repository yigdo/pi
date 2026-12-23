"""Exact Chudnovsky binary splitting and memory-bounded decimal output."""
from __future__ import annotations

import hashlib
import math
import os
import struct
import sys
from pathlib import Path
from typing import Callable

try:
    import gmpy2
except ImportError:
    gmpy2 = None

HAS_GMPY2 = gmpy2 is not None
A, B, C = 13591409, 545140134, 640320**3 // 24
MAGIC = b"PIBS02"
Progress = Callable[[int], None]


class Arithmetic:
    def __init__(self, use_gmpy2: bool = True):
        self.gmp = bool(use_gmpy2 and HAS_GMPY2)
        self.z = gmpy2.mpz if self.gmp else int
        self.isqrt = gmpy2.isqrt if self.gmp else math.isqrt

    def leaf(self, k: int):
        if k == 0:
            return self.z(1), self.z(1), self.z(A)
        p = self.z((6*k-5)*(2*k-1)*(6*k-1))
        q = self.z(k)**3 * C
        t = p * (A + B*k)
        return p, q, -t if k % 2 else t

    @staticmethod
    def merge(left, right):
        p, q, t = left
        pp, qq, tt = right
        return p*pp, q*qq, t*qq + p*tt

    def split(self, a: int, b: int, progress: Progress | None = None):
        if not 0 <= a < b:
            raise ValueError("Invalid series interval")
        if b-a == 1:
            result = self.leaf(a)
            if progress:
                progress(b)
            return result
        m = (a+b)//2
        return self.merge(self.split(a, m, progress), self.split(m, b, progress))

    def split_prefix(self, a: int, b: int, stop, progress: Progress | None = None):
        """Compute the largest completed contiguous prefix on a stop request.

        Unwind the recursion by merging completed children only. This preserves
        completed terms even when paused partway through a checkpoint block.
        An individual big-integer operation itself is not interruptible.
        """
        if not 0 <= a < b:
            raise ValueError("Invalid series interval")
        if stop():
            return a, None
        if b-a == 1:
            result = self.leaf(a)
            if progress:
                progress(b)
            return b, result
        m = (a+b)//2
        end, left = self.split_prefix(a, m, stop, progress)
        if end < m or stop():
            return end, left
        end, right = self.split_prefix(m, b, stop, progress)
        return end, self.merge(left, right) if right is not None else left

    @staticmethod
    def terms_for(digits: int, guard: int = 20) -> int:
        # Conservative: each Chudnovsky term adds about 14.18 digits.
        return max(1, (digits + guard + 10)//14 + 1)

    def certified_integer(self, digits: int, n: int, triple, guard: int = 20):
        """Return floor(pi*10**digits), or None if exact bounds disagree.

        Alternating, decreasing Chudnovsky terms bracket the true series
        between consecutive partial sums. Integer sqrt provides a second
        rigorous bracket. All arithmetic here is exact.
        """
        p, q, t = triple
        _, nq, nt = self.leaf(n)
        q2, t2 = q*nq, t*nq + p*nt
        if n % 2:
            lo_q, lo_t, hi_q, hi_t = q2, t2, q, t
        else:
            lo_q, lo_t, hi_q, hi_t = q, t, q2, t2
        scale = self.z(10)**guard
        root = self.isqrt(10005 * self.z(10)**(2*(digits+guard)))
        lower = (426880 * root * hi_q) // (hi_t * scale)
        upper = (426880 * (root+1) * lo_q) // (lo_t * scale)
        return lower if lower == upper else None

    def decimal_blocks(self, value, width: int, block: int = 4096):
        """Convert a non-negative integer to zero-padded ASCII in order.

        Recursively divide at powers of ten; no full decimal string is made.
        Cached split powers are bounded by the size of the number.
        """
        if not width:
            return
        powers = {}
        def walk(x, w):
            if w <= block:
                yield str(x).zfill(w).encode("ascii")
                return
            right_width = w//2
            power = powers.get(right_width)
            if power is None:
                power = powers[right_width] = self.z(10)**right_width
            left, right = divmod(x, power)
            yield from walk(left, w-right_width)
            yield from walk(right, right_width)
        yield from walk(value, width)

    def fractional_blocks(self, scaled, digits: int):
        if digits == 0:
            return
        # The scaled integer includes the integer digit 3.
        iterator = self.decimal_blocks(scaled, digits+1)
        first = next(iterator)
        if first[:1] != b"3":
            raise ArithmeticError("Unexpected integer part")
        if first[1:]:
            yield first[1:]
        yield from iterator


def fsync_dir(path: Path) -> None:
    if os.name == "posix":
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def save_checkpoint(path: Path, n: int, triple, ar: Arithmetic) -> None:
    """Atomically save an exact series prefix; interrupted writes are ignored."""
    temp = path.with_suffix(".partial")
    with temp.open("wb") as f:
        checksum = hashlib.sha256()
        def emit(block):
            f.write(block)
            checksum.update(block)
        emit(MAGIC + struct.pack(">Q", n))
        for value in triple:
            if ar.gmp:
                raw = gmpy2.to_binary(value)
                codec = b"G"
            else:
                raw = value.to_bytes(max(1, (value.bit_length()+8)//8), "big", signed=True)
                codec = b"I"
            emit(codec + struct.pack(">Q", len(raw)))
            emit(raw)
            del raw
        f.write(checksum.digest())
        f.flush()
        os.fsync(f.fileno())
    os.replace(temp, path)
    fsync_dir(path.parent)


def load_checkpoint(path: Path, ar: Arithmetic):
    if not path.exists():
        return 0, None
    with path.open("rb") as f:
        checksum = hashlib.sha256()
        def take(size):
            block = f.read(size)
            if len(block) != size:
                raise ValueError("Truncated checkpoint")
            checksum.update(block)
            return block
        if take(len(MAGIC)) != MAGIC:
            raise ValueError("Invalid checkpoint header")
        n = struct.unpack(">Q", take(8))[0]
        values = []
        for _ in range(3):
            codec = take(1)
            size = struct.unpack(">Q", take(8))[0]
            if size > path.stat().st_size:
                raise ValueError("Invalid checkpoint length")
            raw = take(size)
            if codec == b"G" and HAS_GMPY2:
                value = gmpy2.from_binary(raw)
            elif codec == b"I":
                value = int.from_bytes(raw, "big", signed=True)
            else:
                raise ValueError("Checkpoint needs gmpy2 or has an unknown format")
            values.append(ar.z(value))
            del raw, value
        if f.read(32) != checksum.digest():
            raise ValueError("Checkpoint checksum mismatch")
        if f.read(1) or n < 1 or any(v <= 0 for v in values):
            raise ValueError("Invalid checkpoint contents")
    return n, tuple(values)


def write_fractional(
    path: Path, ar: Arithmetic, scaled, digits: int,
    *, line_width: int = 0, previous: Path | None = None,
    progress: Progress | None = None,
) -> str:
    """Write a generation and compare its entire prefix with the previous one."""
    if line_width < 0:
        raise ValueError("Line width must be non-negative")
    digest = hashlib.sha256()
    total = col = 0
    prior = previous.open("rb") if previous else None
    try:
        with path.open("wb") as f:
            for block in ar.fractional_blocks(scaled, digits):
                if prior:
                    expected = prior.read(len(block))
                    if block[:len(expected)] != expected:
                        raise ArithmeticError("New generation differs from previous prefix")
                digest.update(block)
                if line_width:
                    off = 0
                    while off < len(block):
                        take = min(line_width-col, len(block)-off)
                        f.write(block[off:off+take])
                        off += take
                        col += take
                        if col == line_width:
                            f.write(b"\n")
                            col = 0
                else:
                    f.write(block)
                total += len(block)
                if progress:
                    progress(total)
            if line_width and col:
                f.write(b"\n")
            if total != digits or (prior and prior.read(1)):
                raise ArithmeticError("Unexpected output length")
            f.flush()
            os.fsync(f.fileno())
    finally:
        if prior:
            prior.close()
    return digest.hexdigest()


def write_pi_to_txt(
    num_digits: int, filename: str | Path = "pi_digits.txt",
    digits_per_line: int = 0, use_gmpy2: bool = True,
    progress_callback: Callable[[str], None] = print,
):
    """Compatibility entry point for the original CLI calculation function."""
    if num_digits < 0 or digits_per_line < 0:
        raise ValueError("Digits and line width must be non-negative")
    ar = Arithmetic(use_gmpy2)
    n = ar.terms_for(num_digits)
    progress_callback(f"Binary splitting: {n:,} terms")
    triple = ar.split(0, n)
    for guard in (20, 40, 80, 160):
        target = ar.terms_for(num_digits, guard)
        if target > n:
            triple = ar.merge(triple, ar.split(n, target))
            n = target
        scaled = ar.certified_integer(num_digits, n, triple, guard)
        if scaled is not None:
            break
    else:
        raise ArithmeticError("Unable to certify the requested precision")
    del triple
    progress_callback("Converting and writing certified digits")
    path = Path(filename)
    temp = path.with_name(path.name + ".partial")
    try:
        digest = write_fractional(temp, ar, scaled, num_digits, line_width=digits_per_line)
        os.replace(temp, path)
        fsync_dir(path.parent)
    finally:
        temp.unlink(missing_ok=True)
    progress_callback(f"Published {num_digits:,} decimal digits. SHA-256: {digest}")
    return digest
