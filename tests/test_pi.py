"""Run with: python -m unittest discover -s tests -v."""
import hashlib
import base64
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from pi_calc.api import create_app
from pi_calc.access import AccessConfig
from pi_calc.engine import (
    Arithmetic, HAS_GMPY2, load_checkpoint, save_checkpoint, write_pi_to_txt,
)
from pi_calc.search import PiSearchEngine
from pi_calc.state import Store
from pi_calc.worker import run_worker

PI100 = b"1415926535897932384626433832795028841971693993751058209749445923078164062862089986280348253421170679"


class EngineTest(unittest.TestCase):
    def test_exact_digits(self):
        for use_gmpy2 in ([False, True] if HAS_GMPY2 else [False]):
            with self.subTest(gmp=use_gmpy2), tempfile.TemporaryDirectory() as root:
                path = Path(root)/"pi.txt"
                for count in (0, 1, 10, 100):
                    digest = write_pi_to_txt(count, path, use_gmpy2=use_gmpy2, progress_callback=lambda _: None)
                    self.assertEqual(path.read_bytes(), PI100[:count])
                    self.assertEqual(digest, hashlib.sha256(PI100[:count]).hexdigest())
                write_pi_to_txt(100, path, 7, use_gmpy2, lambda _: None)
                self.assertEqual(b"".join(path.read_bytes().splitlines()), PI100)
                self.assertEqual(len(path.read_bytes().splitlines()[0]), 7)

    def test_incremental_split_and_checkpoint(self):
        for use_gmpy2 in ([False, True] if HAS_GMPY2 else [False]):
            ar = Arithmetic(use_gmpy2)
            triple = ar.split(0, 80)
            self.assertEqual(triple, ar.merge(ar.split(0, 31), ar.split(31, 80)))
            with tempfile.TemporaryDirectory() as root:
                path = Path(root)/"state.bin"
                save_checkpoint(path, 80, triple, ar)
                self.assertEqual(load_checkpoint(path, ar), (80, triple))
                raw = bytearray(path.read_bytes())
                raw[-1] ^= 1
                path.write_bytes(raw)
                with self.assertRaises(ValueError):
                    load_checkpoint(path, ar)

    def test_streamed_conversion(self):
        ar = Arithmetic(False)
        self.assertEqual(b"".join(ar.decimal_blocks(34005, 8, block=2)), b"00034005")
        with tempfile.TemporaryDirectory() as root:
            path = Path(root)/"pi"
            write_pi_to_txt(15_000, path, use_gmpy2=False, progress_callback=lambda _: None)
            self.assertEqual(path.stat().st_size, 15_000)
            self.assertTrue(path.read_bytes().startswith(PI100))


class SearchTest(unittest.TestCase):
    def test_paginate_overlaps_across_chunks(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root)/"digits"
            path.write_bytes(b"00000100100")
            with PiSearchEngine(path) as engine, patch.object(engine, "CHUNK_SIZE", 3):
                first = engine.search("00", limit=2)
                self.assertEqual(first["data"], [{"position": 1}, {"position": 2}])
                self.assertTrue(first["pagination"]["has_more"])
                second = engine.search("00", cursor=first["pagination"]["next_cursor"], limit=10)
                self.assertEqual([x["position"] for x in second["data"]], [3, 4, 7, 10])
                self.assertFalse(second["pagination"]["has_more"])
                self.assertEqual(engine.count("00"), 6)
                self.assertEqual(engine.count("0"), 9)
                self.assertEqual(engine.digits(4, 4), "0100")
                self.assertEqual(engine.frequencies()["1"], 2)
                self.assertEqual(engine.search("99")["data"], [])
                self.assertEqual(engine.search("00000100100")["data"], [{"position": 1}])
                with self.assertRaises(ValueError):
                    engine.search("1.2")

    def test_cli_legacy_and_wrapped(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root)/"pi.txt"
            subprocess.run([sys.executable, "-m", "pi_calc", "100", "--stdlib",
                            "-w", "7", "-o", str(path)], check=True, capture_output=True)
            result = subprocess.check_output([sys.executable, "-m", "pi_calc", "search",
                                               PI100[4:12].decode(), "-f", str(path)])
            self.assertEqual(json.loads(result)["data"], [{"position": 5}])


class WorkerAPITest(unittest.TestCase):
    def test_worker_resume_and_api(self):
        with tempfile.TemporaryDirectory() as root:
            with TestClient(create_app(root, access=AccessConfig("admin", "test-password-123456789")),
                            headers={"Authorization": "Basic " + base64.b64encode(
                                b"admin:test-password-123456789").decode()}) as client:
                self.assertEqual(client.get("/v1/info").json()["decimal_digits"], 0)
                self.assertEqual(client.get("/v1/digits").status_code, 503)
                run_worker(root, 100, 400, checkpoint_terms=3, stdlib=True, once=True, pause=0)
                store = Store(root)
                first = store.generation()
                self.assertEqual(first["digits"], 100)
                n, _ = load_checkpoint(store.checkpoint, Arithmetic(False))
                self.assertGreater(n, 0)

                page = client.get("/v1/digits", params={"offset": 90, "limit": 5}).json()
                self.assertEqual(page["data"], PI100[90:95].decode())
                self.assertEqual(page["pagination"]["next_offset"], 95)

                run_worker(root, 100, 400, checkpoint_terms=3, stdlib=True, pause=0)
                self.assertEqual(client.get("/v1/info").json()["decimal_digits"], 400)
                self.assertEqual(client.get("/v1/progress").json()["phase"], "maximum_reached")
                self.assertEqual(client.get("/health").json()["dataset_ready"], True)
                self.assertGreater(load_checkpoint(store.checkpoint, Arithmetic(False))[0], n)

                tail = client.get("/v1/digits", params={
                    "generation": page["generation"], "offset": 95, "limit": 10,
                }).json()
                self.assertEqual(tail["data"], PI100[95:].decode())
                self.assertFalse(tail["pagination"]["has_more"])

                p1 = client.get("/v1/search", params={"sequence": "1", "limit": 2}).json()
                p2 = client.get("/v1/search", params={"sequence": "1", "limit": 2,
                                "cursor": p1["pagination"]["next_cursor"],
                                "generation": p1["generation"]}).json()
                digits = (store.datasets/store.generation()["filename"]).read_bytes()
                matches = [i+1 for i,d in enumerate(digits) if d == 49]
                self.assertEqual([m["position"] for m in p1["data"]+p2["data"]], matches[:4])
                self.assertEqual(client.get("/v1/search/count?sequence=1").json()["count"], len(matches))
                self.assertEqual(sum(client.get("/v1/stats").json()["frequencies"].values()), 400)
                self.assertEqual(client.get("/v1/download?generation=100").content, PI100)
                self.assertEqual(client.get("/v1/download?generation=100").headers["x-pi-sha256"],
                                 hashlib.sha256(PI100).hexdigest())
                g1 = client.get("/v1/generations?limit=1").json()
                self.assertEqual(g1["data"][0]["digits"], 400)
                g2 = client.get("/v1/generations", params={"cursor": g1["pagination"]["next_cursor"]}).json()
                self.assertEqual([g["digits"] for g in g2["data"]], [200, 100])
                self.assertEqual(client.get("/v1/search?sequence=abc").status_code, 422)
                self.assertEqual(client.get("/v1/search?sequence=1&cursor=401").status_code, 416)
                self.assertEqual(client.get("/v1/digits?generation=101").status_code, 404)
                self.assertEqual(client.get("/v1/digits?offset=400").json()["data"], "")
