"""The board cannot hang on /pages unseen. Regression for 2026-11-29 (issue 85): every /pages/* request hung for 35 s+
while / still answered; nothing noticed until a person restarted it.

Now: the watchdog probes the /pages path each pass; three silent passes dump the threads and restart the board. A client
that stops sending cannot hold a thread for ever (socket timeout), and requests do no schema work."""
from __future__ import annotations

import os
import socket
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from reins import board, watchdog
from reins.store import connect


class BoardHang(unittest.TestCase):
    def setUp(self):
        self._env = os.environ.get("REINS_HOME")
        self.tmp = Path(tempfile.mkdtemp(prefix="reins-bh-"))
        os.environ["REINS_HOME"] = str(self.tmp / "home")
        self.con = connect(self.tmp / "home")
        watchdog._BOARD_FAILS = 0

    def tearDown(self):
        self.con.close()
        if self._env is None:
            os.environ.pop("REINS_HOME", None)
        else:
            os.environ["REINS_HOME"] = self._env

    def _serve(self, handler=board.Handler):
        srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        return srv.server_address[1]

    def test_probe_path_answers_404_quickly(self):
        port = self._serve()
        t = time.time()
        out = watchdog.check_board(self.con, {"board_port": port}, restart=lambda u: self.fail("restarted a healthy board"))
        self.assertEqual(out, [])
        self.assertLess(time.time() - t, 5)

    def test_three_silent_passes_restart_once_and_notify(self):
        def hung(url):
            raise TimeoutError("timed out")
        restarted = []
        cfg = {"board_port": 1, "board_unit": "reins-board"}
        self.assertIn("1/3", watchdog.check_board(self.con, cfg, probe=hung, restart=restarted.append)[0])
        self.assertIn("2/3", watchdog.check_board(self.con, cfg, probe=hung, restart=restarted.append)[0])
        self.assertEqual(restarted, [])
        watchdog.check_board(self.con, cfg, probe=hung, restart=lambda u: restarted.append(u) or True)
        self.assertEqual(restarted, ["reins-board"])
        n = self.con.execute("SELECT COUNT(*) FROM notification WHERE key='board_hung'").fetchone()[0]
        self.assertEqual(n, 1)
        self.assertEqual(watchdog._BOARD_FAILS, 0)

    def test_an_answer_resets_the_count(self):
        cfg = {"board_port": 1}
        watchdog.check_board(self.con, cfg, probe=lambda u: (_ for _ in ()).throw(TimeoutError()), restart=lambda u: True)
        self.assertEqual(watchdog._BOARD_FAILS, 1)
        watchdog.check_board(self.con, cfg, probe=lambda u: None, restart=lambda u: True)
        self.assertEqual(watchdog._BOARD_FAILS, 0)

    def test_a_board_hung_on_pages_is_caught_for_real(self):
        class Stuck(board.Handler):
            def do_GET(self):
                if self.path.startswith("/pages/"):
                    time.sleep(30)                      # a stuck handler, as on 2026-11-29
                return super().do_GET()
        port = self._serve(Stuck)
        with mock.patch.object(urllib.request, "urlopen",
                               wraps=lambda url, timeout: urllib.request.OpenerDirector.open(
                                   urllib.request.build_opener(), url, timeout=1)):
            out = watchdog.check_board(self.con, {"board_port": port}, restart=lambda u: True)
        self.assertTrue(out and "1/3" in out[0], out)

    def test_silent_client_does_not_hold_a_thread_for_ever(self):
        self.assertTrue(0 < board.Handler.timeout <= 120)
        with mock.patch.object(board.Handler, "timeout", 1):
            port = self._serve()
            s = socket.create_connection(("127.0.0.1", port))
            s.settimeout(5)
            t = time.time()
            self.assertEqual(s.recv(10), b"")           # the server closed the idle connection
            self.assertLess(time.time() - t, 4)
            s.close()

    def test_requests_do_no_schema_work(self):
        port = self._serve()
        with mock.patch("reins.store._migrate", side_effect=AssertionError("schema work in a request")):
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/pages/x/y/", timeout=5).read()
            except urllib.error.HTTPError as e:
                self.assertEqual(e.code, 404)


if __name__ == "__main__":
    unittest.main()
