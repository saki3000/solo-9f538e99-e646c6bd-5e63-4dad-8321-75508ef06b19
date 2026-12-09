"""End-to-end tests for the HTTP diagnostic API.

Starts the real server in a child process on a loopback port and drives it
over HTTP, so the wire contract is tested as a client would use it.

Run with:  python3 -I -m unittest discover -s tests -t . -v
"""

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from qc_diag import elf  # noqa: E402

SAMPLES = os.path.join(ROOT, "samples")
V1_ID = elf.parse_build_id(open(os.path.join(SAMPLES, "libqc_grader-v1.so"), "rb").read())
V2_ID = elf.parse_build_id(open(os.path.join(SAMPLES, "libqc_grader-v2.so"), "rb").read())
NOCB_ID = elf.parse_build_id(
    open(os.path.join(SAMPLES, "libqc_grader-nocb.so"), "rb").read()
)


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class ServerProcess:
    def __init__(self):
        self.port = _free_port()
        self.workdir = tempfile.mkdtemp(prefix="qc-e2e-")
        env = dict(os.environ)
        env.setdefault("PYTHONDONTWRITEBYTECODE", "1")
        self.proc = subprocess.Popen(
            [
                sys.executable,
                "-I",
                os.path.join(ROOT, "qcdiag.py"),
                "--port",
                str(self.port),
                "--workdir",
                self.workdir,
                "--quiet",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        self.base = f"http://127.0.0.1:{self.port}"
        deadline = time.time() + 10
        while time.time() < deadline:
            try:
                self.get("/health")
                return
            except Exception:
                if self.proc.poll() is not None:
                    out, err = self.proc.communicate()
                    raise RuntimeError(f"server exited: {out!r} {err!r}")
                time.sleep(0.05)
        raise RuntimeError("server did not start")

    def close(self):
        self.proc.terminate()
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
        import shutil

        shutil.rmtree(self.workdir, ignore_errors=True)

    def request(self, method, path, body=None):
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(
            self.base + path,
            data=data,
            headers={"Content-Type": "application/json"},
            method=method,
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                raw = resp.read()
                return resp.status, json.loads(raw) if raw else None
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            return exc.code, json.loads(raw) if raw else None

    def get(self, path):
        return self.request("GET", path)

    def post(self, path, body=None):
        return self.request("POST", path, body)


class ApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = ServerProcess()

    @classmethod
    def tearDownClass(cls):
        cls.srv.close()

    def make_replay(self, tl, **kw):
        status, body = self.srv.post("/replays/batch", {"timeline": tl, **kw})
        self.assertEqual(status, 201, body)
        return body["replay_id"], body["state"]

    def test_health_and_samples(self):
        status, health = self.srv.get("/health")
        self.assertEqual(status, 200)
        self.assertTrue(health["ok"])
        self.assertEqual(health["limits"]["max_batches"], 64)
        self.assertEqual(health["limits"]["backlog_capacity"], 8)
        status, samples = self.srv.get("/samples")
        self.assertEqual(status, 200)
        names = {s["name"]: s["build_id"] for s in samples["samples"]}
        self.assertEqual(names.get("libqc_grader-v1.so"), V1_ID)
        self.assertEqual(names.get("libqc_grader-v2.so"), V2_ID)

    def test_swap_attribution_end_to_end(self):
        tl = [
            {"type": "dispatch", "batch_no": "B1"},
            {"type": "dispatch", "batch_no": "B2"},
            {"type": "complete", "batch_no": "B1"},
            {"type": "swap", "source": "libqc_grader-v2.so"},
            {"type": "complete", "batch_no": "B2"},
            {"type": "dispatch", "batch_no": "B3"},
            {"type": "complete", "batch_no": "B3"},
        ]
        rid, state = self.make_replay(tl)
        status, body = self.srv.post(f"/replays/{rid}/claim", {"max": 10})
        self.assertEqual(status, 200, body)
        results = {r["batch_no"]: r for r in body["results"]}
        self.assertEqual([r["batch_no"] for r in body["results"]], ["B1", "B2", "B3"])
        self.assertEqual(results["B1"]["build_id"], V1_ID)
        self.assertEqual(results["B2"]["build_id"], V1_ID)
        self.assertEqual(results["B3"]["build_id"], V2_ID)
        self.assertTrue(results["B2"]["completed_after_swap"])
        self.assertNotEqual(
            results["B1"]["callback_addr"], results["B3"]["callback_addr"]
        )

    def test_claim_after_unload_via_http(self):
        tl = [
            {"type": "dispatch", "batch_no": "OLD"},
            {"type": "swap", "source": "libqc_grader-v2.so"},
            {"type": "dispatch", "batch_no": "NEW"},
            {"type": "complete", "batch_no": "NEW"},
            {"type": "complete", "batch_no": "OLD"},
        ]
        rid, _ = self.make_replay(tl)
        status, state = self.srv.get(f"/replays/{rid}")
        self.assertEqual(status, 200)
        gens = {g["generation"]: g for g in state["generations"]}
        self.assertFalse(gens[1]["loaded"])
        status, body = self.srv.post(f"/replays/{rid}/claim", {"max": 5})
        self.assertEqual(status, 200)
        old = [r for r in body["results"] if r["batch_no"] == "OLD"][0]
        self.assertEqual(old["build_id"], V1_ID)
        self.assertEqual(old["callback_addr"], gens[1]["callback_addr"])

    def test_pause_and_resume_with_peak_and_pauses(self):
        tl = [{"type": "dispatch", "batch_no": f"X{i}"} for i in range(12)]
        tl += [{"type": "complete", "batch_no": f"X{i}"} for i in range(12)]
        tl.append({"type": "swap", "source": "libqc_grader-v2.so"})
        rid, state = self.make_replay(tl)
        self.assertEqual(state["state"], "paused_waiting_for_read")
        self.assertEqual(state["backlog"], 8)
        self.assertEqual(state["stats"]["backlog_peak"], 8)
        self.assertEqual(state["stats"]["read_pauses"], 1)

        claimed = []
        while True:
            status, body = self.srv.post(f"/replays/{rid}/claim", {"max": 4})
            self.assertEqual(status, 200)
            claimed.extend(r["batch_no"] for r in body["results"])
            if body["done"] and not body["backlog"]:
                break
        self.assertEqual(len(claimed), 12)
        self.assertEqual(len(set(claimed)), 12)
        status, stats = self.srv.get(f"/replays/{rid}/stats")
        self.assertEqual(stats["backlog_peak"], 8)
        self.assertEqual(stats["read_pauses"], 1)
        self.assertEqual(stats["claimed"], 12)

    def test_results_endpoint_and_limit(self):
        tl = [{"type": "dispatch", "batch_no": f"Y{i}"} for i in range(4)]
        tl += [{"type": "complete", "batch_no": f"Y{i}"} for i in range(4)]
        tl.append({"type": "swap", "source": "libqc_grader-v2.so"})
        rid, _ = self.make_replay(tl)
        status, body = self.srv.post(f"/replays/{rid}/claim", {"max": 2})
        self.assertEqual(status, 200)
        self.assertEqual(len(body["results"]), 2)
        status, body = self.srv.get(f"/replays/{rid}/results?limit=1")
        self.assertEqual(status, 200)
        self.assertEqual(body["count"], 1)
        status, body = self.srv.get(f"/replays/{rid}/results")
        self.assertEqual(body["count"], 2)

    def test_manual_advance(self):
        tl = [
            {"type": "dispatch", "batch_no": "M1"},
            {"type": "complete", "batch_no": "M1"},
            {"type": "swap", "source": "libqc_grader-v2.so"},
        ]
        rid, state = self.make_replay(tl, auto_start=False)
        self.assertEqual(state["stats"]["events_processed"], 0)
        status, body = self.srv.post(f"/replays/{rid}/claim", {"max": 1})
        self.assertEqual(status, 200)
        self.assertEqual(body["results"], [])
        status, body = self.srv.post(f"/replays/{rid}/advance", {"steps": 1})
        self.assertEqual(status, 200)
        self.assertEqual(body["stats"]["events_processed"], 1)
        status, body = self.srv.post(f"/replays/{rid}/advance", {})
        self.assertEqual(body["state"], "done")

    def test_error_codes(self):
        status, body = self.srv.get("/replays/nope")
        self.assertEqual(status, 404)
        status, body = self.srv.post("/replays/batch", {"timeline": []})
        self.assertEqual(status, 400)
        status, body = self.srv.post("/replays/batch", {"timeline": [
            {"type": "dispatch", "batch_no": "A"},
            {"type": "swap", "source": "libqc_grader-v2.so"},
        ]})
        self.assertEqual(status, 400)
        status, body = self.srv.post("/replays/batch", {"timeline": [
            {"type": "dispatch", "batch_no": "A"},
            {"type": "complete", "batch_no": "A"},
        ]})
        self.assertEqual(status, 400)
        self.assertIn("swap", body["error"])
        # Raw, non-JSON body is rejected as a 400 rather than crashing.
        req = urllib.request.Request(
            self.srv.base + "/replays/batch",
            data=b"{not json",
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            urllib.request.urlopen(req, timeout=10)
        except urllib.error.HTTPError as exc:
            self.assertEqual(exc.code, 400)
        else:
            self.fail("invalid JSON body was accepted")

    def test_duplicate_replay_id_rejected(self):
        tl = [
            {"type": "dispatch", "batch_no": "D"},
            {"type": "complete", "batch_no": "D"},
            {"type": "swap", "source": "libqc_grader-v2.so"},
        ]
        self.make_replay(tl, replay_id="fixed-id")
        status, body = self.srv.post("/replays/batch", {"timeline": tl, "replay_id": "fixed-id"})
        self.assertEqual(status, 400)

    def test_sixty_four_batches(self):
        tl = [{"type": "dispatch", "batch_no": f"Z{i:02d}"} for i in range(64)]
        tl += [{"type": "complete", "batch_no": f"Z{i:02d}"} for i in range(64)]
        tl.append({"type": "swap", "source": "libqc_grader-v2.so"})
        rid, state = self.make_replay(tl)
        seen = []
        rounds = 0
        while True:
            status, body = self.srv.post(f"/replays/{rid}/claim", {"max": 8})
            self.assertEqual(status, 200)
            seen.extend(r["batch_no"] for r in body["results"])
            rounds += 1
            if body["done"] and not body["backlog"]:
                break
            self.assertLess(rounds, 100)
        self.assertEqual(len(seen), 64)
        self.assertEqual(len(set(seen)), 64)
        status, stats = self.srv.get(f"/replays/{rid}/stats")
        self.assertEqual(stats["backlog_peak"], 8)

    def test_close_replay(self):
        tl = [
            {"type": "dispatch", "batch_no": "C"},
            {"type": "complete", "batch_no": "C"},
            {"type": "swap", "source": "libqc_grader-v2.so"},
        ]
        rid, _ = self.make_replay(tl)
        status, body = self.srv.post(f"/replays/{rid}/close")
        self.assertEqual(status, 200)
        status, body = self.srv.get(f"/replays/{rid}")
        self.assertEqual(status, 404)


class FailedSwapApiTests(unittest.TestCase):
    """HTTP contract for a swap whose source is an incompatible build."""

    @classmethod
    def setUpClass(cls):
        cls.srv = ServerProcess()

    @classmethod
    def tearDownClass(cls):
        cls.srv.close()

    def _swap_sandbox(self):
        return os.path.join(SAMPLES, "libqc_grader-nocb.so")

    def make_replay(self, tl, **kw):
        status, body = self.srv.post("/replays/batch", {"timeline": tl, **kw})
        self.assertEqual(status, 201, body)
        return body["replay_id"], body["state"]

    def test_claim_after_failed_swap_returns_backlog_and_reports_status(self):
        tl = [{"type": "dispatch", "batch_no": f"L{i}"} for i in range(9)]
        tl += [{"type": "complete", "batch_no": f"L{i}"} for i in range(9)]
        tl.append({"type": "swap", "source": "libqc_grader-nocb.so"})
        rid, state = self.make_replay(tl)
        self.assertEqual(state["state"], "paused_waiting_for_read")
        self.assertEqual(state["backlog"], 8)

        status, body = self.srv.post(f"/replays/{rid}/claim", {"max": 8})
        self.assertEqual(status, 200, body)
        # The claim still delivers what it took out of the backlog.
        self.assertEqual(body["count"], 8)
        self.assertEqual([r["batch_no"] for r in body["results"]],
                         [f"L{i}" for i in range(8)])
        self.assertEqual(body["state"], "failed_swap")
        self.assertTrue(body["failed"])
        self.assertEqual(body["failure"]["event"], "swap")
        self.assertIn("qc_callback", body["failure"]["reason"])

        status, state = self.srv.get(f"/replays/{rid}")
        self.assertEqual(status, 200)
        self.assertEqual(state["state"], "failed_swap")
        self.assertEqual(state["next_step"], "swap")
        self.assertEqual(state["failure"]["source"], self._swap_sandbox())
        self.assertEqual(state["stats"]["claimed"], 8)
        self.assertEqual(state["stats"]["swap_failures"], 1)

        status, results = self.srv.get(f"/replays/{rid}/results")
        self.assertEqual(results["count"], 8)
        for entry in results["results"]:
            self.assertEqual(entry["build_id"], V1_ID)
            self.assertEqual(entry["plugin_generation"], 1)

        # Only the successfully loaded generation is on disk.
        rdir = os.path.join(self.srv.workdir, rid, "work", "generations")
        self.assertEqual(os.listdir(rdir), ["gen-0001.so"])
        # And the live plugin file in the replay directory is still v1.
        live = os.path.join(self.srv.workdir, rid, "libqc_grader-v1.so")
        with open(live, "rb") as fh, open(os.path.join(SAMPLES, "libqc_grader-v1.so"), "rb") as old:
            self.assertEqual(fh.read(), old.read())

    def test_retry_until_source_is_fixed_via_advance(self):
        src = os.path.join(SAMPLES, "libqc_grader-nocb.so")
        tl = [
            {"type": "dispatch", "batch_no": "OLD"},
            {"type": "complete", "batch_no": "OLD"},
            {"type": "swap", "source": src},
            {"type": "dispatch", "batch_no": "NEW"},
            {"type": "complete", "batch_no": "NEW"},
        ]
        rid, _ = self.make_replay(tl)
        self.assertEqual(self.srv.get(f"/replays/{rid}")[1]["state"], "failed_swap")
        # Retrying while the incompatible file is still in place must stay
        # failed (no partial install) and must not raise.
        status, state = self.srv.post(f"/replays/{rid}/advance", {})
        self.assertEqual(status, 200, state)
        self.assertEqual(state["state"], "failed_swap")
        self.assertEqual(state["stats"]["swap_failures"], 2)
        self.assertEqual(state["next_step"], "swap")
        # The batch dispatched before the swap is still claimable and attributed.
        status, body = self.srv.post(f"/replays/{rid}/claim", {"max": 1})
        self.assertEqual(status, 200)
        self.assertEqual(body["count"], 1)
        self.assertEqual(body["results"][0]["build_id"], V1_ID)
