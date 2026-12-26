#!/usr/bin/env python3
"""Single-purpose broker for time-boxed, single-app tailnet shares.

Everything here uses the Python standard library. The Kubernetes API and the
Tailscale API are called with urllib using the pod's service-account token and
the OAuth client credentials from the share-broker-oauth Secret. Auth keys are
only ever written to the per-share Secret and the join command printed by
`create`; they are never logged or put in Share status.
"""

import argparse
import base64
import copy
from datetime import datetime, timezone
import hmac
import http.server
import json
import logging
import os
from pathlib import Path
import re
import secrets
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

API_GROUP = "share.danielsson.us.com"
API_VERSION = "v1alpha1"
NAMESPACE = "share"
MIN_HOURS = 1
MAX_HOURS = 72
KEY_EXPIRY_GRACE_SECONDS = 600
CLI_WAIT_SECONDS = 60
MAX_BODY_BYTES = 64 * 1024
DEFAULT_API_PORT = 8080
TAILSCALE_API = "https://api.tailscale.com/api/v2"
TAILSCALE_TOKEN_URL = TAILSCALE_API + "/oauth/token"
DEFAULT_ALLOWLIST_PATH = "/etc/share/apps.json"

log = logging.getLogger("share-broker")


class BrokerError(Exception):
    pass


class ApiError(BrokerError):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


def safe_error(error):
    if isinstance(error, (ApiError, BrokerError, ValueError)):
        text = str(error)
    else:
        text = f"{type(error).__name__}: {error}"
    return text[:300]


class HttpTransport:
    """Thin urllib wrapper that never includes response bodies in errors."""

    def __init__(self, ca=None, timeout=30):
        context = ssl.create_default_context(cafile=ca) if ca else ssl.create_default_context()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPSHandler(context=context)
        )
        self.timeout = timeout

    def request(self, method, url, headers=None, body=None, missing_ok=False):
        request = urllib.request.Request(
            url, data=body, headers=dict(headers or {}), method=method
        )
        try:
            with self.opener.open(request, timeout=self.timeout) as response:
                return response.read()
        except urllib.error.HTTPError as error:
            if missing_ok and error.code in (404, 410):
                return b""
            raise ApiError(f"{method} {url.split('?', 1)[0]}: HTTP {error.code}", status=error.code) from None
        except (urllib.error.URLError, TimeoutError, OSError):
            raise ApiError(f"{method} {url.split('?', 1)[0]}: transport failed") from None


def parse_allowlist(data):
    if not isinstance(data, dict):
        raise ValueError("allowlist must be an object")
    result = {}
    for app, entry in data.items():
        if not isinstance(app, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]*", app):
            raise ValueError("allowlist contains an invalid app name")
        if not isinstance(entry, dict):
            raise ValueError(f"allowlist entry for {app} must be an object")
        cleaned = {}
        for field in ("guestTag", "shareTag", "hostname"):
            value = entry.get(field)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"allowlist entry for {app} is missing {field}")
            cleaned[field] = value.strip()
        result[app] = cleaned
    return result


def load_allowlist(path=DEFAULT_ALLOWLIST_PATH):
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        raise BrokerError(f"cannot read share allowlist at {path}") from None
    try:
        return parse_allowlist(data)
    except ValueError as error:
        raise BrokerError(str(error)) from None


def validate_share_spec(spec, allowlist):
    if not isinstance(spec, dict):
        raise ValueError("spec must be an object")
    app = spec.get("app")
    if not isinstance(app, str) or app not in allowlist:
        raise ValueError("app is not in the share allowlist")
    recipient = spec.get("recipient")
    if not isinstance(recipient, str) or not recipient.strip():
        raise ValueError("recipient is required")
    hours = spec.get("hours")
    if isinstance(hours, bool) or not isinstance(hours, int) or not (MIN_HOURS <= hours <= MAX_HOURS):
        raise ValueError(f"hours must be an integer between {MIN_HOURS} and {MAX_HOURS}")
    note = spec.get("note")
    if note is not None and not isinstance(note, str):
        raise ValueError("note must be a string")
    return allowlist[app]


def slugify_recipient(recipient, max_len=16):
    slug = re.sub(r"[^a-z0-9]+", "-", str(recipient).lower()).strip("-")
    if len(slug) > max_len:
        slug = slug[:max_len].rstrip("-")
    return slug or "guest"


def derive_share_id(name):
    if name.startswith("share-") and len(name) > len("share-"):
        return name[len("share-"):]
    return name


def secret_name(share_id):
    return f"share-{share_id}"


def share_device_name(share_id, recipient):
    return f"share-{share_id}-{slugify_recipient(recipient)}"


def join_command(authkey, share_id, recipient):
    return (
        f"tailscale up --auth-key={authkey} "
        f"--hostname={share_device_name(share_id, recipient)}"
    )


def build_key_request(hours, guest_tag, name):
    return {
        "capabilities": {
            "devices": {
                "create": {
                    "reusable": False,
                    "ephemeral": False,
                    "preauthorized": True,
                    "tags": [guest_tag],
                }
            }
        },
        "expirySeconds": hours * 3600 + KEY_EXPIRY_GRACE_SECONDS,
        "description": f"share {name}",
    }


def format_time(epoch):
    return datetime.fromtimestamp(int(epoch), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_time(value):
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def terminal_state(spec, status, now):
    if spec.get("revoked") is True:
        return "Revoked"
    expires = parse_time(status.get("expiresAt"))
    if expires is not None and now >= expires:
        return "Expired"
    return None


def is_live_share(share, now):
    spec = share.get("spec") or {}
    status = share.get("status") or {}
    if spec.get("revoked") is True:
        return False
    if status.get("state") in ("Expired", "Revoked"):
        return False
    expires = parse_time(status.get("expiresAt"))
    if expires is not None and now >= expires:
        return False
    return True


def device_tags(device):
    tags = device.get("tags") or []
    return tags if isinstance(tags, list) else []


def device_hostnames(device):
    names = []
    hostname = device.get("hostname")
    if isinstance(hostname, str) and hostname:
        names.append(hostname.rstrip("."))
    magic = device.get("name")
    if isinstance(magic, str) and magic:
        magic = magic.rstrip(".")
        names.append(magic)
        names.append(magic.split(".", 1)[0])
    return names


def match_share_devices(devices, guest_tag, device_name=None, device_id=None):
    """Find a share's device. A guest tag is mandatory; never match anything else."""
    tagged = [d for d in devices if guest_tag in device_tags(d)]
    if device_name:
        by_name = [d for d in tagged if device_name in device_hostnames(d)]
        if by_name:
            return by_name
    if device_id:
        return [d for d in tagged if d.get("id") == device_id]
    return []


def share_matches_device(device, share):
    status = share.get("status") or {}
    device_id = status.get("deviceId")
    if device_id and device.get("id") == device_id:
        return True
    recorded_name = status.get("deviceName")
    hostnames = device_hostnames(device)
    if recorded_name and recorded_name in hostnames:
        return True
    share_id = status.get("shareId")
    if not share_id:
        metadata = share.get("metadata") or {}
        if metadata.get("name"):
            share_id = derive_share_id(metadata["name"])
    if share_id:
        prefix = f"share-{share_id}"
        if any(hostname.startswith(prefix) for hostname in hostnames):
            return True
    return False


def sweep_devices(devices, allowlist, shares, now):
    """Return guest devices that no live share can account for.

    Only devices carrying a guest tag from the allowlist are ever considered.
    """
    live_by_tag = {}
    for app, entry in allowlist.items():
        guest_tag = entry["guestTag"]
        live_by_tag.setdefault(guest_tag, [])
        live_by_tag[guest_tag].extend(
            share
            for share in shares
            if (share.get("spec") or {}).get("app") == app and is_live_share(share, now)
        )
    result = []
    for device in devices:
        tags = device_tags(device)
        guest_tags = [tag for tag in tags if tag in live_by_tag]
        if not guest_tags:
            continue
        claimed = any(
            share_matches_device(device, share)
            for tag in guest_tags
            for share in live_by_tag[tag]
        )
        if not claimed:
            result.append(device)
    return result


class TailscaleClient:
    def __init__(self, transport, client_id, client_secret):
        if not client_id or not client_secret:
            raise BrokerError("Tailscale OAuth client credentials are missing")
        self.transport = transport
        self.client_id = client_id
        self.client_secret = client_secret
        self._token = None
        self._token_expires = 0.0

    def _access_token(self):
        if self._token and time.monotonic() < self._token_expires:
            return self._token
        credentials = base64.b64encode(
            f"{self.client_id}:{self.client_secret}".encode()
        ).decode()
        body = urllib.parse.urlencode({"grant_type": "client_credentials"}).encode()
        headers = {
            "Authorization": "Basic " + credentials,
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
        }
        raw = self.transport.request("POST", TAILSCALE_TOKEN_URL, headers=headers, body=body)
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            raise ApiError("Tailscale OAuth token response was not JSON") from None
        token = data.get("access_token") if isinstance(data, dict) else None
        if not token:
            raise ApiError("Tailscale OAuth token response missing access_token")
        expires_in = data.get("expires_in", 3600)
        try:
            expires_in = int(expires_in)
        except (TypeError, ValueError):
            expires_in = 3600
        self._token = token
        self._token_expires = time.monotonic() + max(30, expires_in - 60)
        return token

    def request(self, method, path, body=None, missing_ok=False):
        headers = {
            "Authorization": "Bearer " + self._access_token(),
            "Accept": "application/json",
        }
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        raw = self.transport.request(
            method, TAILSCALE_API + path, headers=headers, body=data, missing_ok=missing_ok
        )
        if not raw:
            return None
        try:
            return json.loads(raw)
        except (TypeError, ValueError):
            raise ApiError(f"{method} {path}: response was not JSON") from None

    def create_key(self, guest_tag, hours, description):
        response = self.request(
            "POST", "/tailnet/-/keys",
            build_key_request(hours, guest_tag, description),
        )
        if not isinstance(response, dict) or not response.get("id") or not response.get("key"):
            raise ApiError("Tailscale key response missing id or key")
        return response

    def list_devices(self):
        response = self.request("GET", "/tailnet/-/devices")
        if isinstance(response, dict):
            devices = response.get("devices", [])
        elif isinstance(response, list):
            devices = response
        else:
            devices = []
        return devices if isinstance(devices, list) else []

    def delete_key(self, key_id):
        quoted = urllib.parse.quote(str(key_id), safe="")
        self.request("DELETE", f"/tailnet/-/keys/{quoted}", missing_ok=True)

    def expire_device(self, device_id):
        quoted = urllib.parse.quote(str(device_id), safe="")
        self.request("POST", f"/device/{quoted}/expire", missing_ok=True)

    def delete_device(self, device_id):
        quoted = urllib.parse.quote(str(device_id), safe="")
        self.request("DELETE", f"/device/{quoted}", missing_ok=True)


class KubeClient:
    def __init__(self, transport, token, namespace=NAMESPACE, base="https://kubernetes.default.svc"):
        if not token:
            raise BrokerError("Kubernetes service-account token is missing")
        self.transport = transport
        self.token = token
        self.namespace = namespace
        self.base = base.rstrip("/")

    def request(self, method, path, body=None, content_type="application/json", missing_ok=False):
        headers = {
            "Authorization": "Bearer " + self.token,
            "Accept": "application/json",
        }
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = content_type
        raw = self.transport.request(
            method, self.base + path, headers=headers, body=data, missing_ok=missing_ok
        )
        if not raw:
            return None
        try:
            return json.loads(raw)
        except (TypeError, ValueError):
            raise ApiError(f"{method} {path}: response was not JSON") from None

    def _shares_path(self):
        return (
            f"/apis/{API_GROUP}/{API_VERSION}/namespaces/"
            f"{self.namespace}/shares"
        )

    def list_shares(self):
        response = self.request("GET", self._shares_path())
        items = response.get("items", []) if isinstance(response, dict) else []
        return items if isinstance(items, list) else []

    def get_share(self, name):
        return self.request("GET", f"{self._shares_path()}/{name}", missing_ok=True)

    def create_share(self, manifest):
        return self.request("POST", self._shares_path(), manifest)

    def patch_share(self, name, patch):
        return self.request(
            "PATCH", f"{self._shares_path()}/{name}", patch,
            content_type="application/merge-patch+json",
        )

    def patch_share_status(self, name, status):
        return self.request(
            "PATCH", f"{self._shares_path()}/{name}/status", {"status": copy.deepcopy(status)},
            content_type="application/merge-patch+json",
        )

    def _secret_path(self, name):
        return f"/api/v1/namespaces/{self.namespace}/secrets/{name}"

    def get_secret(self, name):
        return self.request("GET", self._secret_path(name), missing_ok=True)

    def create_secret(self, name, values):
        data = {
            key: base64.b64encode(str(value).encode()).decode()
            for key, value in values.items()
        }
        manifest = {
            "apiVersion": "v1",
            "kind": "Secret",
            "metadata": {
                "name": name,
                "namespace": self.namespace,
                "labels": {"app": "share-broker"},
            },
            "type": "Opaque",
            "data": data,
        }
        return self.request(
            "POST", f"/api/v1/namespaces/{self.namespace}/secrets", manifest
        )

    def delete_secret(self, name):
        self.request("DELETE", self._secret_path(name), missing_ok=True)


def decode_secret(secret):
    data = secret.get("data") if isinstance(secret, dict) else None
    if not isinstance(data, dict):
        return {}
    return {
        key: base64.b64decode(value).decode()
        for key, value in data.items()
    }


class Broker:
    def __init__(self, kube, tailscale, allowlist_loader, now_fn=time.time):
        self.kube = kube
        self.tailscale = tailscale
        self.allowlist_loader = allowlist_loader
        self.now_fn = now_fn
        # Reconcile passes and API mutations share the same clients; serialize them.
        self.lock = threading.Lock()

    def reconcile_once(self):
        with self.lock:
            allowlist = self.allowlist_loader()
            now = self.now_fn()
            for share in self.kube.list_shares():
                try:
                    self.reconcile_share(share, allowlist, now)
                except Exception as error:
                    name = (share.get("metadata") or {}).get("name", "?")
                    log.warning("share %s reconcile failed: %s", name, safe_error(error))
            self.sweep(allowlist)

    def reconcile_share(self, share, allowlist, now):
        metadata = share.get("metadata") or {}
        name = metadata.get("name")
        if not name:
            return
        spec = share.get("spec") or {}
        status = dict(share.get("status") or {})
        initial_changed = False

        if not status.get("shareId"):
            status["shareId"] = derive_share_id(name)
            initial_changed = True
        if not status.get("createdAt"):
            status["createdAt"] = format_time(now)
            initial_changed = True

        try:
            entry = validate_share_spec(spec, allowlist)
        except ValueError as error:
            message = str(error)
            if initial_changed or status.get("state") != "Failed" or status.get("message") != message:
                status["state"] = "Failed"
                status["message"] = message
                self.kube.patch_share_status(name, status)
                log.info("share %s rejected: %s", name, message)
            return

        share_id = status["shareId"]
        created_at = parse_time(status.get("createdAt"))
        if created_at is None:
            created_at = int(now)
            status["createdAt"] = format_time(created_at)
            initial_changed = True
        if not status.get("expiresAt"):
            status["expiresAt"] = format_time(created_at + spec["hours"] * 3600)
            initial_changed = True
        if status.get("hostname") != entry["hostname"]:
            status["hostname"] = entry["hostname"]
            initial_changed = True
        expected_device = share_device_name(share_id, spec["recipient"])
        if not status.get("deviceName"):
            status["deviceName"] = expected_device
            initial_changed = True
        if not status.get("state"):
            status["state"] = "Pending"
            initial_changed = True
        if initial_changed:
            self.kube.patch_share_status(name, status)

        target = terminal_state(spec, status, now)
        if target is not None:
            if status.get("state") == target:
                return
            try:
                self._cleanup_share(name, entry, status)
            except Exception as error:
                status["state"] = "Failed"
                status["message"] = safe_error(error)
                self.kube.patch_share_status(name, status)
                log.warning("share %s cleanup failed: %s", name, status["message"])
                return
            status["state"] = target
            status["message"] = ""
            self.kube.patch_share_status(name, status)
            log.info("share %s marked %s", name, target)
            return

        if status.get("state") in ("Expired", "Revoked"):
            return
        if status.get("state") == "Active" and status.get("keyId"):
            return

        secret_object_name = secret_name(share_id)
        if status.get("keyId"):
            existing = self.kube.get_secret(secret_object_name)
            if existing:
                if status.get("state") != "Active":
                    status["state"] = "Active"
                    status["message"] = ""
                    self.kube.patch_share_status(name, status)
                return
            try:
                self.tailscale.delete_key(status["keyId"])
            except Exception as error:
                status["state"] = "Failed"
                status["message"] = safe_error(error)
                self.kube.patch_share_status(name, status)
                log.warning("share %s could not discard old key: %s", name, status["message"])
                return
            status["keyId"] = ""
        else:
            existing = self.kube.get_secret(secret_object_name)
            if existing:
                self.kube.delete_secret(secret_object_name)

        try:
            response = self.tailscale.create_key(
                entry["guestTag"], spec["hours"], f"share {name}"
            )
            key_id = response["id"]
            authkey = response["key"]
        except Exception as error:
            status["state"] = "Failed"
            status["message"] = safe_error(error)
            self.kube.patch_share_status(name, status)
            log.warning("share %s key creation failed: %s", name, status["message"])
            return

        status["keyId"] = key_id
        status["state"] = "Pending"
        try:
            self.kube.patch_share_status(name, status)
        except Exception as error:
            try:
                self.tailscale.delete_key(key_id)
            except Exception:
                pass
            log.warning("share %s key status update failed: %s", name, safe_error(error))
            return

        command = join_command(authkey, share_id, spec["recipient"])
        try:
            self.kube.create_secret(
                secret_object_name,
                {"authkey": authkey, "joinCommand": command},
            )
        except Exception as error:
            try:
                self.tailscale.delete_key(key_id)
            except Exception:
                pass
            status["state"] = "Failed"
            status["message"] = safe_error(error)
            try:
                self.kube.patch_share_status(name, status)
            except Exception:
                pass
            log.warning("share %s secret creation failed: %s", name, status["message"])
            return

        status["state"] = "Active"
        status["message"] = ""
        try:
            self.kube.patch_share_status(name, status)
        except Exception as error:
            log.warning("share %s activation status update failed: %s", name, safe_error(error))

    def _cleanup_share(self, name, entry, status):
        devices = self.tailscale.list_devices()
        matched = match_share_devices(
            devices,
            entry["guestTag"],
            device_name=status.get("deviceName"),
            device_id=status.get("deviceId"),
        )
        for device in matched:
            device_id = device.get("id")
            if device_id:
                self.tailscale.expire_device(device_id)
                self.tailscale.delete_device(device_id)
        if status.get("keyId"):
            self.tailscale.delete_key(status["keyId"])
        self.kube.delete_secret(secret_name(status["shareId"]))

    def sweep(self, allowlist):
        now = self.now_fn()
        try:
            shares = self.kube.list_shares()
        except Exception as error:
            log.warning("sweep skipped: cannot list shares: %s", safe_error(error))
            return
        try:
            devices = self.tailscale.list_devices()
        except Exception as error:
            log.warning("sweep skipped: cannot list devices: %s", safe_error(error))
            return

        for share in shares:
            if not is_live_share(share, now):
                continue
            metadata = share.get("metadata") or {}
            name = metadata.get("name")
            if not name:
                continue
            status = dict(share.get("status") or {})
            if status.get("deviceId"):
                continue
            app = (share.get("spec") or {}).get("app")
            entry = allowlist.get(app)
            if not entry:
                continue
            matched = match_share_devices(
                devices, entry["guestTag"],
                device_name=status.get("deviceName"),
                device_id=status.get("deviceId"),
            )
            if matched and matched[0].get("id"):
                status["deviceId"] = matched[0]["id"]
                try:
                    self.kube.patch_share_status(name, status)
                except Exception as error:
                    log.warning("share %s deviceId update failed: %s", name, safe_error(error))

        for device in sweep_devices(devices, allowlist, shares, now):
            device_id = device.get("id")
            if not device_id:
                continue
            try:
                self.tailscale.expire_device(device_id)
                self.tailscale.delete_device(device_id)
                log.info("swept unattributed guest device %s", device_id)
            except Exception as error:
                log.warning("sweep delete failed for %s: %s", device_id, safe_error(error))


def _service_account_dir():
    return Path(os.environ.get("KUBE_SA_DIR", "/var/run/secrets/kubernetes.io/serviceaccount"))


def runtime_namespace():
    return os.environ.get("POD_NAMESPACE") or NAMESPACE


def build_kube():
    sa_dir = _service_account_dir()
    token_path = sa_dir / "token"
    try:
        token = token_path.read_text().strip()
    except OSError:
        raise BrokerError("cannot read Kubernetes service-account token") from None
    ca_path = sa_dir / "ca.crt"
    transport = HttpTransport(ca=str(ca_path) if ca_path.exists() else None)
    return KubeClient(transport, token, namespace=runtime_namespace())


def build_tailscale(transport=None):
    client_id = os.environ.get("CLIENT_ID", "")
    client_secret = os.environ.get("CLIENT_SECRET", "")
    if transport is None:
        sa_dir = _service_account_dir()
        ca_path = sa_dir / "ca.crt"
        transport = HttpTransport(ca=str(ca_path) if ca_path.exists() else None)
    return TailscaleClient(transport, client_id, client_secret)


def allowlist_path():
    return os.environ.get("SHARE_APPS_PATH", DEFAULT_ALLOWLIST_PATH)


def wait_for_share(kube, name, desired, deadline_seconds=CLI_WAIT_SECONDS, poll_interval=1.0):
    deadline = time.monotonic() + deadline_seconds
    last_status = {}
    while time.monotonic() < deadline:
        share = kube.get_share(name)
        if share:
            last_status = share.get("status") or {}
            if last_status.get("state") == desired:
                return share, None
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(poll_interval, remaining))
    return None, last_status


def build_share_spec(app, recipient, hours, note=None):
    spec = {
        "app": app,
        "recipient": recipient,
        "hours": hours,
        "revoked": False,
    }
    if note is not None and note != "":
        spec["note"] = note
    return spec


def create_share_record(kube, allowlist, spec, name=None):
    """Validate the spec and create its Share CR; returns the share name."""
    validate_share_spec(spec, allowlist)
    name = name or f"share-{secrets.token_hex(4)}"
    manifest = {
        "apiVersion": f"{API_GROUP}/{API_VERSION}",
        "kind": "Share",
        "metadata": {
            "name": name,
            "namespace": runtime_namespace(),
            "labels": {"app": "share-broker"},
        },
        "spec": spec,
    }
    kube.create_share(manifest)
    return name


def active_share_command(kube, share, name, recipient):
    status = share.get("status") or {}
    share_id = status.get("shareId") or derive_share_id(name)
    secret = kube.get_secret(secret_name(share_id))
    if not secret:
        return None
    values = decode_secret(secret)
    return values.get("joinCommand") or join_command(
        values.get("authkey", ""), share_id, recipient
    )


def revoke_share_record(kube, name):
    if not kube.get_share(name):
        return False
    kube.patch_share(name, {"spec": {"revoked": True}})
    return True


def revoke_live_shares(kube):
    shares = kube.list_shares()
    revoked = []
    errors = []
    for share in shares:
        metadata = share.get("metadata") or {}
        spec = share.get("spec") or {}
        status = share.get("status") or {}
        name = metadata.get("name")
        if not name or spec.get("revoked") is True:
            continue
        if status.get("state") in ("Expired", "Revoked"):
            continue
        try:
            kube.patch_share(name, {"spec": {"revoked": True}})
            revoked.append(name)
        except Exception as error:
            errors.append((name, safe_error(error)))
    return revoked, errors


def cmd_create(args):
    allowlist = load_allowlist(allowlist_path())
    spec = build_share_spec(args.app, args.recipient, args.hours, args.note or None)
    try:
        validate_share_spec(spec, allowlist)
    except ValueError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1

    kube = build_kube()
    name = create_share_record(kube, allowlist, spec)
    share, last_status = wait_for_share(kube, name, "Active")
    if share is None:
        state = last_status.get("state", "Pending")
        message = last_status.get("message") or "timed out waiting for the controller"
        print(f"error: share {name} is {state}: {message}", file=sys.stderr)
        return 1
    status = share.get("status") or {}
    command = active_share_command(kube, share, name, args.recipient)
    if command is None:
        print(f"error: share {name} is active but its key Secret is missing", file=sys.stderr)
        return 1
    print(f"Share {name} created for {args.recipient} ({args.app}); expires {status.get('expiresAt')}")
    print(command)
    return 0


def cmd_list(_args):
    kube = build_kube()
    shares = kube.list_shares()
    rows = []
    for share in shares:
        metadata = share.get("metadata") or {}
        spec = share.get("spec") or {}
        status = share.get("status") or {}
        rows.append((
            metadata.get("name", ""),
            spec.get("app", ""),
            spec.get("recipient", ""),
            status.get("state", ""),
            status.get("expiresAt", ""),
        ))
    headers = ("NAME", "APP", "RECIPIENT", "STATE", "EXPIRES")
    widths = [len(h) for h in headers]
    for row in rows:
        for index, value in enumerate(row):
            widths[index] = max(widths[index], len(str(value)))
    print("  ".join(h.ljust(widths[i]) for i, h in enumerate(headers)))
    for row in rows:
        print("  ".join(str(v).ljust(widths[i]) for i, v in enumerate(row)))
    return 0


def cmd_show(args):
    kube = build_kube()
    share = kube.get_share(args.name)
    if not share:
        print(f"error: share {args.name} not found", file=sys.stderr)
        return 1
    metadata = share.get("metadata") or {}
    spec = share.get("spec") or {}
    status = share.get("status") or {}
    fields = [
        ("Name", metadata.get("name", args.name)),
        ("App", spec.get("app", "")),
        ("Recipient", spec.get("recipient", "")),
        ("Hours", spec.get("hours", "")),
        ("State", status.get("state", "")),
        ("ShareId", status.get("shareId", "")),
        ("Hostname", status.get("hostname", "")),
        ("CreatedAt", status.get("createdAt", "")),
        ("ExpiresAt", status.get("expiresAt", "")),
        ("KeyId", status.get("keyId", "")),
        ("DeviceId", status.get("deviceId", "")),
        ("DeviceName", status.get("deviceName", "")),
        ("Revoked", spec.get("revoked", False)),
        ("Note", spec.get("note", "")),
        ("Message", status.get("message", "")),
    ]
    for label, value in fields:
        print(f"{label}: {value}")
    return 0


def cmd_revoke(args):
    kube = build_kube()
    if not revoke_share_record(kube, args.name):
        print(f"error: share {args.name} not found", file=sys.stderr)
        return 1
    share, last_status = wait_for_share(kube, args.name, "Revoked")
    if share is None:
        state = last_status.get("state", "Pending")
        message = last_status.get("message") or "timed out waiting for the controller"
        print(f"error: share {args.name} is {state}: {message}", file=sys.stderr)
        return 1
    print(f"Revoked {args.name}")
    return 0


def cmd_revoke_all(_args):
    kube = build_kube()
    revoked, errors = revoke_live_shares(kube)
    for name in revoked:
        print(f"Revocation requested for {name}")
    for name, message in errors:
        print(f"error: could not revoke {name}: {message}", file=sys.stderr)
    if not revoked and not errors:
        print("No live shares to revoke.")
    return 1 if errors else 0


def cmd_apps(_args):
    allowlist = load_allowlist(allowlist_path())
    headers = ("APP", "GUEST_TAG", "SHARE_TAG", "HOSTNAME")
    rows = [
        (app, entry["guestTag"], entry["shareTag"], entry["hostname"])
        for app, entry in sorted(allowlist.items())
    ]
    widths = [len(h) for h in headers]
    for row in rows:
        for index, value in enumerate(row):
            widths[index] = max(widths[index], len(str(value)))
    print("  ".join(h.ljust(widths[i]) for i, h in enumerate(headers)))
    for row in rows:
        print("  ".join(str(v).ljust(widths[i]) for i, v in enumerate(row)))
    return 0


def _bearer_token(headers):
    value = None
    if headers is not None:
        value = headers.get("Authorization")
        if value is None:
            value = headers.get("authorization")
    if not isinstance(value, str):
        return None
    scheme, _, presented = value.partition(" ")
    if scheme.lower() != "bearer" or not presented:
        return None
    return presented


def _error_status(error):
    if isinstance(error, ValueError):
        return 400
    if isinstance(error, ApiError) and error.status in (400, 404, 409):
        return error.status
    return 500


class ShareApi:
    """Thin JSON API over the same Broker/KubeClient operations as the CLI."""

    def __init__(
        self, broker, allowlist_loader, token,
        wait_seconds=CLI_WAIT_SECONDS, poll_interval=1.0,
    ):
        self.broker = broker
        self.allowlist_loader = allowlist_loader
        self.token = token
        self.wait_seconds = wait_seconds
        self.poll_interval = poll_interval

    def authorized(self, headers):
        if not self.token:
            return False
        presented = _bearer_token(headers)
        if presented is None:
            return False
        return hmac.compare_digest(presented.encode(), self.token.encode())

    def dispatch(self, method, path, headers, body=b""):
        path = path.split("?", 1)[0]
        if path == "/healthz" and method == "GET":
            return 200, {"ok": True}
        if not self.authorized(headers):
            return 401, {"error": "unauthorized"}
        if len(body) > MAX_BODY_BYTES:
            return 413, {"error": "request body too large"}
        if path == "/healthz":
            return 405, {"error": "method not allowed"}
        if path == "/apps":
            if method != "GET":
                return 405, {"error": "method not allowed"}
            return self._apps()
        if path == "/shares":
            if method == "GET":
                return self._list_shares()
            if method == "POST":
                return self._create_share(body)
            return 405, {"error": "method not allowed"}
        if path == "/shares/revoke-all":
            if method != "POST":
                return 405, {"error": "method not allowed"}
            return self._revoke_all()
        match = re.fullmatch(r"/shares/([^/]+)/revoke", path)
        if match:
            if method != "POST":
                return 405, {"error": "method not allowed"}
            return self._revoke(urllib.parse.unquote(match.group(1)))
        return 404, {"error": "not found"}

    def _apps(self):
        try:
            with self.broker.lock:
                allowlist = self.allowlist_loader()
        except Exception as error:
            return _error_status(error), {"error": safe_error(error)}
        return 200, {
            "apps": [
                {"app": app, "hostname": entry["hostname"]}
                for app, entry in sorted(allowlist.items())
            ]
        }

    def _list_shares(self):
        try:
            with self.broker.lock:
                shares = self.broker.kube.list_shares()
        except Exception as error:
            return _error_status(error), {"error": safe_error(error)}
        items = []
        for share in shares:
            metadata = share.get("metadata") or {}
            spec = share.get("spec") or {}
            status = share.get("status") or {}
            items.append({
                "name": metadata.get("name", ""),
                "app": spec.get("app", ""),
                "recipient": spec.get("recipient", ""),
                "state": status.get("state", ""),
                "createdAt": status.get("createdAt", ""),
                "expiresAt": status.get("expiresAt", ""),
                "note": spec.get("note", ""),
            })
        return 200, {"shares": items}

    def _create_share(self, body):
        try:
            data = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return 400, {"error": "invalid JSON body"}
        if not isinstance(data, dict):
            return 400, {"error": "JSON body must be an object"}
        spec = build_share_spec(
            data.get("app"),
            data.get("recipient"),
            data.get("hours"),
            data.get("note") if "note" in data else None,
        )
        try:
            with self.broker.lock:
                allowlist = self.allowlist_loader()
                name = create_share_record(self.broker.kube, allowlist, spec)
        except Exception as error:
            return _error_status(error), {"error": safe_error(error)}
        try:
            share, last_status = wait_for_share(
                self.broker.kube, name, "Active",
                self.wait_seconds, self.poll_interval,
            )
        except Exception as error:
            return _error_status(error), {"error": safe_error(error), "name": name}
        if share is None:
            state = last_status.get("state", "Pending")
            message = last_status.get("message") or "timed out waiting for the controller"
            return 504, {
                "error": f"share {name} is {state}: {message}",
                "name": name,
                "state": state,
            }
        try:
            with self.broker.lock:
                command = active_share_command(
                    self.broker.kube, share, name, spec["recipient"]
                )
        except Exception as error:
            return _error_status(error), {"error": safe_error(error), "name": name}
        if command is None:
            return 500, {
                "error": f"share {name} is active but its key Secret is missing",
                "name": name,
            }
        status = share.get("status") or {}
        return 201, {
            "name": name,
            "app": spec["app"],
            "recipient": spec["recipient"],
            "expiresAt": status.get("expiresAt", ""),
            "hostname": status.get("hostname", ""),
            "joinCommand": command,
        }

    def _revoke(self, name):
        try:
            with self.broker.lock:
                found = revoke_share_record(self.broker.kube, name)
        except Exception as error:
            return _error_status(error), {"error": safe_error(error)}
        if not found:
            return 404, {"error": f"share {name} not found"}
        return 202, {"name": name, "revoked": True}

    def _revoke_all(self):
        try:
            with self.broker.lock:
                revoked, errors = revoke_live_shares(self.broker.kube)
        except Exception as error:
            return _error_status(error), {"error": safe_error(error)}
        if errors:
            name, message = errors[0]
            return 500, {
                "error": f"could not revoke {name}: {message}",
                "revoked": revoked,
            }
        return 200, {"revoked": revoked}


class ShareRequestHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        return

    def _read_body(self):
        length_header = self.headers.get("Content-Length")
        if not length_header:
            return b"", None
        try:
            length = int(length_header)
        except (TypeError, ValueError):
            return b"", (400, {"error": "invalid Content-Length"})
        if length < 0:
            return b"", (400, {"error": "invalid Content-Length"})
        if length > MAX_BODY_BYTES:
            self.close_connection = True
            return b"", (413, {"error": "request body too large"})
        body = self.rfile.read(length)
        if len(body) != length:
            return b"", (400, {"error": "incomplete request body"})
        return body, None

    def _respond(self, status, payload):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            try:
                self.wfile.write(body)
            except BrokenPipeError:
                pass
        log.info("%s %s %d", self.command, self.path.split("?", 1)[0], status)

    def _handle(self, method):
        api = self.server.api
        path = self.path.split("?", 1)[0]
        if not (path == "/healthz" and method == "GET") and not api.authorized(self.headers):
            self._respond(401, {"error": "unauthorized"})
            return
        body, error = self._read_body()
        if error is not None:
            self._respond(*error)
            return
        try:
            status, payload = api.dispatch(method, self.path, self.headers, body)
        except Exception as error:
            log.warning("API request failed: %s", safe_error(error))
            status, payload = 500, {"error": "internal server error"}
        self._respond(status, payload)

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")

    def do_PUT(self):
        self._handle("PUT")

    def do_DELETE(self):
        self._handle("DELETE")

    def do_PATCH(self):
        self._handle("PATCH")

    def do_OPTIONS(self):
        self._handle("OPTIONS")

    def do_HEAD(self):
        self._handle("HEAD")


class ShareHTTPServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def start_api_server(
    broker, allowlist_loader, token, host="0.0.0.0",
    port=DEFAULT_API_PORT, wait_seconds=CLI_WAIT_SECONDS, poll_interval=1.0,
):
    # Always listen, even with an empty token: /healthz must keep the pod
    # Ready so the controller (and therefore expiry) keeps running, while
    # ShareApi.authorized() rejects every other request because the
    # configured token is empty. Fail closed on authorization, not liveness.
    server = ShareHTTPServer((host, port), ShareRequestHandler)
    server.api = ShareApi(
        broker, allowlist_loader, token,
        wait_seconds=wait_seconds, poll_interval=poll_interval,
    )
    thread = threading.Thread(
        target=lambda: server.serve_forever(poll_interval=0.1),
        name="share-api",
        daemon=True,
    )
    thread.start()
    return server


def api_port_from_env():
    raw = os.environ.get("SHARE_API_PORT", str(DEFAULT_API_PORT))
    try:
        port = int(raw)
    except (TypeError, ValueError):
        raise BrokerError("SHARE_API_PORT must be an integer") from None
    if not 0 <= port <= 65535:
        raise BrokerError("SHARE_API_PORT is out of range")
    return port


def start_api_from_env(broker, allowlist_loader):
    token = os.environ.get("SHARE_API_TOKEN", "")
    if not token:
        log.warning(
            "SHARE_API_TOKEN is empty; the share API will reject every request "
            "except /healthz until the Secret share-broker-api is populated"
        )
    return start_api_server(broker, allowlist_loader, token, port=api_port_from_env())


def run_reconcile(loop=False, interval=20.0):
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    kube = build_kube()
    tailscale = build_tailscale()
    allowlist_loader = lambda: load_allowlist(allowlist_path())
    broker = Broker(kube, tailscale, allowlist_loader)
    if not loop:
        broker.reconcile_once()
        return 0
    try:
        server = start_api_from_env(broker, allowlist_loader)
        if server is not None:
            log.info("share API listening on 0.0.0.0:%s", server.server_address[1])
    except (BrokerError, OSError) as error:
        log.warning("share API failed to start: %s", safe_error(error))
    log.info("share broker starting (tick %.0fs)", interval)
    while True:
        try:
            broker.reconcile_once()
        except Exception as error:
            log.warning("reconcile pass failed: %s", safe_error(error))
        time.sleep(interval)


def build_parser():
    parser = argparse.ArgumentParser(prog="share.py", description="Time-boxed tailnet share broker")
    subcommands = parser.add_subparsers(dest="command", required=True)

    reconcile = subcommands.add_parser("reconcile", help="run one reconcile pass")
    reconcile.add_argument("--loop", action="store_true", help="tick continuously")
    reconcile.add_argument("--interval", type=float, default=20.0)
    reconcile.set_defaults(func=lambda args: run_reconcile(args.loop, args.interval))

    serve = subcommands.add_parser("serve", help="run the controller loop")
    serve.add_argument("--interval", type=float, default=20.0)
    serve.set_defaults(func=lambda args: run_reconcile(True, args.interval))

    create = subcommands.add_parser("create", help="create a share")
    create.add_argument("app")
    create.add_argument("--for", dest="recipient", required=True)
    create.add_argument("--hours", type=int, required=True)
    create.add_argument("--note", default="")
    create.set_defaults(func=cmd_create)

    listing = subcommands.add_parser("list", help="list shares")
    listing.set_defaults(func=cmd_list)

    show = subcommands.add_parser("show", help="show one share")
    show.add_argument("name")
    show.set_defaults(func=cmd_show)

    revoke = subcommands.add_parser("revoke", help="revoke one share")
    revoke.add_argument("name")
    revoke.set_defaults(func=cmd_revoke)

    revoke_all = subcommands.add_parser("revoke-all", help="revoke every live share")
    revoke_all.set_defaults(func=cmd_revoke_all)

    apps = subcommands.add_parser("apps", help="list shareable apps")
    apps.set_defaults(func=cmd_apps)
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except BrokerError as error:
        print(f"error: {safe_error(error)}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
