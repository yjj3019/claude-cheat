# SPDX-License-Identifier: MIT
"""A Local server behind a private CA: the CA is added to the trust store, verification stays on.

Certificates are generated per run into a temporary directory, so no private key is stored in
the repository.
"""
import contextlib
import http.server
import io
import json
import os
import shutil
import ssl
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock
import urllib.error

import openrouterAdvisor as route
import routeDashboard as dash
import routeHttp


def _openssl():
    found = shutil.which("openssl")
    if found:
        return found
    git = shutil.which("git")
    if git:
        candidate = Path(git).resolve().parents[1] / "usr" / "bin" / "openssl.exe"
        if candidate.is_file():
            return str(candidate)
    return None


class _Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps({"data": [{"id": "synthetic-model"}]}).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class _QuietServer(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        pass  # a refused handshake is what several tests are for


@unittest.skipUnless(_openssl(), "openssl is needed to make a throwaway CA")
class PrivateCaTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.directory = cls.enterClassContext(tempfile.TemporaryDirectory())
        base = Path(cls.directory)

        def openssl(*args):
            subprocess.run([_openssl(), *args], cwd=base, check=True, capture_output=True,
                           env={**os.environ, "MSYS_NO_PATHCONV": "1"})

        # Deliberately a plain "openssl req -x509" CA with no keyUsage, as people make them.
        openssl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", "ca.key", "-out", "ca.pem",
                "-days", "2", "-subj", "/CN=Private Test CA")
        openssl("req", "-newkey", "rsa:2048", "-nodes", "-keyout", "srv.key", "-out", "srv.csr",
                "-subj", "/CN=127.0.0.1")
        (base / "ext").write_text("subjectAltName=IP:127.0.0.1\nbasicConstraints=CA:FALSE\n"
                                  "extendedKeyUsage=serverAuth\nauthorityKeyIdentifier=keyid\n")
        openssl("x509", "-req", "-in", "srv.csr", "-CA", "ca.pem", "-CAkey", "ca.key",
                "-CAcreateserial", "-out", "srv.pem", "-days", "2", "-extfile", "ext")
        cls.ca = str(base / "ca.pem")
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(base / "srv.pem", base / "srv.key")
        server = _QuietServer(("127.0.0.1", 0), _Handler)
        server.socket = context.wrap_socket(server.socket, server_side=True)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        cls.addClassCleanup(server.server_close)
        cls.addClassCleanup(server.shutdown)
        cls.origin = f"https://127.0.0.1:{server.server_address[1]}"

    def setUp(self):
        self.temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        keep = {name: os.environ[name] for name in ("SYSTEMROOT", "SystemRoot", "PATH", "TEMP", "TMP")
                if name in os.environ}
        self.enterContext(mock.patch.dict(os.environ, keep, clear=True))
        self.enterContext(mock.patch.object(route, "ROOT", self.temp))

    def configure(self, **extra):
        os.environ.update({"LOCAL_LLM_MODEL": "synthetic-model",
                           "LOCAL_LLM_URL": self.origin + "/v1/messages", **extra})

    # -- Python ---------------------------------------------------------------

    def test_a_request_trusts_the_server_only_with_the_ca(self):
        url = self.origin + "/v1/models"
        with self.assertRaises(urllib.error.URLError) as caught:
            routeHttp.request_json(url, {})
        self.assertIsInstance(caught.exception.reason, ssl.SSLCertVerificationError)
        for deadline in (None, time.monotonic() + 30):
            with self.subTest(deadline=deadline is not None):
                status, payload = routeHttp.request_json(url, {}, deadline=deadline, ca_file=self.ca)
                self.assertEqual((200, "synthetic-model"), (status, payload["data"][0]["id"]))

    def test_the_context_adds_the_ca_and_keeps_verifying(self):
        context = routeHttp.tls_context(self.ca)
        self.assertEqual(ssl.CERT_REQUIRED, context.verify_mode)
        self.assertTrue(context.check_hostname)
        self.assertGreater(len(context.get_ca_certs()), 1, "the public roots stay trusted")

    def test_a_ca_file_that_cannot_be_used_is_refused(self):
        (self.temp / "junk.pem").write_text("not a certificate\n")
        for value in ("relative.pem", str(self.temp / "missing.pem"), str(self.temp / "junk.pem"),
                      str(self.temp)):
            with self.subTest(value=value):
                with self.assertRaisesRegex(ValueError, "invalid_local_ca_file"):
                    routeHttp.tls_context(value)

    # -- the launcher ---------------------------------------------------------

    def test_the_saved_setting_is_used_and_the_environment_wins(self):
        (self.temp / route.routeConfig.CONFIG_NAME).write_text(
            f'local:\n  model: "synthetic-model"\n  ca_file: "{Path(self.ca).as_posix()}"\n',
            encoding="utf-8")
        self.assertEqual(Path(self.ca).as_posix(), route.provider_config("local")["LOCAL_LLM_CA_FILE"])
        other = self.temp / "other.pem"
        other.write_bytes(Path(self.ca).read_bytes())
        os.environ["LOCAL_LLM_CA_FILE"] = str(other)
        self.assertEqual(str(other), route.provider_config("local")["LOCAL_LLM_CA_FILE"])

    def test_no_setting_adds_nothing_and_a_bad_one_stops_the_session(self):
        self.configure()
        self.assertNotIn("LOCAL_LLM_CA_FILE", route.provider_config("local"))
        os.environ["LOCAL_LLM_CA_FILE"] = str(self.temp / "missing.pem")
        with self.assertRaisesRegex(ValueError, "CA file"):
            route.provider_config("local")

    def test_the_model_list_check_reaches_the_private_server(self):
        self.configure()
        self.assertEqual("tls_untrusted", route.check_local()["reason"])
        os.environ["LOCAL_LLM_CA_FILE"] = self.ca
        self.assertTrue(route.check_local()["local_check"])

    def test_a_windows_path_saved_by_the_dashboard_reads_back(self):
        saved = str(Path(self.ca))
        store = route.routeConfig.Store(self.temp / route.routeConfig.CONFIG_NAME)
        store.write_provider("local", {"LOCAL_LLM_MODEL": "synthetic-model", "LOCAL_LLM_CA_FILE": saved})
        self.assertEqual(saved, route.provider_config("local")["LOCAL_LLM_CA_FILE"])

    def test_the_second_provider_of_a_dual_session_carries_the_ca(self):
        self.configure(LOCAL_LLM_CA_FILE=self.ca)
        with mock.patch.object(route, "settings", side_effect=lambda name:
                {"ROUTE_DUAL_PROVIDER": "true"} if name == "routing" else {}):
            fragment = route.dual_provider_setup("openrouter")
        self.assertEqual(self.ca, fragment["LOCAL_LLM_CA_FILE"])

    def test_a_check_of_another_service_does_not_take_the_local_ca(self):
        os.environ["LOCAL_LLM_CA_FILE"] = self.ca
        with mock.patch.object(route.shutil, "which", return_value="node"), \
                mock.patch.object(route.subprocess, "call", return_value=0) as spawned:
            route.check_connection("openrouter", config={"SONNET_PROVIDER": "openrouter"})
        self.assertNotIn("NODE_EXTRA_CA_CERTS", spawned.call_args.kwargs["env"])

    def test_node_gets_the_ca_without_losing_one_already_set(self):
        env = {}
        route.node_trust(env)
        self.assertEqual({}, env)
        env = {"LOCAL_LLM_CA_FILE": self.ca}
        route.node_trust(env)
        self.assertEqual(self.ca, env["NODE_EXTRA_CA_CERTS"])
        company = self.temp / "company.pem"
        company.write_text("-----BEGIN CERTIFICATE-----\ncompany\n-----END CERTIFICATE-----\n")
        env = {"LOCAL_LLM_CA_FILE": self.ca, "NODE_EXTRA_CA_CERTS": str(company)}
        route.node_trust(env)
        bundle = Path(env["NODE_EXTRA_CA_CERTS"])
        self.assertEqual(self.temp, bundle.parent)
        self.assertIn("company", bundle.read_text())
        self.assertIn(Path(self.ca).read_text().strip(), bundle.read_text())

    def test_the_connection_check_hands_node_the_ca(self):
        self.configure(LOCAL_LLM_CA_FILE=self.ca)
        for call in (lambda: route.check_connection("local"), route.diagnose_local):
            with mock.patch.object(route.shutil, "which", return_value="node"), \
                    mock.patch.object(route.subprocess, "call", return_value=0) as spawned:
                call()
            self.assertEqual(self.ca, spawned.call_args.kwargs["env"]["NODE_EXTRA_CA_CERTS"])

    def test_the_session_proxy_is_started_with_the_ca(self):
        self.configure(LOCAL_LLM_CA_FILE=self.ca)
        with mock.patch.object(route.shutil, "which", return_value="node"), \
                mock.patch.object(route, "check_connection", return_value=0), \
                mock.patch.object(route.localProcessTree, "ensure_windows_local_tree"), \
                mock.patch.object(route.subprocess, "run", return_value=mock.Mock(stdout="2.1.341")), \
                mock.patch.object(route.subprocess, "Popen", side_effect=OSError) as spawned, \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(route.LocalStartupError):
                route.launch("local", local_only=True)
        env = spawned.call_args.kwargs["env"]
        self.assertEqual(self.ca, env["NODE_EXTRA_CA_CERTS"])
        self.assertEqual(self.ca, env["LOCAL_LLM_CA_FILE"])

    @unittest.skipUnless(shutil.which("node"), "node is needed")
    def test_node_connects_with_the_environment_the_launcher_builds(self):
        script = (f"fetch('{self.origin}/v1/models').then(r => console.log(r.status))"
                  ".catch(e => console.log(e.cause?.code || e.message))")

        def fetch(env):
            return subprocess.run([shutil.which("node"), "-e", script], env=env, capture_output=True,
                                  text=True, timeout=60).stdout.strip()

        self.assertEqual("UNABLE_TO_VERIFY_LEAF_SIGNATURE", fetch(dict(os.environ)))
        env = {**os.environ, "LOCAL_LLM_CA_FILE": self.ca}
        route.node_trust(env)
        self.assertEqual("200", fetch(env))

    # -- the dashboard --------------------------------------------------------

    def values(self, **extra):
        return {"LOCAL_LLM_URL": self.origin + "/v1/messages", "LOCAL_LLM_MODEL": "synthetic-model",
                **extra}

    def test_the_dashboard_validates_the_path(self):
        dash._validate_local(self.values(LOCAL_LLM_CA_FILE=self.ca))
        with self.assertRaisesRegex(ValueError, "invalid_local_ca_file"):
            dash._validate_local(self.values(LOCAL_LLM_CA_FILE="relative.pem"))

    def test_an_unsaved_model_search_can_use_the_typed_ca(self):
        values = dash._local_search_values(self.origin + "/v1/messages", "typed-key", False, None, self.ca)
        dash._validate_local(values)
        self.assertTrue(dash.model_catalog("local", values=values, refresh=True)["ok"])

    def test_the_dashboard_connection_test_names_the_certificate_problem(self):
        with mock.patch.object(dash, "read_settings", return_value={}), \
                contextlib.redirect_stderr(io.StringIO()):
            refused = dash.run_connection_test("local", "metadata", self.values())
            trusted = dash.run_connection_test("local", "metadata", self.values(LOCAL_LLM_CA_FILE=self.ca))
        self.assertEqual("tls_untrusted", refused["reason"])
        self.assertEqual((True, "model_found"), (trusted["ok"], trusted["reason"]))


if __name__ == "__main__":
    unittest.main()
