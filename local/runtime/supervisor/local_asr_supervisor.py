"""Own local ASR children for exactly one OpenWhispr process lifetime."""
from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import secrets
import selectors
import socket
import subprocess
import sys
import threading
import time
import urllib.request


class WindowsLifetime:
    """A retained parent handle avoids PID reuse; the Job prevents orphans."""
    def __init__(self, parent_pid, parent_exe):
        if os.name != "nt":
            raise RuntimeError("This worker is only for native Windows OpenWhispr")
        self.api = ctypes.WinDLL("kernel32", use_last_error=True)
        api = self.api
        api.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        api.OpenProcess.restype = wintypes.HANDLE
        api.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        api.CreateJobObjectW.restype = wintypes.HANDLE
        api.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        api.SetInformationJobObject.restype = wintypes.BOOL
        api.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        api.AssignProcessToJobObject.restype = wintypes.BOOL
        api.GetCurrentProcess.argtypes = []
        api.GetCurrentProcess.restype = wintypes.HANDLE
        api.IsProcessInJob.argtypes = [wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL)]
        api.IsProcessInJob.restype = wintypes.BOOL
        api.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
        api.QueryFullProcessImageNameW.restype = wintypes.BOOL
        api.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        api.WaitForSingleObject.restype = wintypes.DWORD
        api.CloseHandle.argtypes = [wintypes.HANDLE]
        api.CloseHandle.restype = wintypes.BOOL
        self.parent = self.job = None
        try:
            self.parent = api.OpenProcess(0x00100000 | 0x1000, False, parent_pid)
            if not self.parent:
                raise ctypes.WinError(ctypes.get_last_error())
            name = ctypes.create_unicode_buffer(32768)
            size = wintypes.DWORD(len(name))
            if not api.QueryFullProcessImageNameW(self.parent, 0, name, ctypes.byref(size)):
                raise ctypes.WinError(ctypes.get_last_error())
            if Path(name.value).name.lower() != "openwhispr.exe" or os.path.normcase(name.value) != os.path.normcase(parent_exe):
                raise RuntimeError("Parent is not the expected OpenWhispr executable")

            class BasicLimits(ctypes.Structure):
                _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD), ("SchedulingClass", wintypes.DWORD)]

            class IoCounters(ctypes.Structure):
                _fields_ = [(key, ctypes.c_uint64) for key in ("ReadOperationCount", "WriteOperationCount",
                    "OtherOperationCount", "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

            class ExtendedLimits(ctypes.Structure):
                _fields_ = [("BasicLimitInformation", BasicLimits), ("IoInfo", IoCounters),
                    ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

            self.job = api.CreateJobObjectW(None, None)
            if not self.job:
                raise ctypes.WinError(ctypes.get_last_error())
            limits = ExtendedLimits()
            limits.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if not api.SetInformationJobObject(self.job, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
                raise ctypes.WinError(ctypes.get_last_error())
            # Join before any Popen: every descendant inherits membership at
            # creation, including during the spawn/verification window. Closing
            # this last noninherited Job handle also terminates this worker.
            if not api.AssignProcessToJobObject(self.job, api.GetCurrentProcess()):
                raise ctypes.WinError(ctypes.get_last_error())
        except BaseException:
            self.close()
            raise

    def alive(self):
        result = self.api.WaitForSingleObject(self.parent, 0)
        if result == 0xFFFFFFFF:
            raise ctypes.WinError(ctypes.get_last_error())
        return result == 258  # WAIT_TIMEOUT: parent still running

    def assign(self, child):
        member = wintypes.BOOL()
        if not self.api.IsProcessInJob(wintypes.HANDLE(int(child._handle)), self.job, ctypes.byref(member)):
            raise ctypes.WinError(ctypes.get_last_error())
        if not member.value:
            raise RuntimeError("ASR child did not inherit its worker's Windows Job")

    def close(self):
        for attr in ("job", "parent"):
            handle = getattr(self, attr, None)
            if handle:
                self.api.CloseHandle(handle)
                setattr(self, attr, None)


REQUIRED = ("nemo", "adapter")

# Models stopped after "idleUnloadMinutes" without use (2026-12-31), and what
# each kind of use needs. The first model is the one the request waits for.
SLEEPERS = ("nemo", "cleanup-llm")
USES = {"speech": ("nemo", "cleanup-llm"), "cleanup": ("cleanup-llm",)}
CONTROL_ENV = "OPENWHISPR_SLEEP_CONTROL"
MAX_TICK_S = 5.0        # longest gap that counts as idle: a sleeping PC is not an idle one
HUNG_LOAD_S = 90.0      # a waking model that is still not ready is started again
FAILING_AFTER = 3       # failed loads before a waking model is reported unhealthy
MAX_RECORDING_S = 3600  # a lost "microphone closed" must not keep the models forever


def report(event, **fields):
    try:
        print(json.dumps({"t": time.strftime("%Y-%m-%dT%H:%M:%S"), "event": event, **fields}), flush=True)
    except (OSError, ValueError, AttributeError):
        pass  # worker.log is optional; pythonw may have no output at all


class IdleSleep:
    """Which models may sleep. One lock covers "stop it" and "I need it": a
    request that arrives while a model is being stopped sees it as waking and
    waits, and a model with a request in flight is never stopped."""

    def __init__(self, names):
        self.lock = threading.Lock()
        self.wake = threading.Event()
        self.names = [n for n in SLEEPERS if n in names]
        self.state = {n: "awake" for n in self.names}  # awake, asleep, waking
        self.users = {n: 0 for n in self.names}
        self.last = {n: 0.0 for n in self.names}
        self.failures = {n: 0 for n in self.names}
        self.recording = {}  # pid -> since
        self.now, self._clock = 0.0, None

    def tick(self, clock):
        """Idle time is time the PC was running, whatever the clock did."""
        with self.lock:
            if self._clock is not None:
                self.now += min(max(clock - self._clock, 0.0), MAX_TICK_S)
            self._clock = clock

    def _touch(self, use):
        for name in USES[use]:
            if name in self.state:
                self.last[name] = self.now
                if self.state[name] == "asleep":
                    self.state[name] = "waking"
                    self.failures[name] = 0
                    self.wake.set()

    def begin(self, use):
        with self.lock:
            for name in USES[use]:
                if name in self.state:
                    self.users[name] += 1
            self._touch(use)

    def end(self, use):
        with self.lock:
            for name in USES[use]:
                if name in self.state:
                    self.users[name] -= 1
                    self.last[name] = self.now

    def microphone(self, pid, on):
        """The app opened or closed the microphone: a dictation is coming."""
        with self.lock:
            if on:
                self.recording[pid] = self.now
            elif self.recording.pop(pid, None) is None:
                return
            self._touch("speech")

    def usable(self, use):
        with self.lock:
            return self.state.get(USES[use][0], "awake") == "awake"

    def may_stop(self, name, idle):
        """Asked by the supervisor before each step; True means asleep now."""
        with self.lock:
            if name not in self.state:
                return False
            if idle <= 0:
                if self.state[name] == "asleep":
                    self.state[name] = "waking"
                return False
            busy = self.users[name] or any(self.now - since < MAX_RECORDING_S for since in self.recording.values())
            if self.state[name] != "asleep" and not busy and self.now - self.last[name] >= idle:
                self.state[name] = "asleep"
            return self.state[name] == "asleep"

    def is_waking(self, name):
        with self.lock:
            return self.state.get(name) == "waking"

    def loaded(self, name):
        with self.lock:
            if self.state.get(name) == "waking":
                self.state[name] = "awake"
                self.failures[name] = 0

    def failed(self, name):
        with self.lock:
            if name in self.failures:
                self.failures[name] += 1

    def describe(self):
        with self.lock:
            return {n: "failing" if s == "waking" and self.failures[n] >= FAILING_AFTER else s
                for n, s in self.state.items()}


class Control:
    """Where the adapter says it needs a model. An open connection is the use,
    so a use ends with the adapter's process even if that is killed.

    Lines: "<token> speech|cleanup" answers "ready" once the model is awake;
    "<token> state" answers one JSON line. One thread serves everything: when
    memory is short, starting a thread can hang (Python 3.12)."""

    def __init__(self, sleep):
        self.sleep, self.token = sleep, secrets.token_hex(16)
        self.selector = selectors.DefaultSelector()
        self.listener = socket.socket()
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(64)
        self.listener.setblocking(False)
        self.selector.register(self.listener, selectors.EVENT_READ)
        self.clients = {}  # socket -> {"line", "use", "told"}
        self.address = f"{self.listener.getsockname()[1]}:{self.token}"
        self.thread = threading.Thread(target=self._run, name="sleep-control", daemon=True)
        self.thread.start()

    def alive(self):
        return self.thread.is_alive()

    def _run(self):
        while True:
            try:
                self._turn()
            except Exception as exc:  # e.g. MemoryError: a dictation must still be able to wake a model
                report("sleep-control", error=type(exc).__name__)
                time.sleep(0.2)

    def _turn(self):
        waiting = any(c["use"] and not c["told"] for c in self.clients.values())
        for key, _ in self.selector.select(0.05 if waiting else 1.0):
            if key.fileobj is self.listener:
                sock, _ = self.listener.accept()
                sock.setblocking(False)
                self.selector.register(sock, selectors.EVENT_READ)
                self.clients[sock] = {"line": b"", "use": None, "told": False}
            else:
                self._read(key.fileobj)
        for sock, client in list(self.clients.items()):
            if client["use"] and not client["told"] and self.sleep.usable(client["use"]):
                client["told"] = True
                self._send(sock, b"ready\n")

    def _read(self, sock):
        client = self.clients[sock]
        try:
            data = sock.recv(256)
        except BlockingIOError:
            return
        except OSError:
            data = b""
        if not data:
            return self._drop(sock)
        if client["use"]:
            return
        client["line"] += data
        if b"\n" not in client["line"]:
            if len(client["line"]) > 200:
                self._drop(sock)
            return
        token, _, word = client["line"].split(b"\n")[0].decode("ascii", "replace").strip().partition(" ")
        if not secrets.compare_digest(token.encode(), self.token.encode()):
            return self._drop(sock)
        if word in USES:
            self.sleep.begin(word)
            client["use"] = word
            return
        if word == "state":
            self._send(sock, json.dumps(self.sleep.describe()).encode() + b"\n")
        self._drop(sock)

    def _send(self, sock, data):
        try:
            sock.sendall(data)
        except OSError:
            self._drop(sock)

    def _drop(self, sock):
        client = self.clients.pop(sock, None)
        if client is None:
            return
        self.selector.unregister(sock)
        sock.close()
        if client["use"]:
            self.sleep.end(client["use"])


class IdleMinutes:
    """"idleUnloadMinutes" in local-dictation-options.json, in seconds. Read
    again when the file changes, so it needs no restart. Missing or invalid is
    0 (never stop); a file that can't be read right now keeps the last value."""

    def __init__(self, path):
        self.path, self.stamp, self.value = Path(path), None, 0.0

    def __call__(self):
        try:
            stamp = self.path.stat().st_mtime_ns
            if stamp != self.stamp:
                minutes = json.loads(self.path.read_text(encoding="utf-8-sig")).get("idleUnloadMinutes", 0)
                usable = isinstance(minutes, (int, float)) and not isinstance(minutes, bool) and 0 < minutes < 1e6
                self.value, self.stamp = minutes * 60.0 if usable else 0.0, stamp
        except (OSError, ValueError, AttributeError):
            pass
        return self.value


def watch_microphone(helper, parent_exe, sleep, image=None, pause=60.0):
    """Runs the app's own windows-mic-listener.exe, which lists the programs that
    record (it opens no microphone). When the app starts to record, the models
    load while the user speaks instead of afterwards. Only a head start: without
    it, the audio itself wakes them."""
    image = image or process_image

    def run():
        while True:
            try:
                # It leaves when its stdin closes, so that pipe stays open.
                child = subprocess.Popen([str(helper)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                with child:
                    for line in child.stdout:
                        word, _, pid = line.decode("ascii", "replace").strip().partition(" ")
                        if word not in ("MIC_START", "MIC_STOP") or not pid.isdigit():
                            continue
                        pid = int(pid)
                        if word == "MIC_STOP":
                            sleep.microphone(pid, False)
                        elif os.path.normcase(image(pid) or "") == os.path.normcase(parent_exe):
                            sleep.microphone(pid, True)
            except (OSError, ValueError, MemoryError) as exc:
                report("microphone-watch", error=type(exc).__name__)
            for pid in list(sleep.recording):
                sleep.microphone(pid, False)
            time.sleep(pause)
    if Path(helper).is_file():
        threading.Thread(target=run, name="microphone-watch", daemon=True).start()


def process_image(pid):
    """Full path of a running program, or None."""
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    api.OpenProcess.restype = wintypes.HANDLE
    api.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
    api.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = api.OpenProcess(0x1000, False, pid)
    if not handle:
        return None
    try:
        name = ctypes.create_unicode_buffer(32768)
        size = wintypes.DWORD(len(name))
        return name.value if api.QueryFullProcessImageNameW(handle, 0, name, ctypes.byref(size)) else None
    finally:
        api.CloseHandle(handle)


def port_busy(port):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.2):
            return True
    except OSError:
        return False


def health(service):
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(service["healthUrl"], timeout=1) as response:
            data = json.load(response)
        if service["name"] == "nemo":
            return data.get("ready") is True and "asr" in data.get("capabilities", [])
        if service["name"] == "cleanup-llm":
            return data.get("status") == "ok"  # llama-server /health
        return data.get("ready") is True
    except (OSError, ValueError, MemoryError):
        return False


def validate(config):
    if config.get("enabled") is not True:
        raise ValueError("Runtime is disabled")
    services = config.get("services", [])
    names = [s["name"] for s in services]
    # The optional cleanup-llm (2026-10-12) is the small local model used for
    # context-aware cleanup. ASR readiness never waits for it, and a broken
    # cleanup-llm entry is dropped rather than stopping speech recognition.
    if sorted(names) not in (["adapter", "nemo"], ["adapter", "cleanup-llm", "nemo"]):
        raise ValueError("Expected the local NeMo backend and format adapter")
    required = [s for s in services if s["name"] in REQUIRED]
    _check_services(required)
    optional = [s for s in services if s["name"] not in REQUIRED]
    for service in optional:
        try:
            _check_services([*required, service])
        except (ValueError, KeyError, TypeError):
            continue
        required.append(service)
    return required


def _check_services(services):
    if len({s["port"] for s in services}) != len(services):
        raise ValueError("Services must use distinct ports")
    for service in services:
        if not isinstance(service["port"], int) or not 1024 <= service["port"] <= 65535:
            raise ValueError("Invalid service port")
        suffix = "/ready" if service["name"] == "nemo" else "/health"
        if service["healthUrl"] != f'http://127.0.0.1:{service["port"]}{suffix}':
            raise ValueError("Health checks must stay on the configured loopback port")
        if not Path(service["executable"]).is_absolute() or not Path(service["executable"]).is_file():
            raise ValueError("Missing executable")
        if not isinstance(service["args"], list) or not all(isinstance(a, str) for a in service["args"]):
            raise ValueError("Arguments must be a string array")
        if not Path(service["cwd"]).is_dir():
            raise ValueError("Missing working directory")
    return services


class Supervisor:
    def __init__(self, services, logs, lifetime, *, launch=subprocess.Popen, busy=port_busy,
            probe=health, clock=time.monotonic, idle=lambda: 0.0, sleep=None, control=None):
        self.services, self.logs, self.lifetime = services, Path(logs), lifetime
        self.launch, self.busy, self.probe, self.clock = launch, busy, probe, clock
        self.idle, self.control = idle, control
        self.sleep = sleep or IdleSleep([s["name"] for s in services])
        self.logs.mkdir(parents=True, exist_ok=True)
        self.states = {s["name"]: {"child": None, "failures": 0, "retryAt": 0, "checkAt": 0,
            "ready": False, "status": "starting", "error": None, "started": 0.0} for s in services}
        self.last_status = None

    def step(self):
        now = self.clock()
        self.sleep.tick(now)
        # Nobody could wake a model again without the control thread.
        idle = self.idle() if self.control is None or self.control.alive() else 0.0
        for service in self.services:
            name = service["name"]
            state = self.states[name]
            if self.sleep.may_stop(name, idle):
                self.put_to_sleep(name, state)
                continue
            waking = self.sleep.is_waking(name)
            if waking and state["status"] == "asleep":
                state.update(status="starting", retryAt=now)
            child = state["child"]
            if waking and child and self.sleep.now - state["started"] > HUNG_LOAD_S:
                self.end(child)  # nothing is in flight: every request waits for this load
            if child and child.poll() is not None:
                state.update(child=None, ready=False, error=f"Exited with code {child.returncode}")
                state["failures"] += 1
                state["retryAt"] = now + min(30, 2 ** min(state["failures"], 5))
                state["status"] = "restarting"
                if waking:
                    self.sleep.failed(name)
                    state["retryAt"] = now + min(5, state["failures"])
                report("service-exit", service=name, code=child.returncode, waking=waking)
            if waking and name != "nemo" and self.sleep.is_waking("nemo"):
                continue  # speech first: it is what the user waits for, and memory may be short
            if state["child"] is None and now >= state["retryAt"]:
                if self.busy(service["port"]):
                    state.update(status="blocked", ready=False, error="Port already owned by another process",
                        retryAt=now + (0.5 if waking else 3))
                else:
                    child = None
                    try:
                        with open(self.logs / f'{service["name"]}.log', "ab", buffering=0) as output:
                            child = self.launch([service["executable"], *service["args"]],
                                cwd=service["cwd"], stdin=subprocess.DEVNULL, stdout=output, stderr=output,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), **self.environment(name))
                        self.lifetime.assign(child)
                        state.update(child=child, status="loading", error=None, checkAt=now,
                            started=self.sleep.now)
                    except Exception as exc:
                        if child is not None:
                            child.kill()
                            child.wait(timeout=3)
                        state["failures"] += 1
                        if waking:
                            self.sleep.failed(name)
                        state.update(status="restarting", error=str(exc),
                            retryAt=now + (min(5, state["failures"]) if waking
                                else min(30, 2 ** min(state["failures"], 5))))
            if state["child"] and now >= state["checkAt"]:
                # A closed port takes a second to refuse; look for it first while someone waits.
                state["ready"] = (not waking or self.busy(service["port"])) and self.probe(service)
                state["checkAt"] = now + (30 if state["ready"] else 0 if waking else 3)
                state["status"] = "ready" if state["ready"] else "loading"
                # A health failure never kills an in-flight dictation. Only
                # exited children restart; missing readiness remains visible.
                if state["ready"]:
                    state["failures"] = 0
                    if waking:
                        self.sleep.loaded(name)
                        report("model-awake", service=name, loadSeconds=round(self.sleep.now - state["started"], 1))
        self.write_status()

    def put_to_sleep(self, name, state):
        """Ending the process is what gives all of its memory back to Windows."""
        if state["status"] == "asleep":
            return
        if state["child"]:
            self.end(state["child"])
        state.update(child=None, ready=False, status="asleep", error=None, failures=0, retryAt=0)
        report("model-asleep", service=name)

    @staticmethod
    def end(child):
        try:
            child.kill()
            child.wait(timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            pass  # its port stays busy until it is gone, so no second copy starts

    def environment(self, name):
        if name != "adapter" or self.control is None:
            return {}
        return {"env": {**os.environ, CONTROL_ENV: self.control.address}}

    def wait(self):
        """Until the next step; at once when a sleeping model is needed."""
        self.sleep.wake.wait(0.1 if any(map(self.sleep.is_waking, self.sleep.names)) else 0.5)
        self.sleep.wake.clear()

    def write_status(self, stopped=False):
        status = {"parentPid": os.getppid(), "supervisorPid": os.getpid(),
            "ready": not stopped and all(s["ready"] or s["status"] == "asleep"
                for name, s in self.states.items() if name in REQUIRED),
            "services": {name: {"pid": s["child"].pid if s["child"] and not stopped else None,
                "status": "stopped" if stopped else s["status"], "error": s["error"]}
                for name, s in self.states.items()}}
        if status != self.last_status:
            target = self.logs / "status.json"
            pending = target.with_suffix(".json.next")
            try:
                pending.write_text(json.dumps(status, indent=2) + "\n", encoding="utf-8")
                os.replace(pending, target)
            except OSError:
                # A status reader, antivirus scan or temporary disk problem
                # must never stop an active dictation. Retry on the next step.
                return
            self.last_status = status

    def close(self):
        try:
            self.write_status(stopped=True)
        finally:
            # Closing our own Job deliberately terminates this worker too.
            self.lifetime.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    parser.add_argument("--parent-pid", type=int, required=True)
    parser.add_argument("--parent-exe", required=True)
    args = parser.parse_args()
    config_path = Path(args.config)
    config = json.loads(config_path.read_text(encoding="utf-8-sig"))
    services = validate(config)
    lifetime = WindowsLifetime(args.parent_pid, args.parent_exe)
    try:
        sleep = IdleSleep([s["name"] for s in services])
        runner = Supervisor(services, config_path.parent / "local-asr-logs", lifetime, sleep=sleep,
            idle=IdleMinutes(config_path.parent / "local-dictation-options.json"), control=Control(sleep))
        watch_microphone(Path(args.parent_exe).parent / "resources" / "bin" / "windows-mic-listener.exe",
            args.parent_exe, sleep)
        try:
            while lifetime.alive():
                runner.step()
                runner.wait()
        finally:
            runner.close()
    finally:
        lifetime.close()


if __name__ == "__main__":
    main()
