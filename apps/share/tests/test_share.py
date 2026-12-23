"""Pure-logic and stubbed-HTTP tests for the share broker (no network)."""
import base64
import importlib.util
import json
from pathlib import Path
import re
import textwrap
import unittest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
spec = importlib.util.spec_from_file_location("share_broker", ROOT / "share.py")
share = importlib.util.module_from_spec(spec)
spec.loader.exec_module(share)


def shipped_allowlist():
    text = (ROOT / "configmap.yaml").read_text()
    match = re.search(r"apps\.json: \|\n((?:    .*\n?)+)", text)
    if not match:
        raise AssertionError("apps.json block missing from configmap.yaml")
    return share.parse_allowlist(json.loads(textwrap.dedent(match.group(1))))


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


class StubTransport:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def request(self, method, url, headers=None, body=None, missing_ok=False):
        self.calls.append({
            "method": method,
            "url": url,
            "headers": dict(headers or {}),
            "body": body,
            "missing_ok": missing_ok,
        })
        if not self.responses:
            raise AssertionError(f"unexpected HTTP call: {method} {url}")
        return self.responses.pop(0)


class AllowlistAndValidation(unittest.TestCase):
    def test_shipped_allowlist_has_the_four_apps(self):
        allowlist = shipped_allowlist()
        self.assertEqual(
            sorted(allowlist),
            ["caretrack", "churchprayer", "flock-health", "onechurchui"],
        )
        self.assertEqual(
            allowlist["flock-health"],
            {
                "guestTag": "tag:guest-flock-health",
                "shareTag": "tag:share-flock-health",
                "hostname": "share-flock-health.tail7f3c08.ts.net",
            },
        )

    def test_unknown_app_is_refused(self):
        with self.assertRaisesRegex(ValueError, "allowlist"):
            share.validate_share_spec(
                {"app": "argocd", "recipient": "alice", "hours": 1}, ALLOWLIST
            )

    def test_recipient_is_required(self):
        for recipient in ("", "   ", None):
            with self.assertRaisesRegex(ValueError, "recipient"):
                share.validate_share_spec(
                    {"app": "caretrack", "recipient": recipient, "hours": 2},
                    ALLOWLIST,
                )

    def test_hours_bounds_and_types(self):
        for hours in (1, 24, 72):
            entry = share.validate_share_spec(
                {"app": "caretrack", "recipient": "alice", "hours": hours},
                ALLOWLIST,
            )
            self.assertEqual(entry["guestTag"], "tag:guest-caretrack")
        for hours in (0, 73, -1, True, 1.5, "2", None):
            with self.assertRaisesRegex(ValueError, "hours"):
                share.validate_share_spec(
                    {"app": "caretrack", "recipient": "alice", "hours": hours},
                    ALLOWLIST,
                )

    def test_note_is_optional_string(self):
        entry = share.validate_share_spec(
            {"app": "caretrack", "recipient": "alice", "hours": 1, "note": "hi"},
            ALLOWLIST,
        )
        self.assertIn("guestTag", entry)
        with self.assertRaisesRegex(ValueError, "note"):
            share.validate_share_spec(
                {"app": "caretrack", "recipient": "alice", "hours": 1, "note": 5},
                ALLOWLIST,
            )


class NamesAndCommands(unittest.TestCase):
    def test_slug_format_and_truncation(self):
        self.assertEqual(share.slugify_recipient("Alice Q. Smith"), "alice-q-smith")
        self.assertEqual(share.slugify_recipient("  --Alice!!  "), "alice")
        self.assertEqual(share.slugify_recipient("---"), "guest")
        long_slug = share.slugify_recipient("A Very Long Recipient Name")
        self.assertLessEqual(len(long_slug), 16)
        self.assertFalse(long_slug.endswith("-"))
        self.assertRegex(long_slug, r"^[a-z0-9-]+$")

    def test_share_id_secret_and_device_names(self):
        self.assertEqual(share.derive_share_id("share-abc12345"), "abc12345")
        self.assertEqual(share.derive_share_id("custom"), "custom")
        self.assertEqual(share.secret_name("abc12345"), "share-abc12345")
        self.assertEqual(
            share.share_device_name("abc12345", "Alice Q. Smith"),
            "share-abc12345-alice-q-smith",
        )

    def test_join_command_shape(self):
        self.assertEqual(
            share.join_command("EXAMPLE_AUTHKEY", "abc12345", "Alice Q. Smith"),
            "tailscale up --auth-key=EXAMPLE_AUTHKEY "
            "--hostname=share-abc12345-alice-q-smith",
        )


class ExpiryDecision(unittest.TestCase):
    def test_revoked_wins_immediately(self):
        now = 1_800_000_000
        status = {"expiresAt": share.format_time(now + 3600)}
        self.assertEqual(
            share.terminal_state({"revoked": True}, status, now), "Revoked"
        )

    def test_expires_at_deadline(self):
        now = 1_800_000_000
        expires = now + 2 * 3600
        status = {"expiresAt": share.format_time(expires)}
        self.assertIsNone(share.terminal_state({"revoked": False}, status, expires - 1))
        self.assertEqual(share.terminal_state({"revoked": False}, status, expires), "Expired")
        self.assertEqual(share.terminal_state({"revoked": False}, status, expires + 10), "Expired")

    def test_failed_share_past_expiry_is_still_terminal_for_cleanup(self):
        now = 1_800_000_000
        status = {"state": "Failed", "expiresAt": share.format_time(now - 1)}
        self.assertEqual(share.terminal_state({"revoked": False}, status, now), "Expired")

    def test_live_share_predicate(self):
        now = 1_800_000_000
        base = {
            "metadata": {"name": "share-abc"},
            "spec": {"app": "caretrack", "revoked": False},
            "status": {"state": "Active", "expiresAt": share.format_time(now + 60)},
        }
        self.assertTrue(share.is_live_share(base, now))
        self.assertFalse(share.is_live_share(base, now + 61))
        revoked = json.loads(json.dumps(base))
        revoked["spec"]["revoked"] = True
        self.assertFalse(share.is_live_share(revoked, now))
        expired = json.loads(json.dumps(base))
        expired["status"]["state"] = "Expired"
        self.assertFalse(share.is_live_share(expired, now))

    def test_time_parse_roundtrip_and_invalid(self):
        formatted = share.format_time(1_800_000_000)
        self.assertEqual(formatted, "2027-01-15T08:00:00Z")
        self.assertEqual(share.parse_time(formatted), 1_800_000_000)
        self.assertIsNone(share.parse_time("not-a-time"))
        self.assertIsNone(share.parse_time(None))


class KeyRequestBody(unittest.TestCase):
    def test_create_key_request_body_shape(self):
        self.assertEqual(
            share.build_key_request(2, "tag:guest-caretrack", "share-abc12345"),
            {
                "capabilities": {
                    "devices": {
                        "create": {
                            "reusable": False,
                            "ephemeral": False,
                            "preauthorized": True,
                            "tags": ["tag:guest-caretrack"],
                        }
                    }
                },
                "expirySeconds": 2 * 3600 + 600,
                "description": "share share-abc12345",
            },
        )

    def test_create_key_uses_oauth_token_and_bearer_auth(self):
        transport = StubTransport([
            json.dumps({"access_token": "oauth-token", "expires_in": 3600}).encode(),
            json.dumps({"id": "key-123", "key": "example-key-value"}).encode(),
        ])
        client = share.TailscaleClient(transport, "client-id", "client-secret")
        result = client.create_key("tag:guest-caretrack", 2, "share abc")
        self.assertEqual(result["id"], "key-123")
        self.assertEqual(len(transport.calls), 2)
        token_call, key_call = transport.calls
        self.assertEqual(token_call["method"], "POST")
        self.assertEqual(token_call["url"], "https://api.tailscale.com/api/v2/oauth/token")
        expected_basic = base64.b64encode(b"client-id:client-secret").decode()
        self.assertEqual(token_call["headers"]["Authorization"], "Basic " + expected_basic)
        self.assertEqual(token_call["body"], b"grant_type=client_credentials")
        self.assertEqual(key_call["method"], "POST")
        self.assertEqual(key_call["url"], "https://api.tailscale.com/api/v2/tailnet/-/keys")
        self.assertEqual(key_call["headers"]["Authorization"], "Bearer oauth-token")
        self.assertEqual(
            json.loads(key_call["body"]),
            share.build_key_request(2, "tag:guest-caretrack", "share abc"),
        )

    def test_delete_key_encoded_and_missing_ok(self):
        transport = StubTransport([b"", b""])
        client = share.TailscaleClient(transport, "id", "secret")
        transport.responses = [
            json.dumps({"access_token": "tok"}).encode(),
            b"",
            b"",
        ]
        client.delete_key("key/with space")
        call = transport.calls[1]
        self.assertEqual(call["method"], "DELETE")
        self.assertTrue(call["url"].endswith("/tailnet/-/keys/key%2Fwith%20space"))
        self.assertTrue(call["missing_ok"])


class DeviceAttribution(unittest.TestCase):
    def setUp(self):
        self.devices = [
            {
                "id": "by-name",
                "hostname": "share-abc-alice",
                "name": "share-abc-alice.tail7f3c08.ts.net",
                "tags": ["tag:guest-caretrack"],
            },
            {
                "id": "by-magic-name",
                "hostname": "other-host",
                "name": "share-abc-alice.tail7f3c08.ts.net.",
                "tags": ["tag:guest-caretrack"],
            },
            {
                "id": "by-id",
                "hostname": "guest-laptop",
                "name": "guest-laptop.tail7f3c08.ts.net",
                "tags": ["tag:guest-caretrack"],
            },
            {
                "id": "non-guest",
                "hostname": "share-abc-alice",
                "tags": ["tag:k3s"],
            },
            {
                "id": "untagged",
                "hostname": "share-abc-alice",
                "tags": [],
            },
        ]

    def test_matches_tag_and_hostname_or_falls_back_to_id(self):
        matched = share.match_share_devices(
            self.devices, "tag:guest-caretrack",
            device_name="share-abc-alice", device_id="by-id",
        )
        self.assertEqual({d["id"] for d in matched}, {"by-name", "by-magic-name"})

    def test_falls_back_to_device_id_but_still_requires_guest_tag(self):
        matched = share.match_share_devices(
            self.devices, "tag:guest-caretrack",
            device_name="nonexistent", device_id="by-id",
        )
        self.assertEqual([d["id"] for d in matched], ["by-id"])
        self.assertEqual(
            share.match_share_devices(
                self.devices, "tag:guest-caretrack",
                device_name="nonexistent", device_id="non-guest",
            ),
            [],
        )

    def test_never_matches_non_guest_device(self):
        non_guest = [
            d for d in self.devices if d["id"] in ("non-guest", "untagged")
        ]
        self.assertEqual(
            share.match_share_devices(
                non_guest, "tag:guest-caretrack",
                device_name="share-abc-alice", device_id="untagged",
            ),
            [],
        )


class SweepPredicate(unittest.TestCase):
    def setUp(self):
        self.now = 1_800_000_000
        self.shares = [
            {
                "metadata": {"name": "share-abc12345"},
                "spec": {"app": "caretrack", "revoked": False},
                "status": {
                    "state": "Active",
                    "shareId": "abc12345",
                    "deviceName": "share-abc12345-alice",
                    "deviceId": "by-id",
                    "expiresAt": share.format_time(self.now + 3600),
                },
            }
        ]
        self.devices = [
            {
                "id": "by-id",
                "hostname": "renamed-device",
                "tags": ["tag:guest-caretrack"],
            },
            {
                "id": "by-name",
                "hostname": "share-abc12345-alice",
                "tags": ["tag:guest-caretrack"],
            },
            {
                "id": "by-prefix",
                "hostname": "share-abc12345-unattributed",
                "tags": ["tag:guest-caretrack"],
            },
            {
                "id": "stranger",
                "hostname": "someone-phone",
                "tags": ["tag:guest-caretrack"],
            },
            {
                "id": "proxy",
                "hostname": "share-abc12345-alice",
                "tags": ["tag:k3s"],
            },
            {
                "id": "other-guest",
                "hostname": "share-abc12345-unattributed",
                "tags": ["tag:guest-churchprayer"],
            },
            {
                "id": "untagged",
                "hostname": "share-abc12345-unattributed",
                "tags": [],
            },
        ]

    def ids(self, devices):
        return {d["id"] for d in devices}

    def test_live_shares_claim_devices_but_unattributed_guest_is_swept(self):
        swept = share.sweep_devices(
            self.devices, ALLOWLIST, self.shares, self.now
        )
        self.assertEqual(self.ids(swept), {"stranger"})

    def test_non_guest_tag_devices_are_never_swept(self):
        swept = share.sweep_devices(
            self.devices, ALLOWLIST, self.shares, self.now
        )
        self.assertFalse(
            self.ids(swept) & {"proxy", "other-guest", "untagged"}
        )

    def test_expired_or_revoked_share_does_not_protect_guest_devices(self):
        expired = json.loads(json.dumps(self.shares))
        expired[0]["status"]["expiresAt"] = share.format_time(self.now - 1)
        swept = share.sweep_devices(self.devices, ALLOWLIST, expired, self.now)
        self.assertEqual(
            self.ids(swept),
            {"by-id", "by-name", "by-prefix", "stranger"},
        )
        revoked = json.loads(json.dumps(self.shares))
        revoked[0]["spec"]["revoked"] = True
        swept = share.sweep_devices(self.devices, ALLOWLIST, revoked, self.now)
        self.assertEqual(
            self.ids(swept),
            {"by-id", "by-name", "by-prefix", "stranger"},
        )

    def test_failed_share_past_expiry_does_not_protect_devices(self):
        failed = json.loads(json.dumps(self.shares))
        failed[0]["status"]["state"] = "Failed"
        failed[0]["status"]["expiresAt"] = share.format_time(self.now - 50)
        swept = share.sweep_devices(self.devices, ALLOWLIST, failed, self.now)
        self.assertIn("by-id", self.ids(swept))
        self.assertIn("by-name", self.ids(swept))

    def test_share_for_other_app_does_not_claim_this_guest_tag(self):
        other = json.loads(json.dumps(self.shares))
        other[0]["spec"]["app"] = "flock-health"
        swept = share.sweep_devices(self.devices, ALLOWLIST, other, self.now)
        self.assertEqual(
            self.ids(swept),
            {"by-id", "by-name", "by-prefix", "stranger"},
        )


if __name__ == "__main__":
    unittest.main()
