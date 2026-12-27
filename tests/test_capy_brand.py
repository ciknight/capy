import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.request import urlopen

from capy.core import Monitor
from capy.http_api import make_handler
from capy import config


class CapyStaticTests(unittest.TestCase):
    def test_svg_static_mime(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'capy.svg').write_text('<svg xmlns="http://www.w3.org/2000/svg"/>', encoding='utf-8')
            with patch.object(config, 'CLAUDE_DIR', root / '.claude'), patch.object(config, 'STATIC_DIR', root):
                mon = Monitor(600)
                server = ThreadingHTTPServer(('127.0.0.1', 0), make_handler(mon, 3))
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    with urlopen('http://127.0.0.1:%d/static/capy.svg' % server.server_port) as response:
                        self.assertEqual(response.headers.get_content_type(), 'image/svg+xml')
                finally:
                    server.shutdown()
                    server.server_close()
                    thread.join()


class CapyPageTests(unittest.TestCase):
    def test_pages_render_brand_and_icon_and_static_icon(self):
        from urllib.parse import quote
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sample = root / 'sample.txt'
            sample.write_text('test', encoding='utf-8')
            with patch.object(config, 'CLAUDE_DIR', root / '.claude'):
                mon = Monitor(600)
                server = ThreadingHTTPServer(('127.0.0.1', 0), make_handler(mon, 3))
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    base = 'http://127.0.0.1:%d' % server.server_port
                    for path in ('/', '/profiles', '/view?path=' + quote(str(sample))):
                        with self.subTest(path=path), urlopen(base + path) as response:
                            html = response.read().decode('utf-8')
                            self.assertIn('Capy', html)
                            self.assertIn('/static/capy.svg', html)
                    with urlopen(base + '/static/capy.svg') as response:
                        self.assertEqual(response.headers.get_content_type(), 'image/svg+xml')
                        self.assertIn(b'<svg', response.read())
                finally:
                    server.shutdown()
                    server.server_close()
                    thread.join()
