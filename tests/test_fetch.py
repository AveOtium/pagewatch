import os
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

import httpx

from fetch import FetchStopped, fetch_page


class SlowSource(BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.calls += 1
        status = self.server.statuses.pop(0)
        if status == "hang":
            self.server.waiting.set()
            self.server.release.wait(5)
            return
        self.send_response(status)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(b"<p>done</p>")

    def log_message(self, *args):
        pass


@patch.dict(os.environ, NO_PROXY="127.0.0.1")
@patch("fetch.RETRY_DELAYS", (0.01, 0.02))
class FetchTests(unittest.TestCase):
    def setUp(self):
        server = self.server = ThreadingHTTPServer(("127.0.0.1", 0), SlowSource)
        server.calls = 0
        server.waiting, server.release = threading.Event(), threading.Event()
        self.url = f"http://127.0.0.1:{server.server_port}/slow"
        thread = threading.Thread(target=server.serve_forever, args=(0.02,))
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.addCleanup(server.release.set)

    def test_read_timeout_then_bad_gateway_then_success(self):
        self.server.statuses = ["hang", 502, 200]
        with patch("fetch.READ_TIMEOUT", 0.25), self.assertLogs("fetch", "WARNING") as logs:
            self.assertEqual(fetch_page(self.url).source, "<p>done</p>")
        self.assertEqual(self.server.calls, 3)
        self.assertEqual(len(logs.output), 2)
        self.assertIn(self.url, logs.output[0])

    def test_permanent_errors_and_retry_limit(self):
        for code, count in [(403, 1), (404, 1), (503, 3)]:
            self.server.calls = 0
            self.server.statuses = [code] * 4
            with self.assertRaises(httpx.HTTPStatusError) as failure:
                fetch_page(self.url)
            self.assertEqual(failure.exception.response.status_code, code)
            self.assertEqual(self.server.calls, count)

    def test_deadline_interrupts_read_for_registration_and_recheck(self):
        for registering, field in [(True, "REGISTER_TIMEOUT"), (False, "FETCH_TIMEOUT")]:
            self.server.statuses = ["hang"]
            start = time.monotonic()
            with patch("fetch." + field, 0.6), patch("fetch.READ_TIMEOUT", 4):
                with self.assertRaisesRegex(httpx.TimeoutException, "Общий лимит"):
                    fetch_page(self.url, registering=registering)
            self.assertLess(time.monotonic() - start, 3)

    def test_stop_interrupts_check(self):
        self.server.statuses = ["hang"]
        stop = threading.Event()
        with ThreadPoolExecutor(1) as pool:
            result = pool.submit(fetch_page, self.url, stopping=stop)
            self.assertTrue(self.server.waiting.wait(3))
            stop.set()
            with self.assertRaises(FetchStopped):
                result.result(2)
