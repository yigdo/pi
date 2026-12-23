"""Search an immutable, raw ASCII dataset using native mmap operations."""
from __future__ import annotations

import mmap
import os
from itertools import islice
from pathlib import Path
from time import perf_counter


class PiSearchEngine:
    CHUNK_SIZE = 8 * 1024**2

    def __init__(self, filename: str | Path):
        self.file = open(filename, "rb")
        try:
            self.data = mmap.mmap(self.file.fileno(), 0, access=mmap.ACCESS_READ) if os.fstat(self.file.fileno()).st_size else b""
        except Exception:
            self.file.close()
            raise

    @property
    def digit_count(self):
        return len(self.data)

    def close(self):
        if isinstance(self.data, mmap.mmap):
            self.data.close()
        self.file.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def digits(self, offset: int, limit: int):
        if offset < 0 or limit < 1:
            raise ValueError("Invalid offset or limit")
        return self.data[offset:offset+limit].decode("ascii")

    @staticmethod
    def validate(sequence: str):
        if not sequence or not sequence.isascii() or not sequence.isdigit():
            raise ValueError("Search sequence must contain ASCII digits only")
        return sequence.encode("ascii")

    def search(self, sequence: str, cursor: int = 0, limit: int = 100):
        pattern = self.validate(sequence)
        if cursor < 0 or limit < 1:
            raise ValueError("Invalid cursor or limit")
        start = perf_counter()
        positions = list(islice(self._positions(pattern, cursor), limit+1))
        more = len(positions) > limit
        positions = positions[:limit]
        return {
            "sequence": sequence,
            "data": [{"position": x} for x in positions],
            "pagination": {"cursor": cursor, "limit": limit,
                           "next_cursor": positions[-1] if more else None,
                           "has_more": more},
            "elapsed_ms": (perf_counter()-start)*1000,
        }

    def _positions(self, pattern, cursor=0):
        """Native bytes.find in bounded chunks. Extra bytes preserve cross-chunk
        matches; each match start belongs to exactly one primary chunk."""
        size = len(self.data)
        for begin in range(cursor, size, self.CHUNK_SIZE):
            primary = min(self.CHUNK_SIZE, size-begin)
            block = self.data[begin:begin+primary+len(pattern)-1]
            offset = 0
            find = block.find
            while (index := find(pattern, offset)) != -1 and index < primary:
                yield begin+index+1
                offset = index+1

    def count(self, sequence: str):
        pattern = self.validate(sequence)
        if len(pattern) == 1:
            return sum(self.data[i:i+self.CHUNK_SIZE].count(pattern)
                       for i in range(0, len(self.data), self.CHUNK_SIZE))
        return sum(1 for _ in self._positions(pattern))

    def frequencies(self):
        counts = [0]*10
        for i in range(0, len(self.data), 8*1024**2):
            block = self.data[i:i+8*1024**2]
            for digit in range(10):
                counts[digit] += block.count(bytes([48+digit]))
        return {str(d): n for d, n in enumerate(counts)}
