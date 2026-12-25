"""The chrome-web-store job's step, run as release.yml has it.

The step hands the upload to chrome-webstore-upload-cli (pinned in
package.json) and, for a dry run, calls its library's get(). Both are run here
for real, from node_modules, with their requests to Google redirected to a
stand-in store on localhost: a small --import preload rewrites fetch() URLs,
so the CLI's own code, flags and environment names are what is exercised.

What this cannot show is that the real store answers like the stand-in; the
stand-in answers as the library expects (its distribution/index.js).
"""
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
import urllib.parse
import zipfile
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE))
import workflow_steps as W  # noqa: E402

JOB, STEP = "chrome-web-store", "Upload and publish"
SECRETS = {   # the repository's secret names, as the step maps them
    "CLIENT_ID": "CWS_CLIENT_ID", "CLIENT_SECRET": "CWS_CLIENT_SECRET",
    "REFRESH_TOKEN": "CWS_REFRESH_TOKEN", "PUBLISHER_ID": "CWS_PUBLISHER_ID",
    "EXTENSION_ID": "CWS_ITEM_ID",
}
CREDS = {"CLIENT_ID": "client.apps.googleusercontent.com", "CLIENT_SECRET": "client-secret",
         "REFRESH_TOKEN": "1//refresh", "PUBLISHER_ID": "pub-123",
         "EXTENSION_ID": "abcdefghijklmnopabcdefghijklmnop"}
ITEM = f"/v2/publishers/{CREDS['PUBLISHER_ID']}/items/{CREDS['EXTENSION_ID']}"
TOKEN = "POST /oauth2/v4/token"
UPLOAD = f"POST /upload{ITEM}:upload"
PUBLISH = f"POST {ITEM}:publish"
STATUS = f"GET {ITEM}:fetchStatus"

CLI = ROOT / "node_modules" / "chrome-webstore-upload-cli" / "source" / "cli.js"
NODE = shutil.which("node")
HAVE_CLI = bool(W.CAN_RUN and NODE and CLI.is_file())

# Sends every fetch() to the stand-in, keeping path and query.
REDIRECT = """
const base = process.env.CWS_TEST_BASE;
const real = globalThis.fetch;
globalThis.fetch = (url, options) => {
  const u = new URL(String(url));
  return real(base + u.pathname + u.search, options);
};
"""

# The step must call the CLI exactly this way; anything else fails loudly
# instead of being run.
NPX = f"""#!/bin/sh
if [ "$1" != --no-install ] || [ "$2" != chrome-webstore-upload ]; then
  echo "unexpected npx call: $*" >&2; exit 99
fi
shift 2
exec "{NODE}" "{CLI}" "$@"
"""


class Store:
    """Google's token endpoint and the store's v2 item endpoints, scripted."""

    def __init__(self, routes):
        outer = self
        self.routes = routes
        self.seen = []

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _body(self):
                if self.headers.get("Transfer-Encoding", "").lower() == "chunked":
                    data = b""
                    while True:
                        size = int(self.rfile.readline().strip(), 16)
                        if size == 0:
                            self.rfile.readline()
                            return data
                        data += self.rfile.read(size)
                        self.rfile.readline()
                n = int(self.headers.get("Content-Length") or 0)
                return self.rfile.read(n) if n else b""

            def _answer(self):
                body = self._body()
                key = f"{self.command} {urllib.parse.urlsplit(self.path).path}"
                outer.seen.append((key, body))
                status, payload = outer.routes.get(key, (404, {"error": {
                    "code": 404, "message": f"no {key}", "status": "NOT_FOUND"}}))
                raw = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            do_GET = do_POST = _answer

        self.httpd = HTTPServer(("127.0.0.1", 0), H)
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever,
                         kwargs={"poll_interval": 0.02}, daemon=True).start()

    def keys(self):
        return [k for k, _ in self.seen]

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class Declared(unittest.TestCase):
    """What the job says, read from release.yml."""

    def test_maps_the_existing_secret_names_onto_the_cli_names(self):
        env = W.step(JOB, STEP)["env"]
        for name, secret in SECRETS.items():
            self.assertEqual(env.get(name), f"${{{{ secrets.{secret} }}}}", name)

    def test_least_privilege_in_the_release_environment(self):
        job = W.job_text(JOB)
        self.assertIn("    environment: release\n", job)
        self.assertIn("    permissions:\n      contents: read\n", job)

    def test_only_runs_for_stable_tags_after_the_release_is_verified(self):
        job = W.job_text(JOB)
        self.assertIn("needs.package.outputs.prerelease == 'false'", job)
        self.assertIn("needs: [package, github-release, verify-release]", job)
        self.assertIn("needs.verify-release.result == 'success'", job)

    def test_the_cli_is_pinned(self):
        dev = json.loads((ROOT / "package.json").read_text())["devDependencies"]
        for name in ("chrome-webstore-upload-cli", "chrome-webstore-upload"):
            self.assertRegex(dev.get(name, ""), r"^\d+\.\d+\.\d+$", name)


# CI sets ABSH_REQUIRE_CWS_CLI in the job that has node_modules, so these
# cannot quietly skip everywhere and be mistaken for passing.
@unittest.skipUnless(HAVE_CLI or os.environ.get("ABSH_REQUIRE_CWS_CLI"),
                     "needs bash, node and `npm ci` (chrome-webstore-upload-cli)")
class Step(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not HAVE_CLI:
            raise AssertionError(f"ABSH_REQUIRE_CWS_CLI is set but there is no "
                                 f"bash/node/{CLI.relative_to(ROOT)}")

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.work = self.tmp / "work"
        (self.work / "release").mkdir(parents=True)
        # The dry run imports the library the way the runner's checkout would.
        (self.work / "node_modules").symlink_to(ROOT / "node_modules")
        with zipfile.ZipFile(self.work / "release" /
                             "audiobookshelf-helper-chrome-extension-1.0.0.zip", "w") as z:
            z.writestr("manifest.json", json.dumps({"manifest_version": 3,
                                                    "name": "x", "version": "1.0.0"}))
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        npx = self.bin / "npx"
        npx.write_text(NPX)
        npx.chmod(0o755)
        self.preload = self.tmp / "redirect.mjs"
        self.preload.write_text(REDIRECT)
        self.store = None

    def tearDown(self):
        if self.store:
            self.store.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_job(self, secrets, dry_run="", **routes):
        table = {TOKEN: (200, {"access_token": "ya29.t"}),
                 UPLOAD: (200, {"itemId": CREDS["EXTENSION_ID"], "uploadState": "SUCCEEDED"}),
                 PUBLISH: (200, {"state": "PENDING_REVIEW"}),
                 STATUS: (200, {"itemId": CREDS["EXTENSION_ID"]})}
        names = {"token": TOKEN, "upload": UPLOAD, "publish": PUBLISH, "status": STATUS}
        table.update({names[k]: v for k, v in routes.items()})
        self.store = Store(table)
        env = {k: secrets.get(k, "") for k in CREDS}   # Actions sets unset secrets to ""
        env["DRY_RUN"] = dry_run
        controls = {"CWS_TEST_BASE": self.store.base,
                    "NODE_OPTIONS": f"--import {self.preload.as_uri()}"}
        return W.run_step(JOB, STEP, {**env, **controls}, self.work, [self.bin],
                          allow=tuple(controls))

    def test_publishes_through_the_cli(self):
        r = self.run_job(CREDS)
        self.assertEqual(r.code, 0, r.log)
        self.assertEqual(self.store.keys(), [TOKEN, UPLOAD, PUBLISH])
        token = json.loads(self.store.seen[0][1])
        self.assertEqual(token["refresh_token"], CREDS["REFRESH_TOKEN"])
        self.assertEqual(token["client_id"], CREDS["CLIENT_ID"])
        self.assertTrue(self.store.seen[1][1].startswith(b"PK"), "did not upload the zip")
        self.assertIn("Pending review", r.log)

    def test_missing_secrets_is_a_notice_and_never_a_publish(self):
        r = self.run_job({})
        self.assertEqual(r.code, 0, r.log)
        self.assertIn("::notice title=Chrome Web Store::skipped", r.log)
        self.assertEqual(self.store.keys(), [])

    def test_half_configured_secrets_fail_the_job(self):
        r = self.run_job({"CLIENT_ID": "x", "EXTENSION_ID": "y"})
        self.assertEqual(r.code, 1, r.log)
        self.assertIn("::error title=Chrome Web Store::", r.log)
        self.assertIn("REFRESH_TOKEN", r.log)
        self.assertEqual(self.store.keys(), [])

    def test_dry_run_signs_in_and_reads_the_item_only(self):
        r = self.run_job(CREDS, dry_run="true")
        self.assertEqual(r.code, 0, r.log)
        self.assertEqual(self.store.keys(), [TOKEN, STATUS])
        self.assertIn("nothing uploaded", r.log)

    def test_dry_run_with_bad_credentials_fails(self):
        r = self.run_job(CREDS, dry_run="true",
                         token=(400, {"error": "invalid_grant",
                                      "error_description": "Token has been expired or revoked."}))
        self.assertNotEqual(r.code, 0, r.log)

    def test_a_refused_token_fails_the_job(self):
        r = self.run_job(CREDS, token=(400, {"error": "invalid_grant"}))
        self.assertNotEqual(r.code, 0, r.log)
        self.assertNotIn(UPLOAD, self.store.keys())

    def test_a_failed_upload_fails_the_job_and_publishes_nothing(self):
        r = self.run_job(CREDS, upload=(200, {"uploadState": "FAILED"}))
        self.assertNotEqual(r.code, 0, r.log)
        self.assertNotIn(PUBLISH, self.store.keys())

    def test_a_rejected_publish_fails_the_job(self):
        r = self.run_job(CREDS, publish=(200, {"state": "REJECTED"}))
        self.assertNotEqual(r.code, 0, r.log)


if __name__ == "__main__":
    unittest.main()
