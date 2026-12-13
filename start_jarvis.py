"""
Start Jarvis.

Serves index.html at http://localhost:8765 and opens it in your browser.
(Ollama only answers web pages from a localhost address, not ones opened
straight from a file, which is why this small starter exists.)

Run:   python start_jarvis.py
Stop:  close this window, or press Ctrl+C.
Keep index.html in the same folder as this file.
You only need this to run Jarvis without the website.
"""

import functools
import http.server
import pathlib
import sys
import threading
import webbrowser

PORT = 8765
HERE = pathlib.Path(__file__).resolve().parent

if not (HERE / "index.html").exists():
    sys.exit(f"index.html was not found in {HERE}. Put both files in the same folder.")


class QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


handler = functools.partial(QuietHandler, directory=str(HERE))
try:
    server = http.server.ThreadingHTTPServer(("127.0.0.1", PORT), handler)
except OSError:
    # already running from an earlier start: just open the page again
    webbrowser.open(f"http://localhost:{PORT}/")
    sys.exit(0)

url = f"http://localhost:{PORT}/"
print(f"Jarvis is at {url}")
print("Use Chrome or Edge for hands-free talking. Keep this window open; close it to stop.")
threading.Timer(0.5, lambda: webbrowser.open(url)).start()
try:
    server.serve_forever()
except KeyboardInterrupt:
    pass
