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
from unbrowser.smart import _resolve_urlopen_ssl_context  # noqa: E402


def _generate_test_ca_and_leaf(tmpdir: Path) -> tuple[Path, Path, Path, Path, Path]:
    """Generate a self-signed root CA (PEM, TRUSTED PEM, DER) and a 127.0.0.1 leaf cert."""
    ca_key = tmpdir / "ca.key"
    ca_crt = tmpdir / "ca.pem"
    ca_trusted = tmpdir / "ca-trusted.pem"
    ca_der = tmpdir / "ca.der"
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
            "x509",
            "-in",
            str(ca_crt),
            "-trustout",
            "-addtrust",
            "serverAuth",
            "-out",
            str(ca_trusted),
        ],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [
            "openssl",
            "x509",
            "-in",
            str(ca_crt),
            "-outform",
            "DER",
            "-out",
            str(ca_der),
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
    return ca_crt, ca_trusted, ca_der, leaf_crt, leaf_key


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


def _clean_env() -> dict[str, str]:
    env = {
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
    env["NO_PROXY"] = "127.0.0.1,localhost"
    return env


class TestCaBundle(unittest.TestCase):
    def test_client_validates_ca_bundle_before_binary_lookup(self) -> None:
        with self.assertRaises(ValueError):
            Client(binary="/nonexistent/binary", ca_bundle="")
        with self.assertRaises(ValueError):
            Client(binary="/nonexistent/binary", ca_bundle="   ")
        with self.assertRaises(UnbrowserError) as ctx:
            Client(binary="/nonexistent/binary", ca_bundle="/nonexistent/unbrowser-missing-ca.pem")
        self.assertIn("ca_bundle", str(ctx.exception))

    @unittest.skipUnless(shutil.which("openssl"), "openssl CLI required to mint test certs")
    def test_smart_urlopen_ssl_context_accepts_pem_and_der(self) -> None:
        with tempfile.TemporaryDirectory(prefix="unbrowser-der-ctx-") as td:
            ca_crt, _, ca_der, _, _ = _generate_test_ca_and_leaf(Path(td))
            ctx_pem = _resolve_urlopen_ssl_context(str(ca_crt))
            self.assertIsNotNone(ctx_pem)
            ctx_der = _resolve_urlopen_ssl_context(str(ca_der))
            self.assertIsNotNone(ctx_der)

    @unittest.skipUnless(shutil.which("openssl"), "openssl CLI required to mint test certs")
    def test_ssl_cert_file_and_ca_bundle_verify_custom_ca(self) -> None:
        try:
            binary = unbrowser.find_binary()
        except UnbrowserError:
            self.skipTest("unbrowser binary not built yet")

        with tempfile.TemporaryDirectory(prefix="unbrowser-ca-test-") as td:
            tmpdir = Path(td)
            ca_crt, ca_trusted, ca_der, leaf_crt, leaf_key = _generate_test_ca_and_leaf(tmpdir)

            server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _QuietHtmlHandler)
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(certfile=str(leaf_crt), keyfile=str(leaf_key))
            server.socket = ctx.wrap_socket(server.socket, server_side=True)
            port = server.server_address[1]
            url = f"https://127.0.0.1:{port}/"

            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                clean_env = _clean_env()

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

                # 2. Blank SSL_CERT_FILE / SSL_CERT_DIR are sanitized to default mode (no ENOENT).
                blank_env = dict(clean_env, SSL_CERT_FILE="", SSL_CERT_DIR="   ")
                blank_res = subprocess.run(
                    [binary, "navigate", url, "--json"],
                    env=blank_env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertNotEqual(blank_res.returncode, 0)
                self.assertIn("CERTIFICATE_VERIFY_FAILED", blank_res.stderr + blank_res.stdout)

                # 3. SSL_CERT_FILE trusts the custom CA (PEM, TRUSTED CERTIFICATE, DER).
                for label, path in [
                    ("pem", ca_crt),
                    ("trusted-pem", ca_trusted),
                    ("der", ca_der),
                ]:
                    env_with_ssl_file = dict(clean_env, SSL_CERT_FILE=str(path))
                    ok_env = subprocess.run(
                        [binary, "navigate", url, "--json"],
                        env=env_with_ssl_file,
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertEqual(ok_env.returncode, 0, f"{label}: {ok_env.stderr}")
                    payload = json.loads(ok_env.stdout)
                    self.assertEqual(payload["status"], 200, label)
                    self.assertEqual(payload["blockmap"]["title"], "Custom CA Page", label)

                # 4. session start surfaces invalid SSL_CERT_FILE directly (not generic daemon exit).
                bad_sess_env = dict(
                    clean_env,
                    SSL_CERT_FILE="/nonexistent/unbrowser-missing-ssl.pem",
                    UNBROWSER_SESSION_DIR=str(tmpdir / "sessions"),
                )
                bad_sess = subprocess.run(
                    [binary, "session", "start", "--id", "bad_env_ca"],
                    env=bad_sess_env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertNotEqual(bad_sess.returncode, 0)
                self.assertIn("SSL_CERT_FILE", bad_sess.stderr + bad_sess.stdout)

                # 5. Python Client(ca_bundle=...) trusts the custom CA without env vars.
                old_no_proxy = os.environ.get("NO_PROXY")
                os.environ["NO_PROXY"] = "127.0.0.1,localhost"
                try:
                    with Client(binary=binary, ca_bundle=ca_crt) as ub:
                        res = ub.navigate(url)
                        self.assertEqual(res["status"], 200)
                        self.assertEqual(res["blockmap"]["title"], "Custom CA Page")

                    # 6. Invalid PEM surfaces the real binary stderr error in UnbrowserError.
                    bad_pem = tmpdir / "invalid.pem"
                    bad_pem.write_text("not a certificate\n")
                    with self.assertRaises(UnbrowserError) as err_ctx:
                        with Client(binary=binary, ca_bundle=bad_pem) as ub:
                            ub.navigate(url)
                    self.assertIn("no valid PEM or DER CA certificates", str(err_ctx.exception))
                finally:
                    if old_no_proxy is None:
                        os.environ.pop("NO_PROXY", None)
                    else:
                        os.environ["NO_PROXY"] = old_no_proxy

                # 7. Python CLI wrapper routes leading `--ca-bundle <path> open <url>`.
                cli_env = dict(
                    clean_env,
                    PYTHONPATH=str(ROOT / "python"),
                    UNBROWSER_BIN=binary,
                )
                cli_open = subprocess.run(
                    [
                        sys.executable,
                        "-m",
                        "unbrowser._cli",
                        "--ca-bundle",
                        str(ca_crt),
                        "open",
                        url,
                    ],
                    env=cli_env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(cli_open.returncode, 0, cli_open.stderr)
                open_payload = json.loads(cli_open.stdout)
                self.assertEqual(open_payload.get("status"), 200)
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
