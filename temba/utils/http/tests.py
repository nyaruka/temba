import threading
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import patch

import requests
from requests.utils import DEFAULT_ACCEPT_ENCODING

from django.test import override_settings
from django.utils import timezone

from temba.tests import TembaTest

from . import HttpLog, http_headers, untrusted_session


class HttpTest(TembaTest):
    def test_http_headers(self):
        headers = http_headers(extra={"Foo": "Bar"})
        headers["Token"] = "123456"

        self.assertEqual(headers, {"User-agent": "RapidPro", "Foo": "Bar", "Token": "123456"})
        self.assertEqual(http_headers(), {"User-agent": "RapidPro"})  # check changes don't leak


class UntrustedSessionTest(TembaTest):
    class ProxyHandler(BaseHTTPRequestHandler):
        """
        Stands in for a forward proxy, which gets the full URL of each request it's sent.
        """

        def do_GET(self):
            self.server.requested.append(self.path)

            if self.path == "http://first.invalid/":
                self.send_response(302)
                self.send_header("Location", "http://second.invalid/")
            else:
                self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    def setUp(self):
        super().setUp()

        self.proxy = HTTPServer(("127.0.0.1", 0), self.ProxyHandler)
        self.proxy.requested = []
        threading.Thread(target=self.proxy.serve_forever, kwargs={"poll_interval": 0.01}).start()

    def tearDown(self):
        super().tearDown()

        self.proxy.shutdown()
        self.proxy.server_close()

    def test_without_proxy(self):
        with untrusted_session() as session:
            self.assertEqual({}, session.proxies)
            self.assertTrue(session.trust_env)
            self.assertEqual("RapidPro", session.headers["User-agent"])

    def test_with_proxy(self):
        proxy_url = f"http://127.0.0.1:{self.proxy.server_port}"

        # hosts that can't be resolved are still requested, as it's the proxy that connects to them, and so is every
        # hop of a redirect, even when the environment says not to proxy them
        with (
            override_settings(EGRESS_PROXY_URL=proxy_url),
            patch.dict("os.environ", {"NO_PROXY": "second.invalid"}),
            untrusted_session() as session,
        ):
            self.assertFalse(session.trust_env)

            response = session.get("http://first.invalid/", timeout=5)

        self.assertEqual(200, response.status_code)
        self.assertEqual(["http://first.invalid/", "http://second.invalid/"], self.proxy.requested)


class HttpLogTest(TembaTest):
    class TestHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"ok": true}')
            return

        def version_string(self):
            return "HttpLogTest/1.0"

        def date_time_string(self, timestamp=None):
            return "Fri, 26 Aug 2022 18:25:56 GMT"

    def setUp(self):
        super().setUp()

        self.server = HTTPServer(("", 0), HttpLogTest.TestHandler)
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}).start()

    def tearDown(self):
        super().tearDown()

        self.server.shutdown()
        self.server.server_close()

    def test_from_response(self):
        response = requests.get(f"http://127.0.0.1:{self.server.server_port}/foo")

        t1 = timezone.now()
        t2 = t1 + timedelta(seconds=3)
        log = HttpLog.from_response(response, t1, t2)

        self.assertEqual(f"http://127.0.0.1:{self.server.server_port}/foo", log.url)
        self.assertEqual(200, log.status_code)
        self.assertEqual(
            f"GET /foo HTTP/1.1\r\nHost: 127.0.0.1:{self.server.server_port}\r\nUser-Agent: python-requests/{requests.__version__}\r\nAccept-Encoding: {DEFAULT_ACCEPT_ENCODING}\r\nAccept: */*\r\nConnection: keep-alive\r\n\r\n",
            log.request,
        )
        self.assertEqual(
            'HTTP/1.0 200 OK\r\nServer: HttpLogTest/1.0\r\nDate: Fri, 26 Aug 2022 18:25:56 GMT\r\nContent-type: application/json\r\n\r\n{"ok": true}',
            log.response,
        )
        self.assertEqual(0, log.retries)
        self.assertEqual(3000, log.elapsed_ms)
        self.assertEqual(t1, log.created_on)

    def test_from_request(self):
        try:
            requests.get("http://127.0.0.1:6666")
        except requests.exceptions.ConnectionError as e:
            request = e.request

        t1 = timezone.now()
        t2 = t1 + timedelta(seconds=3)
        log = HttpLog.from_request(request, t1, t2)

        self.assertEqual("http://127.0.0.1:6666/", log.url)
        self.assertEqual(0, log.status_code)
        self.assertEqual(
            f"GET / HTTP/1.1\r\nHost: 127.0.0.1:6666\r\nUser-Agent: python-requests/{requests.__version__}\r\nAccept-Encoding: {DEFAULT_ACCEPT_ENCODING}\r\nAccept: */*\r\nConnection: keep-alive\r\n\r\n",
            log.request,
        )
        self.assertEqual(
            "",
            log.response,
        )
        self.assertEqual(0, log.retries)
        self.assertEqual(3000, log.elapsed_ms)
        self.assertEqual(t1, log.created_on)
