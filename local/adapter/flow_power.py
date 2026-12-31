"""Tell the supervisor when the model servers are in use, and wait for them.

The supervisor stops nemo-speech and the cleanup model after
"idleUnloadMinutes" without a dictation (local_asr_supervisor.py, IdleSleep).
A lease is an open loopback connection: while it is open the models it names
are not stopped, and a sleeping one is started. If this process dies, Windows
closes the connection, so a lease can never be left behind.

Without the supervisor's address in the environment (an older supervisor, or
tests) every call answers "nothing sleeps here" and the adapter behaves as it
always did.
"""
from __future__ import annotations

import json
import os
import socket

ENV = 'OPENWHISPR_SLEEP_CONTROL'  # "port:token", set by the supervisor
SPEECH_WAIT_S = 180.0             # a load takes a few seconds; this covers several failed ones
STEP_S = 0.5


class Lease:
    def __init__(self, address, line):
        self.sock, self.buffer = None, b''
        if address:
            try:
                self.sock = socket.create_connection(('127.0.0.1', address), timeout=1)
                self.sock.sendall(line)
            except OSError:
                self.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        if self.sock is not None:
            self.sock.close()
            self.sock = None

    def wait(self, seconds):
        """True: awake. False: still loading. None: no supervisor to ask, so go
        ahead as before. Counts short waits, not clock time, so a PC that slept
        meanwhile does not use up the wait."""
        left = seconds
        while self.sock is not None and b'ready\n' not in self.buffer:
            if left <= 0:
                return False
            step = min(STEP_S, left)
            try:
                self.sock.settimeout(step)
                data = self.sock.recv(64)
            except TimeoutError:
                left -= step
                continue
            except OSError:
                data = b''
            if not data:
                self.close()
            self.buffer += data
        return True if b'ready\n' in self.buffer else None


class Power:
    def __init__(self, value=None):
        port, _, self.token = (value or '').partition(':')
        self.port = int(port) if port.isdigit() else None

    def use(self, kind):
        """kind 'speech' (a dictation: both models) or 'cleanup' (the text model)."""
        return Lease(self.port, f'{self.token} {kind}\n'.encode())

    def states(self) -> dict:
        """{'nemo': 'awake'|'asleep'|'waking'|'failing', ...}; {} when unknown.
        Asking does not count as use."""
        if self.port is None:
            return {}
        try:
            with socket.create_connection(('127.0.0.1', self.port), timeout=0.5) as sock:
                sock.sendall(f'{self.token} state\n'.encode())
                data = b''
                while not data.endswith(b'\n'):
                    part = sock.recv(1024)
                    if not part:
                        break
                    data += part
            value = json.loads(data)
        except (OSError, ValueError):
            return {}
        return value if isinstance(value, dict) else {}

    def resting(self, service) -> bool:
        return self.states().get(service) in ('asleep', 'waking')


def from_environment() -> Power:
    return Power(os.environ.get(ENV))
