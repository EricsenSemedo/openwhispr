"""The adapter leaves when its accept loop is stuck, and only then."""
import sys
import threading
import time
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import local_cleanup_shim as shim  # noqa: E402


class Handler(BaseHTTPRequestHandler):
    hold = threading.Event()

    def do_GET(self):
        if self.path == '/slow':
            self.hold.wait(10)
        self.send_response(200)
        self.end_headers()

    def log_message(self, *args):
        pass


class Watchdog(unittest.TestCase):
    def setUp(self):
        self.server = shim.QuietServer(('127.0.0.1', 0), Handler)
        self.server.daemon_threads = True
        self.url = 'http://127.0.0.1:%d' % self.server.server_address[1]
        self.left = threading.Event()
        self.codes = []
        threading.Thread(target=self.server.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True).start()

    def watch(self):
        def stop(code):
            self.codes.append(code)
            self.left.set()
        threading.Thread(target=shim.watch_accept_loop, daemon=True,
                         args=(self.server, 0.2, 4, stop)).start()

    def test_idle_or_slow_request_keeps_running(self):
        self.watch()
        threading.Thread(target=lambda: urllib.request.urlopen(self.url + '/slow').read(), daemon=True).start()
        self.assertFalse(self.left.wait(2.5))
        Handler.hold.set()
        self.server.shutdown()

    def test_stuck_accept_loop_leaves(self):
        # The real failure: Thread.start() never returns for a request.
        stuck = threading.Event()
        self.server.process_request = lambda *args: stuck.wait(20)
        self.watch()
        threading.Thread(target=lambda: self._ignore(self.url), daemon=True).start()
        self.assertTrue(self.left.wait(5))
        self.assertEqual(self.codes, [3])
        stuck.set()

    @staticmethod
    def _ignore(url):
        try:
            urllib.request.urlopen(url, timeout=3).read()
        except OSError:
            pass


if __name__ == '__main__':
    unittest.main()
