"""End-to-end TLS CA trust-store tests for the unbrowser binary and Python client."""

from __future__ import annotations

import http.server
import json
import os
import shutil
import ssl
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "python"))

import unbrowser  # noqa: E402
from unbrowser import Client, UnbrowserError  # noqa: E402


def _generate_test_ca_and_leaf(tmpdir: Path) -> tuple[Path, Path, Path]:
    """Generate a self-signed root CA and a 127.0.0.1 leaf cert using openssl."""
    ca_key = tmpdir / "ca.key"
    ca_crt = tmpdir / "ca.pem"
    leaf_key = tmpdir / "leaf.key"
    leaf_csr = tmpdir / "leaf.csr"
    leaf_crt = tmpdir / "leaf.pem"
    ext_cfg = tmpdir / "ext.cnf"

    ext_cfg.write_text(
        "basicConstraints=CA:FALSE\n"
        "subjectAltName=IP:127.0.0.1,DNS:localhost\n"
    )

    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(ca_key),
            "-out",
            str(ca_crt),
            "-days",
            "7",
            "-subj",
            "/CN=Unbrowser PyTest Proxy CA",
            "-addext",
            "basicConstraints=critical,CA:TRUE",
            "-addext",
            "keyUsage=critical,keyCertSign,cRLSign",
        ],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [
            "openssl",
            "req",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(leaf_key),
            "-out",
            str(leaf_csr),
            "-subj",
            "/CN=127.0.0.1",
        ],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [
            "openssl",
            "x509",
            "-req",
            "-in",
            str(leaf_csr),
            "-CA",
            str(ca_crt),
            "-CAkey",
            str(ca_key),
            "-CAcreateserial",
            "-out",
            str(leaf_crt),
            "-days",
            "7",
            "-extfile",
            str(ext_cfg),
        ],
        check=True,
        capture_output=True,
    )
    return ca_crt, leaf_crt, leaf_key


class _QuietHtmlHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        body = b"<html><head><title>Custom CA Page</title></head><body>ok</body></html>"
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return


class TestCaBundle(unittest.TestCase):
    def test_client_rejects_missing_or_empty_ca_bundle(self) -> None:
        with self.assertRaises(ValueError):
            Client(ca_bundle="")
        with self.assertRaises(UnbrowserError):
            Client(ca_bundle="/nonexistent/unbrowser-missing-ca.pem")

    @unittest.skipUnless(shutil.which("openssl"), "openssl CLI required to mint test certs")
    def test_ssl_cert_file_and_ca_bundle_verify_custom_ca(self) -> None:
        binary = unbrowser.find_binary()
        with tempfile.TemporaryDirectory(prefix="unbrowser-ca-test-") as td:
            tmpdir = Path(td)
            ca_crt, leaf_crt, leaf_key = _generate_test_ca_and_leaf(tmpdir)

            server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _QuietHtmlHandler)
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(certfile=str(leaf_crt), keyfile=str(leaf_key))
            server.socket = ctx.wrap_socket(server.socket, server_side=True)
            port = server.server_address[1]
            url = f"https://127.0.0.1:{port}/"

            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                clean_env = {
                    k: v
                    for k, v in os.environ.items()
                    if k
                    not in {
                        "UNBROWSER_CA_BUNDLE",
                        "SSL_CERT_FILE",
                        "SSL_CERT_DIR",
                        "REQUESTS_CA_BUNDLE",
                        "CURL_CA_BUNDLE",
                        "HTTP_PROXY",
                        "HTTPS_PROXY",
                        "http_proxy",
                        "https_proxy",
                        "ALL_PROXY",
                        "all_proxy",
                    }
                }
                clean_env["NO_PROXY"] = "127.0.0.1,localhost"

                # 1. Default trust store rejects untrusted self-signed CA.
                failed = subprocess.run(
                    [binary, "navigate", url, "--json"],
                    env=clean_env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertNotEqual(failed.returncode, 0)
                self.assertIn("CERTIFICATE_VERIFY_FAILED", failed.stderr + failed.stdout)

                # 2. SSL_CERT_FILE trusts the custom CA.
                env_with_ssl_file = dict(clean_env, SSL_CERT_FILE=str(ca_crt))
                ok_env = subprocess.run(
                    [binary, "navigate", url, "--json"],
                    env=env_with_ssl_file,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(ok_env.returncode, 0, ok_env.stderr)
                payload = json.loads(ok_env.stdout)
                self.assertEqual(payload["status"], 200)
                self.assertEqual(payload["blockmap"]["title"], "Custom CA Page")

                # 3. Python Client(ca_bundle=...) trusts the custom CA without env vars.
                old_no_proxy = os.environ.get("NO_PROXY")
                os.environ["NO_PROXY"] = "127.0.0.1,localhost"
                try:
                    with Client(binary=binary, ca_bundle=ca_crt) as ub:
                        res = ub.navigate(url)
                        self.assertEqual(res["status"], 200)
                        self.assertEqual(res["blockmap"]["title"], "Custom CA Page")
                finally:
                    if old_no_proxy is None:
                        os.environ.pop("NO_PROXY", None)
                    else:
                        os.environ["NO_PROXY"] = old_no_proxy
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
