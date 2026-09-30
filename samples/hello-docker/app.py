import os
from http.server import BaseHTTPRequestHandler, HTTPServer


class H(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"hello from a custom Dockerfile (non-root)\n")


HTTPServer(("0.0.0.0", int(os.environ.get("PORT", "8080"))), H).serve_forever()
