import os
import threading
import time
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from fastapi.testclient import TestClient
from bs4 import BeautifulSoup

from fetch import preprocess
from main import create_app
from monitor import Monitor
from storage import Page, PageCheck, Revision, database, initialize, utcnow


class Source(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/pause" and self.server.failures:
            self.server.failures -= 1
            self.server.entered.set()
            self.server.release.wait(5)
            self.send_error(502)
            return
        if self.path == "/entry":
            self.send_response(302)
            self.send_header("Location", "/news/page")
            self.end_headers()
            return
        self.send_response(self.server.status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(self.server.html.encode())

    def log_message(self, *args):
        pass


@unittest.skipUnless(os.getenv("PAGEWATCH_TEST_DB") == "1", "Требуется тестовая БД PostgreSQL")
class DatabaseTests(unittest.TestCase):
    def setUp(self):
        self.schema = "pw_" + uuid.uuid4().hex
        self.params = database.connect_params.copy()
        with database.connection_context():
            database.execute_sql(f'CREATE SCHEMA "{self.schema}"')
        database.init(database.database, **{**self.params, "options": f"-csearch_path={self.schema}"})
        self.addCleanup(self.cleanup_schema)
        initialize()
        self.now = utcnow()
        self.worker = Monitor(fetch=lambda url: preprocess("<p>До</p>", url), clock=lambda: self.now)

    def cleanup_schema(self):
        database.init(database.database, **self.params)
        # Remove our extra test-only parameter if absent from the original DSN.
        if "options" not in self.params:
            database.connect_params.pop("options", None)
        with database.connection_context():
            database.execute_sql(f'DROP SCHEMA "{self.schema}" CASCADE')

    def test_cold_start_capacity_failure_recovery_and_repeated_registration(self):
        with patch("monitor.QUEUE_LIMIT", 2), patch("monitor.CHECK_INTERVAL_SECONDS", 10):
            pages = [self.worker.register(f"https://example.org/{i}") for i in range(3)]
            self.assertEqual(self.worker.run_batch(), 0)
            self.now += timedelta(days=1)
            restarted = Monitor(self.worker.fetch, clock=lambda: self.now)
            self.assertEqual(restarted.run_batch(), 2)
            with database.connection_context():
                rows = list(Page.select().order_by(Page.id))
                self.assertEqual([r.next_check_at for r in rows[:2]], [self.now + timedelta(seconds=20)] * 2)
                self.assertIsNone(rows[2].report)
            self.assertEqual(restarted.run_batch(), 1)
            self.assertEqual(restarted.run_batch(), 0)
            with database.connection_context():
                page = Page.get_by_id(pages[2]["id"])
                self.assertEqual(page.next_check_at, self.now + timedelta(seconds=10))
            self.now += timedelta(seconds=10)
            def fail(url):
                raise ValueError("Источник недоступен")
            restarted.fetch = fail
            self.assertEqual(restarted.run_batch(), 1)
            with database.connection_context():
                failed = Page.get_by_id(page.id)
                self.assertEqual((failed.last_written_at, failed.report, failed.dom),
                                 (page.last_written_at, page.report, page.dom))
                self.assertGreater(failed.next_check_at, self.now)
                self.assertIn("недоступен", failed.last_error)
            self.assertEqual(restarted.register(page.url)["id"], page.id)
            self.now += timedelta(seconds=10)
            restarted.fetch = lambda url: preprocess("<p>После</p>", url)
            while restarted.run_batch():
                pass
            with database.connection_context():
                repaired = Page.get_by_id(page.id)
                self.assertIsNone(repaired.last_error)
                self.assertIn("<del ", Revision.get(Revision.page == page.id).report)
                self.assertEqual(repaired.last_written_at, self.now)

    @patch.dict(os.environ, COMMENT_JS="false")
    def test_history_only_for_changes_and_exact_sources(self):
        url = "https://example.org/history"
        content = "<p>А</p><script>private()</script>"
        self.worker.fetch = lambda url: preprocess(content, url)
        page_id = self.worker.register(url)["id"]
        with database.connection_context():
            for content in ["<p>А</p><script>changed()</script>", "<p>Б</p>", "<p>Б</p>", "<p>А</p>"]:
                self.now += timedelta(seconds=1)
                self.worker.check(page_id, timedelta(hours=1))
            rows = list(Revision.select().where(Revision.page == page_id).order_by(Revision.id))
            self.assertEqual([(r.before_source, r.after_source) for r in rows],
                             [("<p>А</p><script>changed()</script>", "<p>Б</p>"), ("<p>Б</p>", "<p>А</p>")])
            self.assertNotIn("changed()", rows[0].report)
            self.assertIn("data-pw-word", rows[0].report)
            self.assertEqual(Page.get_by_id(page_id).source_html, content)

    def test_upgrade_archives_legacy_change_once(self):
        url = "https://example.org/legacy"
        page_id = self.worker.register(url)["id"]
        with database.connection_context():
            Page.update(report='<p><ins data-pw-word="added">А</ins></p>').where(Page.id == page_id).execute()
            database.execute_sql("ALTER TABLE pagewatch_page DROP COLUMN source_html")
        initialize()
        initialize()
        with database.connection_context():
            self.assertEqual(Revision.select().count(), 1)
            row = Revision.get(Revision.page == page_id)
            self.assertIsNone(row.before_source)
            self.assertIsNone(row.after_source)
            self.assertIn("data-pw-word", row.report)

    def test_viewer_history_and_persisted_check_outcomes(self):
        api = TestClient(create_app(self.worker))
        self.addCleanup(api.close)
        markup = "<p>А</p>"
        self.worker.fetch = lambda url: preprocess(markup, url)
        page_id = self.worker.register("https://example.org/view")["id"]
        other_id = self.worker.register("https://example.org/other")["id"]
        path = f"/viewer/{page_id}"

        def doc(response):
            self.assertEqual(response.status_code, 200, response.text)
            return BeautifulSoup(response.text, "html.parser")

        self.assertTrue(doc(api.get("/")).find("a", href=path))
        self.assertIsNotNone(doc(api.get(path)).select_one('[data-status="pending"]'))
        self.assertIsNone(api.get(f"/pages/{page_id}").json()["changed"])
        with database.connection_context():
            for markup in ("<p>Б</p>", "<p>В</p>", "<p>В</p>"):
                self.now += timedelta(seconds=1)
                self.worker.check(page_id, timedelta(hours=1))
            revisions = list(Revision.select().order_by(Revision.id))
            self.assertEqual(len(revisions), 2)
        self.assertIs(api.get(f"/pages/{page_id}").json()["changed"], False)
        history = doc(api.get(path))
        self.assertEqual([s["data-status"] for s in history.select(".checks .badge")],
                         ["same", "changed", "changed"])
        older = history.select(".checks a")[-1]["href"]
        preview = doc(api.get(older)).iframe
        self.assertTrue(preview.has_attr("sandbox"))
        html = doc(api.get(preview["src"]))
        self.assertEqual(html.find("del").text, "А")
        self.assertEqual(html.find("ins").text, "Б")
        self.assertEqual(api.get(f"/viewer/{other_id}?version={revisions[0].id}").status_code, 404)
        self.assertEqual(api.get("/viewer/999999").status_code, 404)
        with database.connection_context(), patch.object(self.worker, "fetch", side_effect=ValueError("<bad>")):
            self.worker.check(page_id, timedelta(hours=1))
            self.assertEqual([c.changed for c in PageCheck.select().order_by(PageCheck.id)],
                             [True, True, False, None])
        failed = doc(api.get(path))
        self.assertEqual(failed.select_one(".checks .badge")["data-status"], "error")
        self.assertIsNone(failed.find("bad"))
        self.assertIn("<bad>", failed.get_text())
        self.assertIsNone(api.get(f"/pages/{page_id}").json()["changed"])

    def test_journal_upgrade_recovers_archived_and_last_known_results_once(self):
        url = "https://example.org/archive"
        page_id = self.worker.register(url)["id"]
        self.worker.fetch = lambda url: preprocess("<p>После</p>", url)
        with database.connection_context():
            for _ in range(2):
                self.now += timedelta(seconds=1)
                self.worker.check(page_id, timedelta(hours=1))
            database.execute_sql("DROP TABLE pagewatch_check")
        initialize()
        initialize()
        with database.connection_context():
            checks = list(PageCheck.select().order_by(PageCheck.id))
            self.assertEqual([c.changed for c in checks], [True, False])
            self.assertEqual(checks[0].revision_id, Revision.get().id)
            self.assertIsNone(checks[1].revision_id)

    def test_concurrent_baselines_and_single_worker(self):
        url = "https://example.org/race"
        barrier = threading.Barrier(2)
        def simultaneous_fetch(url):
            barrier.wait(timeout=5)
            return preprocess("baseline", url)
        self.worker.fetch = simultaneous_fetch
        with ThreadPoolExecutor(2) as pool:
            pages = list(pool.map(self.worker.register, [url, url]))
        self.assertEqual(pages[0]["id"], pages[1]["id"])
        self.now += timedelta(days=1)
        started, finish = threading.Event(), threading.Event()
        def slow_fetch(url):
            started.set()
            finish.wait(timeout=5)
            return preprocess("updated", url)
        self.worker.fetch = slow_fetch
        with ThreadPoolExecutor(1) as pool:
            batch = pool.submit(self.worker.run_batch)
            try:
                self.assertTrue(started.wait(timeout=5))
                self.assertEqual(Monitor(clock=lambda: self.now).run_batch(), 0)
            finally:
                finish.set()
            self.assertEqual(batch.result(), 1)

    @patch.dict(os.environ, NO_PROXY="127.0.0.1")
    @patch("fetch.RETRY_DELAYS", (0.01, 0.02))
    def test_slow_check_keeps_api_available_and_logs_one_outcome(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), Source)
        server.status, server.html, server.failures = 200, "<p>А</p>", 0
        server.entered, server.release = threading.Event(), threading.Event()
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.addCleanup(server.release.set)
        url = f"http://127.0.0.1:{server.server_port}/pause"
        monitor = Monitor(clock=lambda: self.now)
        api = TestClient(create_app(monitor))
        self.addCleanup(api.close)
        page_id = monitor.register(url)["id"]
        server.html, server.failures = "<p>Б</p>", 1
        self.now += timedelta(hours=1)
        with ThreadPoolExecutor(1) as pool:
            batch = pool.submit(monitor.run_batch)
            try:
                self.assertTrue(server.entered.wait(3))
                self.assertEqual(api.get("/docs").status_code, 200)
                self.assertEqual(api.get(f"/pages/{page_id}").status_code, 200)
                self.assertFalse(batch.done())
            finally:
                server.release.set()
            self.assertEqual(batch.result(5), 1)
        with database.connection_context():
            self.assertEqual(PageCheck.select().count(), 1)
            self.assertTrue(PageCheck.get().changed)
            saved = Page.get_by_id(page_id)
            server.failures = 3
            self.now += timedelta(hours=1)
            with self.assertLogs("monitor", "WARNING") as logs:
                monitor.check(page_id, timedelta(hours=1))
            self.assertIn(url, logs.output[0])
            failed = Page.get_by_id(page_id)
            self.assertEqual(failed.source_html, saved.source_html)
            self.assertEqual(failed.last_written_at, saved.last_written_at)
            self.assertIn("502", failed.last_error)
            self.assertEqual(PageCheck.select().count(), 2)
            self.assertEqual(Revision.select().count(), 1)

    @patch("fetch.RETRY_DELAYS", ())
    @patch.dict(os.environ, COMMENT_JS="false")
    def test_api_download_automatic_recheck_and_report(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), Source)
        server.status, server.html = 200, "<p>Было</p><script>secret()</script>"
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        origin = f"http://127.0.0.1:{server.server_port}"
        monitor = Monitor(clock=lambda: self.now)
        with patch.dict(os.environ, {"NO_PROXY": "127.0.0.1"}), TestClient(create_app(monitor)) as api:
            created = api.post("/pages", json={"url": origin + "/entry"})
            self.assertEqual(created.status_code, 201, created.text)
            info = created.json()
            url = f"/pages/{info['id']}"
            self.assertEqual(api.get(url + "/report").status_code, 409)
            with database.connection_context():
                self.assertIn("<script>secret()</script>", Page.get_by_id(info["id"]).dom)
            server.html = '<link rel="stylesheet" href="news.css"><p>Стало</p><script>show()</script>'
            self.now += timedelta(hours=1)
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                response = api.get(url + "/report")
                if response.status_code == 200:
                    break
                time.sleep(0.05)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertIn(origin + "/news/news.css", response.text)
            self.assertIn("Было", response.text)
            self.assertIn("Стало", response.text)
            self.assertIn("<ins ", response.text)
            self.assertIn("<script>show()</script>", response.text)
            self.assertNotIn("secret()", response.text)
            self.assertIn("sandbox allow-scripts;", response.headers["content-security-policy"])
            self.assertNotIn("allow-same-origin", response.headers["content-security-policy"])
            preview = BeautifulSoup(api.get(f"/viewer/{info['id']}").text, "html.parser").iframe
            self.assertEqual(preview["sandbox"], ["allow-scripts"])
            with patch.dict(os.environ, COMMENT_JS="true"):
                static = api.get(preview["src"])
                self.assertIn("script-src 'none'", static.headers["content-security-policy"])
                self.assertNotIn("allow-scripts", api.get(f"/viewer/{info['id']}").text)
            versions = api.get(url + "/versions").json()
            self.assertEqual(len(versions), 1)
            version = url + f"/versions/{versions[0]['id']}"
            self.assertEqual(api.get(version + "/report").text, response.text)
            self.assertEqual(api.get(version + "/source?side=before").text, "<p>Было</p><script>secret()</script>")
            self.assertEqual(api.get(version + "/source").text, server.html)
            self.assertEqual(api.get(url + "/source").text, server.html)
            self.now += timedelta(hours=1)
            deadline = time.monotonic() + 8
            while api.get(url).json()["last_written_at"] == versions[0]["captured_at"]:
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.05)
            self.assertEqual(api.get(url + "/versions").json(), versions)
            self.assertEqual(api.get(url + "/report").text, response.text)
            self.assertNotEqual(info["last_written_at"], api.get(url).json()["last_written_at"])
            self.assertEqual(api.get("/pages/999999").status_code, 404)
            server.status = 503
            self.assertEqual(api.post("/pages", json={"url": origin + "/broken"}).status_code, 502)
