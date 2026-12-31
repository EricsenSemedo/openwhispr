"""Idle models sleep and wake. Fake processes only; no real model is started.

    python -I tests\\test_idle_sleep.py

The end-to-end tests run the real supervisor, its control socket and the real
adapter code against a small fake speech server and a fake cleanup model.
"""
import importlib.util
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import urllib.request

LOCAL = Path(__file__).resolve().parents[3]
spec = importlib.util.spec_from_file_location("supervisor", Path(__file__).resolve().parents[1] / "local_asr_supervisor.py")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
sys.path.insert(0, str(LOCAL / "adapter"))
import flow_power  # noqa: E402
import local_cleanup_shim as shim  # noqa: E402

module.report = lambda *a, **k: None
shim.log = lambda event, **fields: LOG.append((event, fields))
LOG = []
IDLE = 900.0


class Child:
    returncode, killed = None, False
    def __init__(self, name): self.name, self.pid = name, id(self) % 100000
    def poll(self): return self.returncode
    def kill(self): self.killed = True; self.returncode = 1
    def wait(self, timeout=None): return self.returncode


class Lifetime:
    def assign(self, child): pass
    def close(self): pass


class Rules(unittest.TestCase):
    """The supervisor's decisions, on a clock the test moves."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.tmp, self.now, self.idle = tmp.name, 0.0, IDLE
        self.started, self.loads = [], {}  # loads: name -> False while it can't get ready
        services = [{"name": n, "port": p, "healthUrl": "", "executable": n, "args": [], "cwd": self.tmp}
            for n, p in (("nemo", 1), ("adapter", 2), ("cleanup-llm", 3))]
        self.ports = {s["port"]: s["name"] for s in services}
        def launch(args, **kwargs):
            self.started.append(Child(args[0])); return self.started[-1]
        self.runner = module.Supervisor(services, self.tmp, Lifetime(), launch=launch, clock=lambda: self.now,
            busy=lambda port: self.alive(self.ports[port]) and self.loads.get(self.ports[port], True),
            probe=lambda s: self.loads.get(s["name"], True), idle=lambda: self.idle)
        self.sleep = self.runner.sleep
        self.runner.step()

    def alive(self, name):
        return any(c.name == name and c.returncode is None for c in self.started)

    def run_for(self, seconds):
        end = self.now + seconds
        while self.now < end:
            self.now = min(end, self.now + 5)
            self.runner.step()

    def status(self, name=None):
        data = json.loads((Path(self.tmp) / "status.json").read_text())
        return data["services"][name]["status"] if name else data

    def count(self, name): return sum(c.name == name for c in self.started)

    def test_both_models_stop_after_the_idle_time_and_the_adapter_stays(self):
        self.run_for(IDLE - 10)
        self.assertTrue(self.alive("nemo") and self.alive("cleanup-llm"))
        self.run_for(20)
        self.assertEqual([self.alive(n) for n in ("nemo", "cleanup-llm", "adapter")], [False, False, True])
        self.assertEqual(self.status("nemo"), "asleep")
        self.assertTrue(self.status()["ready"])
        self.assertIsNone(self.status()["services"]["nemo"]["error"])
        self.run_for(3600)
        self.assertEqual(len(self.started), 3)  # asleep is not a failure: nothing restarts

    def test_zero_never_stops_and_wakes_what_sleeps(self):
        self.idle = 0.0
        self.run_for(5 * IDLE)
        self.assertEqual(len(self.started), 3)
        self.idle = IDLE; self.run_for(5)
        self.assertFalse(self.alive("nemo"))
        self.idle = 0.0; self.run_for(15)
        self.assertTrue(self.alive("nemo") and self.alive("cleanup-llm"))

    def test_a_request_in_flight_is_never_stopped_and_restarts_the_count(self):
        self.sleep.begin("speech")
        self.run_for(3 * IDLE)
        self.assertTrue(self.alive("nemo"))
        self.sleep.end("speech")
        self.run_for(IDLE - 10); self.assertTrue(self.alive("nemo"))
        self.run_for(20); self.assertFalse(self.alive("nemo"))

    def test_cleanup_alone_does_not_load_or_keep_speech(self):
        self.run_for(IDLE + 10)
        self.sleep.begin("cleanup"); self.run_for(10)
        self.assertEqual((self.alive("nemo"), self.alive("cleanup-llm")), (False, True))
        self.sleep.end("cleanup")

    def test_a_dictation_wakes_speech_first_then_cleanup(self):
        self.run_for(IDLE + 10)
        self.loads["nemo"] = False
        self.sleep.begin("speech")
        self.assertFalse(self.sleep.usable("speech"))
        self.run_for(10)
        self.assertEqual((self.count("nemo"), self.count("cleanup-llm")), (2, 1))
        self.loads["nemo"] = True; self.run_for(10)
        self.assertTrue(self.sleep.usable("speech") and self.sleep.usable("cleanup"))
        self.assertEqual(self.count("cleanup-llm"), 2)

    def test_a_load_that_fails_is_tried_again(self):
        self.run_for(IDLE + 10)
        self.loads["nemo"] = False
        self.sleep.begin("speech"); self.run_for(5)
        self.started[-1].returncode = 1  # no memory
        self.run_for(10)
        self.assertEqual(self.count("nemo"), 3)
        self.assertEqual(self.sleep.describe()["nemo"], "waking")
        self.loads["nemo"] = True; self.run_for(5)
        self.assertTrue(self.sleep.usable("speech"))

    def test_a_load_that_keeps_failing_is_reported_and_given_up_when_idle(self):
        self.run_for(IDLE + 10)
        real, self.runner.launch = self.runner.launch, lambda *a, **k: (_ for _ in ()).throw(OSError("no memory"))
        self.sleep.begin("speech"); self.run_for(30)
        self.assertEqual(self.sleep.describe()["nemo"], "failing")
        self.sleep.end("speech"); self.run_for(IDLE + 10)
        self.assertEqual(self.sleep.describe()["nemo"], "asleep")
        self.runner.launch = real
        self.sleep.begin("speech"); self.run_for(10)
        self.assertTrue(self.sleep.usable("speech"))

    def test_a_load_that_hangs_is_replaced(self):
        self.run_for(IDLE + 10)
        self.loads["nemo"] = False
        self.sleep.begin("speech"); self.run_for(module.HUNG_LOAD_S + 15)
        self.assertEqual(self.count("nemo"), 3)

    def test_request_during_the_stop_waits_for_a_new_process(self):
        self.run_for(IDLE - 5)
        nemo, kill = self.started[0], Child.kill
        def kill_with_request(child):
            if child is nemo:
                self.sleep.begin("speech")  # arrives while the process is being ended
                self.assertFalse(self.sleep.usable("speech"))
            kill(child)
        with patch.object(Child, "kill", kill_with_request):
            self.run_for(10)
        self.run_for(10)
        self.assertTrue(nemo.killed and self.sleep.usable("speech") and self.alive("nemo"))

    def test_pc_sleep_and_clock_jumps(self):
        self.run_for(60)
        self.now += 8 * 3600; self.runner.step()  # the PC slept for the night
        self.assertTrue(self.alive("nemo"))
        self.now -= 5 * 3600; self.runner.step()
        self.assertTrue(self.alive("nemo"))
        self.run_for(IDLE)
        self.assertFalse(self.alive("nemo"))

    def test_microphone_wakes_and_holds_but_not_forever(self):
        self.run_for(IDLE + 10)
        self.sleep.microphone(7, True); self.run_for(15)
        self.assertTrue(self.alive("nemo"))
        self.run_for(2 * IDLE); self.assertTrue(self.alive("nemo"))
        self.run_for(module.MAX_RECORDING_S); self.assertFalse(self.alive("nemo"))
        self.sleep.microphone(7, False); self.run_for(10)
        self.assertTrue(self.alive("nemo"))  # the audio is on its way
        self.run_for(IDLE + 10)
        self.sleep.microphone(8, False); self.run_for(10)  # another program's microphone
        self.assertFalse(self.alive("nemo"))

    def test_setting_is_read_again_and_bad_values_are_off(self):
        path = Path(self.tmp) / "options.json"
        idle = module.IdleMinutes(path)
        self.assertEqual(idle(), 0)
        for i, (text, want) in enumerate([('{"idleUnloadMinutes": 15}', 900), ("{broken", 900), ("{}", 0),
                ('{"idleUnloadMinutes": 0.5}', 30), ('{"idleUnloadMinutes": "15"}', 0), ('{"idleUnloadMinutes": -1}', 0),
                ('{"idleUnloadMinutes": true}', 0), ("[]", 0)]):
            path.write_text(text); os.utime(path, (i + 1, i + 1))
            self.assertEqual(idle(), want, text)

    def test_microphone_helper_counts_only_the_app(self):
        seen = threading.Event(); calls = []
        class Sleep:
            recording = {}
            def microphone(self, pid, on): calls.append((pid, on)); len(calls) == 2 and seen.set()
        class Helper:
            stdout = [b"READY\n", b"MIC_START 5\n", b"MIC_START 9\n", b"MIC_STOP 5\n"]
            def __enter__(self): return self
            def __exit__(self, *a): pass
        with patch.object(module.subprocess, "Popen", lambda *a, **k: Helper()):
            module.watch_microphone(sys.executable, r"C:\App\OpenWhispr.exe", Sleep(),
                image=lambda pid: r"c:\app\openwhispr.exe" if pid == 5 else r"C:\Discord.exe", pause=600)
            self.assertTrue(seen.wait(5))
        self.assertEqual(calls, [(5, True), (5, False)])


FAKE = r'''
import json, os, sys, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
kind, port, folder, load = sys.argv[1], int(sys.argv[2]), sys.argv[3], float(sys.argv[4])
fail = os.path.join(folder, "fail-once")
with open(os.path.join(folder, kind + ".starts"), "a") as f: f.write("x")
if kind == "nemo" and os.path.exists(fail): os.remove(fail); sys.exit(1)
time.sleep(load)
class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def out(self, data):
        body = json.dumps(data).encode(); self.send_response(200)
        self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
    def do_GET(self): self.out({"ready": True, "capabilities": ["asr"], "status": "ok"})
    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"])); time.sleep(0.05)
        self.out({"text": "plain words here now"} if kind == "nemo" else
                 {"choices": [{"message": {"content": "Plain words here now."}}]})
ThreadingHTTPServer(("127.0.0.1", port), H).serve_forever()
'''


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0)); return s.getsockname()[1]


class EndToEnd(unittest.TestCase):
    LOAD = 0.6

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True); self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name); (self.dir / "fake.py").write_text(FAKE)
        self.idle, LOG[:] = 0.5, []
        self.nemo, self.llm = free_port(), free_port()
        python = getattr(sys, "_base_executable", sys.executable)
        services = [{"name": n, "port": p, "healthUrl": f"http://127.0.0.1:{p}/x", "executable": python,
            "args": ["-I", str(self.dir / "fake.py"), n, str(p), str(self.dir), str(self.LOAD)], "cwd": self.dir}
            for n, p in (("nemo", self.nemo), ("cleanup-llm", self.llm))]
        sleep = module.IdleSleep(["nemo", "cleanup-llm"])
        sleep.last = dict.fromkeys(sleep.names, -IDLE)  # starts asleep
        self.runner = module.Supervisor(services, self.dir, Lifetime(), sleep=sleep, idle=lambda: self.idle,
            control=module.Control(sleep))
        self.running = True
        self.loop = threading.Thread(target=self._loop, daemon=True); self.loop.start()
        self.addCleanup(self._stop)
        settings = {"conservativeCleanup": True, "llmCleanup": {"enabled": True, "timeoutMs": 2500, "minWords": 4,
            "baseUrl": f"http://127.0.0.1:{self.llm}/v1"}}
        for target, name, value in ((shim, "POWER", flow_power.Power(self.runner.control.address)),
                (shim, "options", lambda: settings), (shim, "profile_dir", lambda: self.dir),
                (shim.asr, "NEMO_BASE_URL", f"http://127.0.0.1:{self.nemo}"),
                (shim.asr, "convert_audio", self._wav)):
            p = patch.object(target, name, value); p.start(); self.addCleanup(p.stop)
        p = patch.object(shim.RESTARTER, "terminate", self._never); p.start(); self.addCleanup(p.stop)
        self.server = shim.QuietServer(("127.0.0.1", 0), shim.LocalCleanupShim); self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.addCleanup(self.server.server_close); self.addCleanup(self.server.shutdown)
        self.url = "http://127.0.0.1:%d" % self.server.server_address[1]
        self.until(lambda: self.states() == {"nemo": "asleep", "cleanup-llm": "asleep"})

    @staticmethod
    def _never(pid): raise AssertionError("recovery ended a process")

    def _loop(self):
        while self.running:
            self.runner.step(); self.runner.wait()

    def _stop(self):
        self.running = False; self.loop.join(10)
        for state in self.runner.states.values():
            if state["child"]: self.runner.end(state["child"])

    def _wav(self, path):
        fd, name = tempfile.mkstemp(suffix=".wav", dir=self.dir)
        with os.fdopen(fd, "wb") as f: f.write(shim.asr.probe_wav_bytes())
        return name

    def states(self): return shim.POWER.states()
    def starts(self, kind):
        path = self.dir / (kind + ".starts")
        return len(path.read_text()) if path.exists() else 0

    def until(self, check, seconds=15):
        end = time.monotonic() + seconds
        while not check():
            self.assertLess(time.monotonic(), end, self.states()); time.sleep(0.05)

    def dictate(self):
        body = (b'--b\r\nContent-Disposition: form-data; name="file"; filename="a.webm"\r\n\r\naudio\r\n--b--\r\n')
        request = urllib.request.Request(self.url + "/v1/audio/transcriptions", body,
            {"Content-Type": "multipart/form-data; boundary=b"})
        with urllib.request.urlopen(request, timeout=60) as r: return json.load(r)["text"]

    def clean(self):
        body = {"model": shim.MODEL, "messages": [{"role": "user", "content": "um plain words here now"}]}
        request = urllib.request.Request(self.url + "/v1/chat/completions", json.dumps(body).encode(),
            {"Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=60) as r: return json.load(r)

    def get(self, path):
        with urllib.request.urlopen(self.url + path, timeout=5) as r: return json.load(r)

    def test_asleep_is_healthy_and_asking_wakes_nothing(self):
        before = self.starts("nemo"), self.starts("cleanup-llm")
        for _ in range(5):
            self.assertTrue(self.get("/health")["ready"])
            self.assertIn("parakeet-v3-q8", [m["id"] for m in self.get("/v1/models")["data"]])
        time.sleep(0.5)
        self.assertEqual((self.starts("nemo"), self.starts("cleanup-llm")), before)
        self.assertEqual(self.states()["nemo"], "asleep")

    def test_first_dictation_returns_its_text_and_then_it_sleeps_again(self):
        self.assertEqual(self.dictate(), "plain words here now")
        self.assertIn("speech-wake", [e for e, _ in LOG])
        self.assertFalse([e for e, _ in LOG if e.startswith("service-")])  # never through recovery
        self.until(lambda: set(self.states().values()) == {"asleep"})
        self.assertEqual(self.dictate(), "plain words here now")

    def test_two_dictations_at_once_start_one_server(self):
        before, texts = self.starts("nemo"), []
        both = [threading.Thread(target=lambda: texts.append(self.dictate())) for _ in range(2)]
        for t in both: t.start()
        for t in both: t.join(30)
        self.assertEqual(texts, ["plain words here now"] * 2)
        self.assertEqual(self.starts("nemo"), before + 1)

    def test_a_failed_load_still_returns_the_text(self):
        (self.dir / "fail-once").write_text("")
        self.assertEqual(self.dictate(), "plain words here now")
        self.assertFalse((self.dir / "fail-once").exists())

    def test_dictations_around_the_moment_of_the_stop(self):
        self.idle = 0.15
        for i in range(12):
            self.assertEqual(self.dictate(), "plain words here now")
            time.sleep(0.05 * (i % 6))

    def test_cleanup_gives_rules_text_in_time_or_the_model(self):
        self.idle = 30
        t0 = time.monotonic(); first = self.clean()
        self.assertLess(time.monotonic() - t0, 2.6)
        self.assertIn("words here now", first["choices"][0]["message"]["content"])
        self.until(lambda: self.states()["cleanup-llm"] == "awake")
        self.assertEqual(self.states()["nemo"], "asleep")
        self.assertTrue(self.clean()["local_cleanup"]["language_model"])

    def test_cleanup_that_cannot_load_falls_back_fast(self):
        self.runner.services[1]["args"][-1] = "30"
        t0 = time.monotonic(); reply = self.clean()
        self.assertLess(time.monotonic() - t0, 2.6)
        self.assertFalse(reply["local_cleanup"]["language_model"])
        self.assertEqual([f.get("fallback") for e, f in LOG if e == "cleanup"], ["waking"])

    def test_a_stranger_cannot_wake_or_hold_a_model(self):
        port = int(self.runner.control.address.split(":")[0])
        for line in (b"GET / HTTP/1.1\r\n\r\n", b"wrong speech\n", b"x" * 300):
            with socket.create_connection(("127.0.0.1", port), 2) as s:
                s.sendall(line)
                try: self.assertEqual(s.recv(10), b"")
                except ConnectionError: pass
        self.assertEqual(self.states()["nemo"], "asleep")

    def test_a_killed_adapter_leaves_no_use_behind(self):
        code = ("import socket,time; s=socket.create_connection(('127.0.0.1',%s)); s.sendall(b'%s speech\\n');"
                "print(1,flush=True); time.sleep(60)" % tuple(self.runner.control.address.split(":")))
        holder = subprocess.Popen([sys.executable, "-I", "-c", code], stdout=subprocess.PIPE)
        with holder:
            holder.stdout.readline()
            self.until(lambda: self.states()["nemo"] == "awake")
            time.sleep(1); self.assertEqual(self.states()["nemo"], "awake")
            holder.kill()
        self.until(lambda: self.states()["nemo"] == "asleep")

    def test_without_the_supervisor_nothing_changes(self):
        power = flow_power.Power(None)
        self.assertEqual((power.states(), power.resting("nemo")), ({}, False))
        with power.use("speech") as lease: self.assertIsNone(lease.wait(5))
        with flow_power.Power("%d:t" % free_port()).use("speech") as lease: self.assertIsNone(lease.wait(5))


if __name__ == "__main__": unittest.main()
