"""Access, worker-control and interruption regression tests."""
import base64
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from pi_calc.access import AccessConfig, TokenBuckets
from pi_calc.api import create_app
from pi_calc.engine import Arithmetic, load_checkpoint
from pi_calc.state import Store
from pi_calc.worker import run_worker

PASSWORD = "test-password-123456789"
AUTH = {"Authorization": "Basic " + base64.b64encode(f"admin:{PASSWORD}".encode()).decode()}
CONTROL = {**AUTH, "X-Pi-Control": "1"}


class AccessTest(unittest.TestCase):
    def test_missing_credentials_fail_closed(self):
        with tempfile.TemporaryDirectory() as root:
            with unittest.mock.patch.dict(os.environ, {"PI_AUTH_PASSWORD": "", "PI_AUTH_PASSWORD_FILE": ""}):
                with self.assertRaises(ValueError):
                    with TestClient(create_app(root)):
                        pass

    def test_auth_brute_force_limit_and_docs(self):
        cfg = AccessConfig("admin", PASSWORD, failed_auth_per_minute=2)
        with tempfile.TemporaryDirectory() as root, TestClient(create_app(root, access=cfg)) as client:
            self.assertEqual(client.get("/health").status_code, 200)
            invalid = client.get("/docs")
            self.assertEqual(invalid.status_code, 401)
            self.assertIn("Basic", invalid.headers["www-authenticate"])
            self.assertEqual(client.get("/v1/info", headers={"Authorization":"Basic XXX"}).status_code, 401)
            blocked = client.get("/v1/info", headers=AUTH)
            self.assertEqual(blocked.status_code, 429)
            self.assertIn("retry-after", blocked.headers)

    def test_auth_and_rate_limits(self):
        cfg = AccessConfig("admin", PASSWORD, scans_per_minute=1,
                           controls_per_minute=5, requests_per_minute=30)
        with tempfile.TemporaryDirectory() as root, TestClient(create_app(root, access=cfg, managed=True)) as client:
            self.assertEqual(client.get("/docs", headers=AUTH).status_code, 200)
            schema = client.get("/openapi.json", headers=AUTH).json()
            self.assertEqual(schema["components"]["securitySchemes"]["BasicAuth"]["scheme"], "basic")
            self.assertEqual(client.post("/stop", headers=AUTH).status_code, 400)
            x = client.post("/stop", headers=CONTROL)
            self.assertEqual(x.status_code, 202)
            self.assertFalse(x.json()["control"]["desired_running"])
            self.assertEqual(client.get("/v1/progress", headers=AUTH).json()["control"]["desired_running"], False)
            self.assertEqual(client.post("/v1/start", headers=CONTROL).status_code, 202)
            self.assertTrue(Store(root).control()["desired_running"])
            Store(root).set_draining(True)
            self.assertEqual(client.post("/stop", headers=CONTROL).status_code, 409)
            self.assertEqual(client.get("/v1/search?sequence=12", headers=AUTH).status_code, 503)
            rate = client.get("/v1/stats", headers=AUTH)
            self.assertEqual(rate.status_code, 429)
            self.assertIn("retry-after", rate.headers)
            self.assertEqual(client.get("/v1/info", headers=AUTH).status_code, 200)

    def test_standalone_api_does_not_claim_control(self):
        with tempfile.TemporaryDirectory() as root, TestClient(
            create_app(root, access=AccessConfig("admin", PASSWORD), managed=False)
        ) as client:
            self.assertEqual(client.post("/stop", headers=CONTROL).status_code, 503)
            self.assertTrue(Store(root).control()["desired_running"])

    def test_general_limit_and_bucket_refill(self):
        cfg = AccessConfig("admin", PASSWORD, requests_per_minute=2)
        with tempfile.TemporaryDirectory() as root, TestClient(create_app(root, access=cfg)) as client:
            self.assertEqual(client.get("/v1/info", headers=AUTH).status_code, 200)
            self.assertEqual(client.get("/v1/progress", headers=AUTH).status_code, 200)
            self.assertEqual(client.get("/v1/info", headers=AUTH).status_code, 429)
        t = [0.0]
        bucket = TokenBuckets(clock=lambda: t[0])
        self.assertEqual(bucket.consume("test", 2), 0)
        self.assertEqual(bucket.consume("test", 2), 0)
        self.assertEqual(bucket.retry_if_empty("test", 2), 30)
        t[0] = 30
        self.assertEqual(bucket.consume("test", 2), 0)
        self.assertEqual(bucket.consume("test", 2), 30)


class CooperativePauseTest(unittest.TestCase):
    def test_prefix_unwinds_correctly(self):
        ar = Arithmetic(False)
        for cut in range(1, 32):
            worked = [0]
            def progress(n):
                worked[0] = n
            end, partial = ar.split_prefix(0, 32, lambda: worked[0] >= cut, progress)
            self.assertEqual(end, cut)
            self.assertEqual(partial, ar.split(0, cut))

    def test_partial_worker_checkpoint_then_resume(self):
        with tempfile.TemporaryDirectory() as root:
            calls = [0]
            def stop():
                calls[0] += 1
                return calls[0] >= 30
            run_worker(root, initial=1000, maximum=1000, checkpoint_terms=100,
                       stdlib=True, pause=0, stop_requested=stop)
            store = Store(root)
            progress = store.progress()
            self.assertEqual(progress["status"], "paused")
            self.assertEqual(progress["available_digits"], 0)
            n, triple = load_checkpoint(store.checkpoint, Arithmetic(False))
            self.assertGreater(n, 0)
            self.assertLess(n, Arithmetic.terms_for(1000))
            self.assertEqual(triple, Arithmetic(False).split(0, n))
            self.assertEqual(progress["checkpoint_terms"], n)
            run_worker(root, 1000, 1000, stdlib=True, pause=0)
            self.assertEqual(store.progress()["available_digits"], 1000)
            self.assertEqual(store.progress()["phase"], "maximum_reached")
            self.assertTrue((store.datasets / store.generation()["filename"]).read_bytes().startswith(b"14159265358979323846"))
