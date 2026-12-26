"""Regression tests for NPI active-design reuse and bounded waveform parser caches."""

from __future__ import annotations

import unittest

import server
from src import fsdb_parser, verdi_npi_backend as npi


class _FakeNpiSys:
    def __init__(self) -> None:
        self.init_calls = 0
        self.load_calls = 0

    def init(self, _args) -> int:
        self.init_calls += 1
        return 1

    def load_design(self, _args) -> int:
        self.load_calls += 1
        return 1


class _DummyParser:
    def __init__(self, path: str, closed: list[str]) -> None:
        self.path = path
        self._closed = closed

    def close(self) -> None:
        self._closed.append(self.path)


class TestMemoryLifecycleFixes(unittest.TestCase):
    def test_npi_ensure_loaded_reuses_active_design_across_instances(self) -> None:
        fake_sys = _FakeNpiSys()
        fake_netlist = object()
        orig_import = npi._import_pynpi
        orig_identity = npi.kdb_identity
        current_id = ["v1"]
        try:
            npi._import_pynpi = lambda: (fake_sys, fake_netlist)
            npi.kdb_identity = lambda _path: (current_id[0],)

            first = npi.VerdiNpiBackend()
            self.assertTrue(first._ensure_loaded("/fake/simv.daidir", "tb_top"))
            self.assertEqual(fake_sys.load_calls, 1)

            # A newly instantiated backend (as created per request by select_backend)
            # must reuse the process-active KDB without calling npisys.load_design again.
            second = npi.VerdiNpiBackend()
            self.assertTrue(second._ensure_loaded("/fake/simv.daidir", "tb_top"))
            self.assertEqual(fake_sys.load_calls, 1)
            self.assertEqual(second._state, "ready")
            self.assertEqual(second._loaded_kdb, "/fake/simv.daidir")
            self.assertEqual(second._loaded_top, "tb_top")

            # If the KDB on disk changes (e.g. after recompile), identity changes and
            # _ensure_loaded must reload the design.
            current_id[0] = "v2"
            third = npi.VerdiNpiBackend()
            self.assertTrue(third._ensure_loaded("/fake/simv.daidir", "tb_top"))
            self.assertEqual(fake_sys.load_calls, 2)
        finally:
            npi._import_pynpi = orig_import
            npi.kdb_identity = orig_identity
            npi._NPI_INITIALIZED_IDS.discard(id(fake_sys))
            npi._NPI_ACTIVE_DESIGNS.pop(id(fake_sys), None)
            npi._NPI_ACTIVE_DESIGN_META.pop(id(fake_sys), None)
            npi._NPI_LOAD_GENERATIONS.pop(id(fake_sys), None)

    def test_parser_cache_lru_eviction_closes_oldest(self) -> None:
        orig_cache = server._parser_cache
        orig_max = server._PARSER_CACHE_MAX
        closed: list[str] = []
        try:
            server._parser_cache = {}
            server._PARSER_CACHE_MAX = 2
            for idx in range(4):
                key = f"/fake/wave_{idx}.fsdb"
                server._parser_cache[key] = ((idx,), _DummyParser(key, closed))
                server._evict_parser_cache_locked(key)

            self.assertEqual(
                list(server._parser_cache.keys()),
                ["/fake/wave_2.fsdb", "/fake/wave_3.fsdb"],
            )
            self.assertEqual(closed, ["/fake/wave_0.fsdb", "/fake/wave_1.fsdb"])

            # Touch wave_2 so wave_3 becomes the LRU victim.
            server._lru_touch(server._parser_cache, "/fake/wave_2.fsdb")
            server._parser_cache["/fake/wave_4.fsdb"] = (
                (4,),
                _DummyParser("/fake/wave_4.fsdb", closed),
            )
            server._evict_parser_cache_locked("/fake/wave_4.fsdb")
            self.assertEqual(
                list(server._parser_cache.keys()),
                ["/fake/wave_2.fsdb", "/fake/wave_4.fsdb"],
            )
            self.assertEqual(
                closed,
                ["/fake/wave_0.fsdb", "/fake/wave_1.fsdb", "/fake/wave_3.fsdb"],
            )
        finally:
            server._parser_cache = orig_cache
            server._PARSER_CACHE_MAX = orig_max

    def test_fsdb_parser_shares_single_scratch_buffer(self) -> None:
        p1 = fsdb_parser.FSDBParser("/fake/a.fsdb")
        p2 = fsdb_parser.FSDBParser("/fake/b.fsdb")
        self.assertIs(p1._get_buf(), p2._get_buf())


if __name__ == "__main__":
    unittest.main()
