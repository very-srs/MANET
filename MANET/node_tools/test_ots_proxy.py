"""Run the OTS proxy against a local HTTP server when nginx is installed."""

import http.client
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
import shutil
import socket
import ssl
import subprocess
import tempfile
import threading
import time
import unittest
from urllib.parse import quote, unquote

CONFIG = Path(__file__).resolve().parents[1] / 'share/manet/ots/nginx.conf'


class Upstream(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header('Upstream-Request', f'{self.command} {self.path}')
        for name, value in self.headers.items():
            if name.lower().replace('_', '-') == 'x-ssl-cert':
                self.send_header('Upstream-Cert', value)
        if self.headers.get('Cookie'):
            self.send_header('Upstream-Cookie', self.headers['Cookie'])
        self.end_headers()

    do_HEAD = do_POST = do_PATCH = do_DELETE = do_GET

    def log_message(self, *args):
        pass


@unittest.skipUnless(shutil.which('nginx') and shutil.which('openssl'), 'requires nginx and openssl')
class OtsProxyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        work = tempfile.TemporaryDirectory()
        cls.addClassCleanup(work.cleanup)
        root = Path(work.name)
        try:
            upstream = HTTPServer(('127.0.0.1', 0), Upstream)
        except PermissionError:
            raise unittest.SkipTest('requires loopback sockets')
        cls.addClassCleanup(upstream.server_close)
        threading.Thread(target=upstream.serve_forever, daemon=True).start()
        cls.addClassCleanup(upstream.shutdown)
        with socket.socket() as listener:
            listener.bind(('127.0.0.1', 0))
            cls.port = listener.getsockname()[1]

        cert, key = root / 'test.pem', root / 'test.key'
        subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '1',
                        '-subj', '/CN=localhost', '-addext', 'subjectAltName=IP:127.0.0.1',
                        '-keyout', key, '-out', cert], check=True, capture_output=True)
        cls.pem = cert.read_text()
        cls.browser = ssl.create_default_context(cafile=cert)
        cls.phone = ssl.create_default_context(cafile=cert)
        cls.phone.load_cert_chain(cert, key)

        server = (CONFIG.read_text().replace('127.0.0.1:8443', f'127.0.0.1:{cls.port}')
                  .replace('127.0.0.1:8081', f'127.0.0.1:{upstream.server_port}')
                  .replace('/identity/certs/opentakserver/opentakserver.pem', str(cert))
                  .replace('/identity/certs/opentakserver/opentakserver.nopass.key', str(key))
                  .replace('/state/phone-trust/clients.pem', str(cert))
                  .replace('/usr/share/ots-ui', str(root)))
        (root / 'index.html').write_text('UI')
        (root / 'nginx.conf').write_text('''daemon off;
master_process off;
pid nginx.pid;
error_log stderr;
events {}
http {
    access_log off;
    client_body_temp_path body;
    proxy_temp_path proxy;
    fastcgi_temp_path fastcgi;
    scgi_temp_path scgi;
    uwsgi_temp_path uwsgi;
''' + server + '}\n')
        process = subprocess.Popen(['nginx', '-e', 'stderr', '-p', str(root), '-c', 'nginx.conf'])
        cls.addClassCleanup(process.wait, timeout=5)
        cls.addClassCleanup(process.terminate)
        for _ in range(100):
            if process.poll() is not None:
                raise RuntimeError('nginx failed to start')
            try:
                with socket.create_connection(('127.0.0.1', cls.port), timeout=1):
                    return
            except ConnectionRefusedError:
                time.sleep(0.05)
        raise TimeoutError('nginx did not start')

    def check_request(self, path, context, upstream=None, method='GET', status=200, forward=False):
        connection = http.client.HTTPSConnection('127.0.0.1', self.port, context=context, timeout=5)
        try:
            connection.request(method, path, headers={'Cookie': 'session=test', 'X-Ssl-Cert': 'fake',
                                                       'x-SSL-CERT': 'second', 'X_Ssl_Cert': 'third'})
            response = connection.getresponse()
            self.assertEqual(response.status, status, path)
            expected = f'{method} {upstream}' if upstream else None
            self.assertEqual(response.getheader('Upstream-Request'), expected, path)
            if upstream:
                self.assertEqual(response.getheader('Upstream-Cookie'), 'session=test', path)
            actual = response.headers.get_all('Upstream-Cert', [])
            self.assertEqual([unquote(value) for value in actual], [self.pem] if forward else [], path)
        finally:
            connection.close()

    def test_downloads_and_marti_require_the_tls_certificate(self):
        for prefix in ('/api/packages/', '/update/'):
            for tail in ('5.9.0/product.infz', 'product.infz', 'repositories.inf', 'a.apk?x=1%2F2'):
                with self.subTest(prefix=prefix, tail=tail):
                    self.check_request(prefix + tail, self.browser, status=403)
                    for method in ('GET', 'HEAD'):
                        self.check_request(prefix + tail, self.phone, '/api/packages/' + tail, method, forward=True)
        self.check_request('/Marti/api/version', self.browser, status=403)
        self.check_request('/Marti/api/version', self.phone, '/Marti/api/version', forward=True)
        self.check_request('/Marti/api/tls/signClient', self.phone, status=404)

    def test_admin_api_keeps_the_method_and_query_without_a_certificate_or_redirect(self):
        for path in ('/api/packages', '/api/packages?package_name=one&atak_version=5.9.0'):
            for method in ('GET', 'POST', 'PATCH', 'DELETE'):
                for context in (self.browser, self.phone):
                    self.check_request(path, context, path, method)
        for path in ('/api/users', '/api/Packages/file.apk', '/socket.io/?transport=polling'):
            self.check_request(path, self.phone, path)
        self.check_request('/Update/product.infz', self.phone)

    def test_certificates_follow_the_normalized_path_only(self):
        for path in ('/api/packages/../packages', '/update/..%2fapi/packages',
                     '/api//packages', '/Marti/%2e%2e/api%2Fpackages'):
            self.check_request(path, self.phone, '/api/packages')
        for path in ('/update//file.apk', '/api%2Fpackages/file.apk', '/api/packages//file.apk'):
            self.check_request(path, self.browser, status=403)
            self.check_request(path, self.phone, '/api/packages/file.apk', forward=True)
        for path in ('/socket.io/..%2fMarti/api/version', '/api/x/%2e%2e/../Marti//api/version'):
            self.check_request(path, self.phone, '/Marti/api/version', forward=True)

    def test_marti_names_arrive_unchanged(self):
        name = "Rot 1+2 50% \u00dcbung?#;&='()"
        connection = http.client.HTTPSConnection('127.0.0.1', self.port, context=self.phone, timeout=5)
        self.addCleanup(connection.close)
        connection.request('GET', '/Marti/api/missions/' + quote(name, safe='') + '?a=1%2F2+3&b=%20')
        method, path = connection.getresponse().getheader('Upstream-Request').split(' ', 1)
        path, _, query = path.partition('?')
        self.assertEqual((method, unquote(path), query), ('GET', '/Marti/api/missions/' + name, 'a=1%2F2+3&b=%20'))


if __name__ == '__main__':
    unittest.main()
