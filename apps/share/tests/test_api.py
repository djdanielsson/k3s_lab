"""HTTP API tests for the share broker using stubbed Kube/Tailscale clients."""
import base64
import copy
import http.client
import importlib.util
import json
import os
from pathlib import Path
import unittest
import urllib.error
import urllib.request
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
spec = importlib.util.spec_from_file_location("share_broker", ROOT / "share.py")
share = importlib.util.module_from_spec(spec)
spec.loader.exec_module(share)

ALLOWLIST = {
    "caretrack": {
        "guestTag": "tag:guest-caretrack",
        "shareTag": "tag:share-caretrack",
        "hostname": "share-caretrack.tail7f3c08.ts.net",
    },
    "flock-health": {
        "guestTag": "tag:guest-flock-health",
        "shareTag": "tag:share-flock-health",
        "hostname": "share-flock-health.tail7f3c08.ts.net",
    },
}
TOKEN = "test-api-token"
AUTHKEY = "SUPER_SECRET_AUTH_KEY"


class StubKube:
    def __init__(self, active=True):
        self.active = active
        self.shares = {}
        self.secrets = {}

    def list_shares(self):
        return [copy.deepcopy(s) for s in self.shares.values()]

    def get_share(self, name):
        share_object = self.shares.get(name)
        return copy.deepcopy(share_object) if share_object else None

    def create_share(self, manifest):
        name = manifest["metadata"]["name"]
        spec = copy.deepcopy(manifest["spec"])
        if self.active:
            share_id = share.derive_share_id(name)
            entry = ALLOWLIST.get(spec.get("app"), {})
            status = {
                "shareId": share_id,
                "state": "Active",
                "createdAt": "2026-12-26T00:00:00Z",
                "expiresAt": "2026-12-26T08:00:00Z",
                "hostname": entry.get("hostname", ""),
                "keyId": "key-123",
            }
            command = share.join_command(AUTHKEY, share_id, spec["recipient"])
            values = {"authkey": AUTHKEY, "joinCommand": command}
            self.secrets[share.secret_name(share_id)] = {
                "data": {
                    key: base64.b64encode(value.encode()).decode()
                    for key, value in values.items()
                }
            }
        else:
            status = {"state": "Pending"}
        self.shares[name] = {
            "metadata": {"name": name, "namespace": "share"},
            "spec": spec,
            "status": status,
        }
        return copy.deepcopy(self.shares[name])

    def patch_share(self, name, patch):
        share_object = self.shares.get(name)
        if share_object is None:
            raise share.ApiError(f"PATCH shares/{name}: HTTP 404", status=404)
        for key, value in (patch.get("spec") or {}).items():
            share_object["spec"][key] = value
        return copy.deepcopy(share_object)

    def get_secret(self, name):
        secret = self.secrets.get(name)
        return copy.deepcopy(secret) if secret else None


class StubTailscale:
    def list_devices(self):
        return []


def seed_share(kube, name, state="Active", revoked=False, app="caretrack"):
    kube.shares[name] = {
        "metadata": {"name": name, "namespace": "share"},
        "spec": {
            "app": app,
            "recipient": "alice",
            "hours": 1,
            "revoked": revoked,
        },
        "status": {
            "state": state,
            "shareId": share.derive_share_id(name),
            "createdAt": "2026-12-26T00:00:00Z",
            "expiresAt": "2026-12-26T01:00:00Z",
        },
    }


class ApiTestBase(unittest.TestCase):
    def setUp(self):
        self.kube = StubKube()
        self.broker = share.Broker(
            self.kube, StubTailscale(), lambda: ALLOWLIST
        )
        self.server = share.start_api_server(
            self.broker, lambda: ALLOWLIST, TOKEN,
            host="127.0.0.1", port=0,
            wait_seconds=0.05, poll_interval=0.01,
        )
        self.port = self.server.server_address[1]

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def request(self, method, path, token=TOKEN, body=None):
        url = f"http://127.0.0.1:{self.port}{path}"
        headers = {}
        data = None
        if body is not None:
            data = body if isinstance(body, bytes) else json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, json.loads(response.read()), response.headers
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read()), error.headers


class ApiAuth(ApiTestBase):
    def test_healthz_needs_no_token(self):
        status, payload, headers = self.request("GET", "/healthz", token=None)
        self.assertEqual(status, 200)
        self.assertEqual(payload, {"ok": True})
        self.assertEqual(headers["Content-Type"], "application/json")

    def test_missing_and_wrong_token_are_rejected(self):
        for token in (None, "", "wrong-token"):
            status, payload, _ = self.request("GET", "/shares", token=token)
            self.assertEqual(status, 401)
            self.assertEqual(payload, {"error": "unauthorized"})

    def test_api_without_configured_token_rejects_requests_but_stays_healthy(self):
        # Liveness must not depend on the API token: the controller has to keep
        # running (and expiring shares) even when the token Secret is empty.
        server = share.start_api_server(
            self.broker, lambda: ALLOWLIST, "", host="127.0.0.1", port=0,
            wait_seconds=0.05, poll_interval=0.01,
        )
        self.assertIsNotNone(server)
        try:
            port = server.server_address[1]
            with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/healthz", timeout=5
            ) as response:
                self.assertEqual(response.status, 200)
            request = urllib.request.Request(
                f"http://127.0.0.1:{port}/shares",
                headers={"Authorization": f"Bearer {TOKEN}"},
            )
            with self.assertRaises(urllib.error.HTTPError) as raised:
                urllib.request.urlopen(request, timeout=5)
            self.assertEqual(raised.exception.code, 401)
        finally:
            server.shutdown()
            server.server_close()

        env = dict(os.environ)
        env.pop("SHARE_API_TOKEN", None)
        env["SHARE_API_PORT"] = "0"
        with mock.patch.dict(os.environ, env, clear=True):
            server = share.start_api_from_env(self.broker, lambda: ALLOWLIST)
            self.assertIsNotNone(server)
            server.shutdown()
            server.server_close()


class ApiEndpoints(ApiTestBase):
    def test_apps_lists_allowlist(self):
        status, payload, _ = self.request("GET", "/apps")
        self.assertEqual(status, 200)
        self.assertEqual(
            payload,
            {
                "apps": [
                    {
                        "app": "caretrack",
                        "hostname": "share-caretrack.tail7f3c08.ts.net",
                    },
                    {
                        "app": "flock-health",
                        "hostname": "share-flock-health.tail7f3c08.ts.net",
                    },
                ]
            },
        )

    def test_create_returns_201_with_join_command(self):
        status, payload, headers = self.request(
            "POST",
            "/shares",
            body={
                "app": "caretrack",
                "recipient": "alice",
                "hours": 8,
                "note": "tax review",
            },
        )
        self.assertEqual(status, 201)
        self.assertEqual(headers["Content-Type"], "application/json")
        self.assertEqual(
            set(payload),
            {"name", "app", "recipient", "expiresAt", "hostname", "joinCommand"},
        )
        self.assertRegex(payload["name"], r"^share-[0-9a-f]{8}$")
        self.assertEqual(payload["app"], "caretrack")
        self.assertEqual(payload["recipient"], "alice")
        self.assertEqual(
            payload["hostname"], "share-caretrack.tail7f3c08.ts.net"
        )
        self.assertEqual(payload["expiresAt"], "2026-12-26T08:00:00Z")
        self.assertIn("--auth-key=" + AUTHKEY, payload["joinCommand"])
        self.assertEqual(
            self.kube.shares[payload["name"]]["spec"]["note"], "tax review"
        )

    def test_create_validation_errors_are_400(self):
        cases = [
            {"app": "argocd", "recipient": "alice", "hours": 2},
            {"app": "caretrack", "recipient": "alice", "hours": 0},
            {"app": "caretrack", "recipient": "alice", "hours": 73},
            {"app": "caretrack", "recipient": "alice", "hours": "2"},
            {"app": "caretrack", "recipient": "", "hours": 2},
        ]
        for body in cases:
            status, payload, _ = self.request("POST", "/shares", body=body)
            self.assertEqual(status, 400, body)
            self.assertIn("error", payload)
        self.assertEqual(self.kube.shares, {})

    def test_create_timeout_returns_504_with_share_name(self):
        self.kube.active = False
        status, payload, _ = self.request(
            "POST",
            "/shares",
            body={"app": "caretrack", "recipient": "alice", "hours": 2},
        )
        self.assertEqual(status, 504)
        self.assertRegex(payload["name"], r"^share-[0-9a-f]{8}$")
        self.assertIn(payload["name"], self.kube.shares)
        self.assertEqual(payload["state"], "Pending")

    def test_list_shares_never_exposes_auth_key_or_join_command(self):
        self.request(
            "POST",
            "/shares",
            body={"app": "caretrack", "recipient": "alice", "hours": 2},
        )
        status, payload, _ = self.request("GET", "/shares")
        self.assertEqual(status, 200)
        self.assertEqual(len(payload["shares"]), 1)
        item = payload["shares"][0]
        self.assertEqual(
            set(item),
            {
                "name",
                "app",
                "recipient",
                "state",
                "createdAt",
                "expiresAt",
                "note",
            },
        )
        serialized = json.dumps(payload)
        self.assertNotIn(AUTHKEY, serialized)
        self.assertNotIn("joinCommand", serialized)
        self.assertNotIn("authkey", serialized)

    def test_revoke_unknown_is_404_and_known_is_202(self):
        status, payload, _ = self.request("POST", "/shares/share-deadbeef/revoke")
        self.assertEqual(status, 404)
        self.assertIn("error", payload)

        seed_share(self.kube, "share-12345678")
        status, payload, _ = self.request("POST", "/shares/share-12345678/revoke")
        self.assertEqual(status, 202)
        self.assertEqual(payload, {"name": "share-12345678", "revoked": True})
        self.assertTrue(
            self.kube.shares["share-12345678"]["spec"]["revoked"]
        )

    def test_revoke_all_marks_live_shares_only(self):
        seed_share(self.kube, "share-11111111", state="Active")
        seed_share(self.kube, "share-22222222", state="Pending")
        seed_share(self.kube, "share-33333333", state="Active", revoked=True)
        seed_share(self.kube, "share-44444444", state="Expired")
        status, payload, _ = self.request("POST", "/shares/revoke-all")
        self.assertEqual(status, 200)
        self.assertEqual(
            sorted(payload["revoked"]), ["share-11111111", "share-22222222"]
        )
        for name in ("share-11111111", "share-22222222"):
            self.assertTrue(self.kube.shares[name]["spec"]["revoked"])
        self.assertFalse(self.kube.shares["share-44444444"]["spec"]["revoked"])

    def test_unknown_path_and_wrong_method(self):
        status, _, _ = self.request("GET", "/nope")
        self.assertEqual(status, 404)
        status, _, _ = self.request("POST", "/apps", body={})
        self.assertEqual(status, 405)
        status, _, _ = self.request("GET", "/shares/revoke-all")
        self.assertEqual(status, 405)
        status, _, _ = self.request("GET", "/shares/share-12345678/revoke")
        self.assertEqual(status, 405)

    def test_malformed_and_non_object_json_are_400(self):
        for body in (b"{not json", b"", b"[]", b'"string"'):
            status, payload, _ = self.request("POST", "/shares", body=body)
            self.assertEqual(status, 400, body)
            self.assertIn("error", payload)

    def test_oversized_body_is_rejected(self):
        connection = http.client.HTTPConnection(
            "127.0.0.1", self.port, timeout=5
        )
        connection.putrequest("POST", "/shares")
        connection.putheader("Authorization", f"Bearer {TOKEN}")
        connection.putheader("Content-Type", "application/json")
        connection.putheader(
            "Content-Length", str(share.MAX_BODY_BYTES + 1)
        )
        connection.endheaders()
        response = connection.getresponse()
        self.assertEqual(response.status, 413)
        payload = json.loads(response.read())
        self.assertIn("error", payload)
        connection.close()
        self.assertEqual(self.kube.shares, {})

    def test_direct_dispatch_caps_body(self):
        api = share.ShareApi(
            self.broker, lambda: ALLOWLIST, TOKEN,
            wait_seconds=0.01, poll_interval=0.005,
        )
        status, payload = api.dispatch(
            "POST",
            "/shares",
            {"Authorization": f"Bearer {TOKEN}"},
            b"x" * (share.MAX_BODY_BYTES + 1),
        )
        self.assertEqual(status, 413)
        self.assertIn("error", payload)


if __name__ == "__main__":
    unittest.main()
