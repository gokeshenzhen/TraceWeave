"""Rebuildable byte-range directory for large immutable connectivity archives."""
from __future__ import annotations

from collections.abc import Mapping
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace

from config import _default_cache_root
from .cancellation import check_cancelled
from .connectivity_ir import (
    CONNECTIVITY_IR_VERSION, _binding_from_dict, _coverage_from_dict,
    _definition_from_dict, _instance_from_dict,
)
from .connectivity_query import ConnectivityQueryEngine
from .source_graph_archive import ArchiveError, MAX_BODY, encode, sha

# Below this size a single sequential JSON read is cheaper than two directories
# and a set of seeks. Both formats retain identical query semantics.
INDEX_THRESHOLD = 128 * 1024
ROWS = "ir/records.jsonl"


def write_records(file, payload):
    header = {k: v for k, v in payload.items() if k not in ("definitions", "instances", "bindings")}
    def rows():
        yield "header", header
        for kind in ("definitions", "instances", "bindings"):
            for value in payload[kind]:
                yield kind, value
    digest = hashlib.sha256()
    with file.open("xb") as stream:
        for kind, value in rows():
            check_cancelled()
            raw = encode([kind, value]) + b"\n"
            stream.write(raw)
            digest.update(raw)
        stream.flush()
        os.fsync(stream.fileno())
        return dict(bytes=stream.tell(), sha256=digest.hexdigest())


def scan_records(path, spec):
    data = dict(definitions={}, instances={}, bindings={}, endpoints={}, names={})
    offset = 0
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for raw in stream:
            check_cancelled()
            digest.update(raw)
            kind, value = json.loads(raw)
            coord = (offset, len(raw), sha(raw))
            offset += len(raw)
            if offset > MAX_BODY:
                raise ArchiveError("source_graph_archive_size_mismatch")
            if kind == "header":
                data["header"] = value
            elif kind == "definitions":
                key = value["definition_id"]
                data[kind][key] = coord
                data["names"].setdefault(value["name"], []).append(key)
            elif kind == "instances":
                data[kind][value["path"]] = coord
            elif kind == "bindings":
                key = value["binding_id"]
                data[kind][key] = coord
                touched = {(s["instance_path"], s["symbol"]) for m in value["mappings"]
                           for s in (m["source"], m["target"]) if s is not None}
                for instance, symbol in sorted(touched):
                    data["endpoints"].setdefault(instance, {}).setdefault(symbol, []).append(key)
            else:
                raise ArchiveError("source_graph_archive_record_invalid")
    if offset != spec["bytes"] or digest.hexdigest() != spec["sha256"]:
        raise ArchiveError("source_graph_archive_digest_mismatch")
    return encode(data)


def save_index(artifact, raw):
    path = index_path(artifact)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        tmp = Path(stream.name)
        try:
            stream.write(raw)
            stream.flush()
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


def index_path(artifact):
    return _default_cache_root() / "source_graph/indexes" / artifact / "v1/directory.json"


class _RecordTable(Mapping):
    def __init__(self, coords, loader):
        self.coords = coords
        self.__read = lru_cache(maxsize=128)(loader)

    def __len__(self):
        return len(self.coords)

    def __iter__(self):
        return iter(self.coords)

    def __contains__(self, key):
        return key in self.coords

    def __getitem__(self, key):
        return self.__read(tuple(self.coords[key]))


class _SignalTable:
    def __init__(self, neighborhood, name):
        self.neighborhood = neighborhood
        self.name = name

    def get(self, key, default=None):
        engine = self.neighborhood(*key)
        return getattr(engine, self.name).get(key, default)


class IndexedQueryEngine(ConnectivityQueryEngine):
    """Run the existing bounded traversals, materializing only queried endpoints."""
    def __init__(self, path, index):
        self.decoded_records = 0
        self.names = index["names"]
        def table(kind, decode):
            def load(coord):
                check_cancelled()
                offset, size, digest = coord
                with path.open("rb") as stream:
                    stream.seek(offset)
                    raw = stream.read(size)
                if len(raw) != size or sha(raw) != digest:
                    raise ArchiveError("source_graph_archive_digest_mismatch")
                self.decoded_records += 1
                return decode(json.loads(raw)[1])
            return _RecordTable(index[kind], load)
        self._definitions = self._definition_view = table("definitions", _definition_from_dict)
        self._instances = self._instance_view = table("instances", _instance_from_dict)
        bindings = table("bindings", _binding_from_dict)
        header = index["header"]
        if header["ir_version"] != CONNECTIVITY_IR_VERSION:
            raise ArchiveError("source_graph_archive_version_unsupported")
        self.ir = SimpleNamespace(coverage=_coverage_from_dict(header["coverage"]),
            metadata=tuple(map(tuple, header["metadata"])), top_instances=tuple(header["top_instances"]),
            instances=self._instances.values(), definitions=self._definitions.values(),
            frontend_name=header["frontend_name"], frontend_version=header["frontend_version"])
        endpoints = index["endpoints"]

        @lru_cache(maxsize=32)
        def neighborhood(instance_path, symbol):
            instance = self._instances[instance_path]
            rows = (bindings[k] for k in endpoints.get(instance_path, {}).get(symbol, ()))
            # Use precisely the same edge orientation, assignment roles and sorting as a cold build.
            return ConnectivityQueryEngine(SimpleNamespace(definition_index=self._definitions,
                instance_index=self._instances, instances=(instance,), bindings=rows))
        for name in ("_incoming", "_outgoing", "_constant_incoming", "_unresolved_incoming",
                     "_writes", "_reads", "_path_outgoing", "_path_exclusions"):
            setattr(self, name, _SignalTable(neighborhood, name))

    def _definition_by_name(self, name):
        ids = self.names.get(name, ())
        if name in self._definitions:
            return self._definitions[name]
        if len(ids) != 1:
            raise KeyError(name)
        return self._definitions[ids[0]]


def read_index(directory, manifest):
    body = directory / ROWS
    spec = manifest["files"][ROWS]
    if body.stat().st_size != spec["bytes"]:
        raise ArchiveError("source_graph_archive_size_mismatch")
    path = index_path(manifest["artifact_id"])
    expected = manifest["index_sha256"]
    try:
        raw = path.read_bytes() if path.stat().st_size <= MAX_BODY else b""
    except FileNotFoundError:
        raw = b""
    recovered = sha(raw) != expected
    if recovered:
        raw = scan_records(body, spec)
        if sha(raw) != expected:
            raise ArchiveError("source_graph_archive_index_mismatch")
        save_index(manifest["artifact_id"], raw)
    return IndexedQueryEngine(body, json.loads(raw)), int(recovered), len(raw)
