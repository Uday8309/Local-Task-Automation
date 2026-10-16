"""Local test website for reliability and integration tests.

Serves deterministic scenarios over http://127.0.0.1 on an ephemeral port.
No external network access is required. Importable as a pytest fixture and
runnable standalone:  python -m tests.local_site
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Optional
from urllib.parse import parse_qs, urlparse

PAGE_INDEX = """<!doctype html><html><head><title>Local Test Site</title></head><body>
<h1>Local Test Site</h1>
<a href="/form" id="to-form">Go to the form</a><br>
<a href="/delayed" id="to-delayed">Delayed element page</a><br>
<a href="/missing" id="to-missing">Missing element page</a><br>
<a href="/slow?ms=3000" id="to-slow">Slow page</a><br>
<a href="/popup" id="to-popup">Popup page</a><br>
<a href="/changed" id="to-changed">Changed selector page</a><br>
<a href="/nav2" id="to-nav2">Navigate to page 2</a><br>
<a href="/hidden" id="to-hidden">Hidden text page</a>
</body></html>"""

PAGE_FORM = """<!doctype html><html><head><title>Form Page</title></head><body>
<h1>Order form</h1>
<form action="/thanks" method="get">
  <label for="name">Full name</label><input id="name" name="name" type="text"><br>
  <label for="color">Color</label>
  <select id="color" name="color">
    <option value="red">Red</option><option value="blue">Blue</option>
    <option value="green">Green</option>
  </select><br>
  <input id="agree" name="agree" type="checkbox">
  <label for="agree">I agree to the terms</label><br>
  <button type="submit" id="send">Place order</button>
</form>
<a href="/">Back home</a>
</body></html>"""

PAGE_THANKS = """<!doctype html><html><head><title>Thanks Page</title></head><body>
<h1>Thank you, your order was recorded</h1>
<p id="confirm">Order confirmed successfully.</p>
<a href="/download/report.csv" download id="dl">Download the report</a><br>
<a href="/download/broken" download id="dl-broken">Broken download</a><br>
<a href="/">Back home</a>
</body></html>"""

PAGE_DELAYED = """<!doctype html><html><head><title>Delayed</title>
<script>
window.addEventListener('load', function () {
  setTimeout(function () {
    var el = document.createElement('p');
    el.id = 'late';
    el.textContent = 'I appeared after 1.5 seconds';
    document.body.appendChild(el);
  }, 1500);
});
</script></head><body>
<h1>Delayed element</h1><a href="/">Back home</a>
</body></html>"""

PAGE_MISSING = """<!doctype html><html><head><title>Missing</title></head><body>
<h1>This page never shows the element</h1><a href="/">Back home</a>
</body></html>"""

PAGE_SLOW = """<!doctype html><html><head><title>Slow</title></head><body>
<h1>Slow page</h1><p id="marker">Loaded eventually.</p><a href="/">Back home</a>
</body></html>"""

PAGE_POPUP = """<!doctype html><html><head><title>Popup</title></head><body>
<h1>Popup page</h1>
<button id="open" onclick="window.open('/nav2', '_blank')">Open a new tab</button>
<a href="/">Back home</a>
</body></html>"""

PAGE_CHANGED = """<!doctype html><html><head><title>Changed selectors</title></head><body>
<h1>Selector changes on every load</h1>
<button id="target-%ID%" data-testid="stable-target">Click me</button>
<p id="result"></p>
<script>
document.getElementById('target-%ID%').addEventListener('click', function () {
  document.getElementById('result').textContent = 'clicked';
});
</script>
<a href="/">Back home</a>
</body></html>"""

PAGE_HIDDEN_TEXT = """<!doctype html><html><head><title>Hidden text</title></head><body>
<h1>Visibility check</h1>
<p style="display:none" id="secret">You cannot see me</p>
<p id="shown">You can see me</p>
<a href="/">Back home</a>
</body></html>"""

PAGE_NAV2 = """<!doctype html><html><head><title>Page 2</title></head><body>
<h1 id="nav2-title">You navigated to page 2</h1><a href="/">Back home</a>
</body></html>"""

PAGE_INVALID = """<!doctype html><html><head><title>Invalid input</title></head><body>
<h1>Registration</h1>
<form action="/invalid-result" method="get">
  <label for="email">Email</label><input id="email" name="email" type="text"><br>
  <button type="submit">Register</button>
</form>
<a href="/">Back home</a>
</body></html>"""

PAGE_INVALID_RESULT = """<!doctype html><html><head><title>Result</title></head><body>
<p id="result">RESULT_PLACEHOLDER</p><a href="/invalid">Back to form</a>
</body></html>"""

CSV_CONTENT = b"month,amount\n2026-01,100\n2026-02,250\n"



class _Handler(BaseHTTPRequestHandler):
    """Serves all test pages from the module-level templates."""

    def log_message(self, *args):  # silence request logging
        pass

    def _send(self, body: bytes, status: int = 200,
              content_type: str = "text/html; charset=utf-8") -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802 - stdlib naming
        parsed = urlparse(self.path)
        path, query = parsed.path, parse_qs(parsed.query)

        if path == "/":
            self._send(PAGE_INDEX.encode("utf-8"))
        elif path == "/form":
            self._send(PAGE_FORM.encode("utf-8"))
        elif path == "/thanks":
            self._send(PAGE_THANKS.encode("utf-8"))
        elif path == "/delayed":
            self._send(PAGE_DELAYED.encode("utf-8"))
        elif path == "/missing":
            self._send(PAGE_MISSING.encode("utf-8"))
        elif path == "/slow":
            try:
                delay = min(float(query.get("ms", ["1000"])[0]) / 1000.0, 30.0)
            except ValueError:
                delay = 1.0
            time.sleep(delay)
            self._send(PAGE_SLOW.encode("utf-8"))
        elif path == "/popup":
            self._send(PAGE_POPUP.encode("utf-8"))
        elif path == "/changed":
            token = f"{int(time.time() * 1000) % 1_000_000_000}"
            self._send(PAGE_CHANGED.replace("%ID%", token).encode("utf-8"))
        elif path == "/hidden":
            self._send(PAGE_HIDDEN_TEXT.encode("utf-8"))
        elif path == "/nav2":
            self._send(PAGE_NAV2.encode("utf-8"))
        elif path == "/invalid":
            self._send(PAGE_INVALID.encode("utf-8"))
        elif path == "/invalid-result":
            email = (query.get("email", [""])[0] or "").strip()
            if "@" in email and "." in email.split("@")[-1]:
                result = "Registration succeeded."
            else:
                result = "Error: invalid email address"
            self._send(PAGE_INVALID_RESULT.replace("RESULT_PLACEHOLDER",
                                                   result).encode("utf-8"))
        elif path == "/download/report.csv":
            body = CSV_CONTENT
            self.send_response(200)
            self.send_header("Content-Type", "text/csv")
            self.send_header("Content-Disposition",
                             'attachment; filename="report.csv"')
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif path == "/download/broken":
            # Claim 64 KiB but send only a few bytes, then drop the
            # connection -> the browser marks the download as failed.
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Disposition",
                             'attachment; filename="broken.bin"')
            self.send_header("Content-Length", str(64 * 1024))
            self.end_headers()
            self.wfile.write(b"partial")
            self.wfile.flush()
            self.close_connection = True
        else:
            self._send(b"<h1>404 Not Found</h1>", status=404)


@dataclass
class LocalSite:
    """Running instance of the local test website."""

    server: ThreadingHTTPServer
    base_url: str
    _thread: Optional[threading.Thread] = field(default=None, repr=False)

    def url(self, path: str = "/") -> str:
        """Absolute URL for a path on this site."""
        return self.base_url + path

    def stop(self) -> None:
        """Shut the server down."""
        self.server.shutdown()
        self.server.server_close()

    @classmethod
    def start(cls) -> "LocalSite":
        """Start the site on an ephemeral localhost port."""
        server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        return cls(server=server,
                   base_url=f"http://127.0.0.1:{server.server_address[1]}",
                   _thread=thread)


if __name__ == "__main__":
    site = LocalSite.start()
    print(f"Local test site running at {site.base_url} (Ctrl+C to stop)")
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        site.stop()

