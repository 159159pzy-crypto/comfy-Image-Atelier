"""Keep live proofs only as long as Comfy owns their weights.

A single short-lived handoff bridges preflight and cold execution. The execution
cache owns the loaded models, so an ordinary eviction still releases memory.
"""
from __future__ import annotations

import threading
import uuid
import weakref

from .model_protocol import validate_selection
from .model_source import ModelProof


class Source:
    def __init__(self, name, fingerprint):
        self.key = (name, fingerprint)
        self.revision = uuid.uuid4().hex
        self.proof = None
        self.issued = weakref.WeakSet()
        self.lock = threading.Lock()

    def acquire(self, folders):
        # No global lock around filesystem access or the full digest. Two
        # concurrent requests for this exact object share the same cold work.
        with self.lock:
            if self.proof is None:
                self.proof = ModelProof(folders, *self.key)
            else:
                self.proof.check(folders)
            return self.proof


class Sources:
    def __init__(self):
        self.lock = threading.Lock()
        self.live = weakref.WeakValueDictionary()
        self.pending = None
        self.timer = None

    def get(self, name, fingerprint):
        validate_selection(name, fingerprint)
        key = name, fingerprint
        with self.lock:
            source = self.live.get(key)
            if source is None or (source.proof is not None and source.proof.stream.closed):
                source = self.live[key] = Source(*key)
            return source

    def reserve(self, source):
        with self.lock:
            if source.issued or self.pending is source:
                return
            if self.timer:
                self.timer.cancel()
            self.pending = source
            self.timer = threading.Timer(60, self.expire, args=(source.revision,))
            self.timer.daemon = True
            self.timer.start()

    def expire(self, revision):
        with self.lock:
            if self.pending and self.pending.revision == revision:
                self.pending = None
                self.timer.cancel()
                self.timer = None

    def prepare(self, folders, name, fingerprint):
        source = self.get(name, fingerprint)
        proof = source.acquire(folders)
        self.reserve(source)
        return proof

    def issue(self, weights):
        with self.lock:
            weights.source.issued.add(weights)
        self.expire(weights.source.revision)

    def owns(self, weights):
        source = weights.source
        with self.lock:
            return self.live.get(source.key) is source and weights in source.issued
