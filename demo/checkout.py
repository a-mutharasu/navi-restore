from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
import time

fail_after = int(os.environ["FAIL_AFTER"])
started = time.monotonic()


class Checkout(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/health":
            status, body = 200, b"ok"
        elif self.path == "/checkout-check":
            broken = fail_after and time.monotonic() - started >= fail_after
            status, body = (500, b"checkout failed") if broken else (200, b"checkout ok")
        else:
            status, body = 404, b""
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


ThreadingHTTPServer(("0.0.0.0", 8080), Checkout).serve_forever()
