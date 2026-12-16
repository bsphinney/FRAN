"""A small bounded LRU for the caches that sit in front of outside services (Koina, UniProt, NCBI,
Unipept, Wikipedia).

Those caches are keyed by what a caller typed, so an unbounded dict is a slow memory leak a stranger
can drive. This keeps the dict-like calls the modules already use (`in`, `[]`, `get`, item
assignment), evicts the least recently used entry past `maxsize`, and has its own lock so it is safe
on its own. It never calls out while holding that lock, so a caller may hold its own lock around it
(the modules do) without any chance of a deadlock.
"""
from __future__ import annotations

import threading
from collections import OrderedDict

_MISSING = object()


class BoundedCache:
    def __init__(self, maxsize: int = 2048):
        if maxsize < 1:
            raise ValueError("maxsize must be >= 1")
        self.maxsize = maxsize
        self._d: OrderedDict = OrderedDict()
        self._lock = threading.Lock()

    def __contains__(self, key) -> bool:
        with self._lock:
            return key in self._d

    def __getitem__(self, key):
        with self._lock:
            val = self._d[key]            # KeyError propagates, as for a dict
            self._d.move_to_end(key)
            return val

    def get(self, key, default=None):
        with self._lock:
            val = self._d.get(key, _MISSING)
            if val is _MISSING:
                return default
            self._d.move_to_end(key)
            return val

    def __setitem__(self, key, value) -> None:
        with self._lock:
            self._d[key] = value
            self._d.move_to_end(key)
            while len(self._d) > self.maxsize:
                self._d.popitem(last=False)

    def __len__(self) -> int:
        with self._lock:
            return len(self._d)

    def clear(self) -> None:
        with self._lock:
            self._d.clear()
