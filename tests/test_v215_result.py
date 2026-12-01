# -*- coding: utf-8 -*-
"""v2.1.5 关键回归：/result 的空 POST 不能带 Content-Type。

作者 U-Boot 的 mtk_httpd 对 POST 只要检测到 Content-Type 就要求
multipart boundary；urllib 在 data=b"" 时会自动加
application/x-www-form-urlencoded，导致 /result 先返回 400，BL2/FIP
虽然已经上传到 RAM，但 result_handler 根本不会执行。
"""
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

from mtkflash.transport import http_post_empty, post_result


class ResultPostTest(unittest.TestCase):
    def test_empty_result_post_has_no_content_type(self):
        seen = {}

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                seen["method"] = self.command
                seen["path"] = self.path
                seen["content_type"] = self.headers.get("Content-Type")
                seen["content_length"] = self.headers.get("Content-Length")
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"success")

            def log_message(self, *_args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.handle_request, daemon=True)
        thread.start()
        try:
            code, body = post_result(
                host=f"127.0.0.1:{server.server_port}", timeout=5,
            )
        finally:
            server.server_close()
            thread.join(timeout=3)

        self.assertEqual(code, 200)
        self.assertEqual(body, b"success")
        self.assertEqual(seen["method"], "POST")
        self.assertEqual(seen["path"], "/result")
        self.assertEqual(seen["content_length"], "0")
        self.assertIsNone(seen["content_type"])


    def test_empty_reboot_post_has_no_content_type(self):
        seen = {}

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                seen["path"] = self.path
                seen["content_type"] = self.headers.get("Content-Type")
                seen["content_length"] = self.headers.get("Content-Length")
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"ok")

            def log_message(self, *_args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.handle_request, daemon=True)
        thread.start()
        try:
            code, _ = http_post_empty(
                f"http://127.0.0.1:{server.server_port}/reboot", timeout=5,
            )
        finally:
            server.server_close()
            thread.join(timeout=3)
        self.assertEqual(code, 200)
        self.assertEqual(seen["path"], "/reboot")
        self.assertEqual(seen["content_length"], "0")
        self.assertIsNone(seen["content_type"])


if __name__ == "__main__":
    unittest.main()
