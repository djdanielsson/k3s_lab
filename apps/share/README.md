# Share broker — time-boxed, single-app tailnet access

A **Share** gives one external person access to one tailnet-only app for a fixed
number of hours. The broker mints a single-use Tailscale auth key tagged
`tag:guest-<app>`, stores the key and join command in a Secret, and later
expires/deletes the guest device and key. Tailnet ACL grants limit that guest
tag to one app's share hostname on TCP 443.

## Model

- `Share` CRD (`share.danielsson.us.com/v1alpha1`, namespaced in `share`):
  spec `app`, `recipient`, `hours` (1–72), `note`, `revoked`; status `state`
  (`Pending|Active|Expired|Revoked|Failed`), `shareId`, `hostname`,
  `createdAt`, `expiresAt`, `keyId`, `deviceId`, `deviceName`, `message`.
  Printer columns show app, recipient, state, expiresAt.
- `share-apps` ConfigMap in `share` is the allowlist: each app maps to its
  `guestTag`, `shareTag`, and share `hostname`. The controller refuses any app
  that is not in this ConfigMap.
- Four share Ingresses live in `apps/share/ingresses/`. Each is named
  `share-<app>` in namespace `<app>`, uses `ingressClassName: tailscale`,
  carries `tailscale.com/tags: "tag:k3s,tag:share-<app>"`, and is hidden from
  Homepage (`gethomepage.dev/enabled: "false"`):
  - `caretrack` → Service `web:80`, `share-caretrack.tail7f3c08.ts.net`
  - `flock-health` → Service `flock-health:80`, `share-flock-health.tail7f3c08.ts.net`
  - `churchprayer` → Service `churchprayer:80`, `share-churchprayer.tail7f3c08.ts.net`
  - `onechurchui` → Service `onechurchui:80`, `share-onechurchui.tail7f3c08.ts.net`
- `share-broker` Deployment runs the stdlib-only controller
  (`python3 /app/share.py serve`, one pass every 20 s) and its HTTP API on
  port 8080. The same pod carries the CLI. The script is mounted from the
  `share-broker-script` ConfigMap; the allowlist is mounted at
  `/etc/share/apps.json`.
- `share-broker` Service (`ClusterIP`, port 80 → `8080`) exposes the API only
  inside the cluster at `share-broker.share.svc.cluster.local`. It is
  ClusterIP-only and must never get an Ingress or Tailscale Funnel.
- `share-broker-oauth` ExternalSecret mirrors `k3s/share-broker`
  (`CLIENT_ID`/`CLIENT_SECRET`) into `client_id`/`client_secret` using the
  existing `bitwarden-fields` ClusterSecretStore. `share-broker-api`
  ExternalSecret mirrors `API_TOKEN` from the same item into Secret
  `share-broker-api` key `token`, wired to the `SHARE_API_TOKEN` env var.
- RBAC is namespace-local: `shares` + `shares/status` and `secrets`
  get/list/create/delete in `share` only. No Kubernetes client library is used;
  the broker talks to the in-cluster API with the ServiceAccount token via
  `urllib`.

The auth key is single-use, preauthorized, and **non-ephemeral** (an ephemeral
device disappears on disconnect while the single-use key is already spent,
locking the guest out mid-window). Its expiry is `hours * 3600 + 600` seconds.
The key string is returned once, stored in Secret `share-<shareId>` under
`authkey` and `joinCommand`, and never logged or written to status.

## Done by hand in the Tailscale console / Vaultwarden

Already applied out of band and **not** managed by this directory:

- Tailnet policy: `autogroup:member -> *:*`, `tag:k3s -> *:*`, and for each
  allowlisted app a grant `tag:guest-<app> -> tag:share-<app>` with
  `ip: ["443"]`; `tagOwners` has `tag:share-<app>: ["tag:k3s"]` and
  `tag:guest-<app>: ["autogroup:admin"]`. The operator proxy tag is `tag:k3s`.
- A Tailscale OAuth client named **`share-broker`** with the four guest tags
  (`tag:guest-caretrack`, `tag:guest-flock-health`,
  `tag:guest-churchprayer`, `tag:guest-onechurchui`) and scopes
  **Devices: Core (write)** + **Auth Keys (write)**.
- Its Client ID, Client Secret, and the HTTP API bearer token stored in
  Vaultwarden item **`k3s/share-broker`** as custom fields `CLIENT_ID`,
  `CLIENT_SECRET`, and `API_TOKEN`.
  If ESO cannot see a newly created item or field, force the bridge to refresh:
  `curl -X POST http://bitwarden-cli.external-secrets.svc.cluster.local:8087/sync`.

## CLI

Run in-cluster against the broker pod (same ServiceAccount, same namespace):

```bash
kubectl -n share exec deploy/share-broker -- python3 /app/share.py apps
kubectl -n share exec deploy/share-broker -- python3 /app/share.py create caretrack --for alice --hours 8 --note "tax review"
kubectl -n share exec deploy/share-broker -- python3 /app/share.py list
kubectl -n share exec deploy/share-broker -- python3 /app/share.py show share-1a2b3c4d
kubectl -n share exec deploy/share-broker -- python3 /app/share.py revoke share-1a2b3c4d
kubectl -n share exec deploy/share-broker -- python3 /app/share.py revoke-all
```

`create` writes the Share and waits (bounded, ~60 s) for the controller to mint
the key, then prints the expiry time and the join command once:

```text
Share share-1a2b3c4d created for alice (caretrack); expires 2026-12-23T18:00:00Z
tailscale up --auth-key=<authkey> --hostname=share-1a2b3c4d-alice
```

The guest runs that command on their device, joins the tailnet as the tagged
guest device, and can reach only
`https://share-caretrack.tail7f3c08.ts.net` on TCP 443. `show` and `list` never
print the auth key.

## HTTP API

The broker's `serve` mode also runs a stdlib HTTP API (background thread in
the same pod, same ServiceAccount) at:

```text
http://share-broker.share.svc.cluster.local
```

The Service is **ClusterIP-only**; never add an Ingress or Tailscale Funnel to
it. It listens on container port 8080 (`SHARE_API_PORT=8080`); the Service
maps port 80 → 8080.

Every endpoint except `GET /healthz` requires the header:

```text
Authorization: Bearer <token>
```

The token is the Vaultwarden item `k3s/share-broker` custom field `API_TOKEN`.
The `share-broker-api` ExternalSecret (store `bitwarden-fields`) syncs it into
Secret `share-broker-api` in namespace `share` under key `token`; the
Deployment wires that key into `SHARE_API_TOKEN`. If the token env var is
unset/empty the server still listens and `/healthz` stays 200 (so the pod's
probes pass and the controller keeps expiring shares), but `authorized()`
rejects every other request with 401. Authorization fails closed; liveness
and expiry do not depend on it. Tokens and auth keys are never logged or
returned by list endpoints.

**Client rule (Hermes / future UI):** read the token from Secret
`share-broker-api` key `token` in the cluster and use it only in the
`Authorization` header. Never print, echo, or log the token.

Log in from inside the cluster (or port-forward the Service) and keep the
token in a shell variable without echoing it:

```bash
kubectl -n share get secret share-broker-api -o jsonpath='{.data.token}' | base64 -d > /tmp/share-api-token
TOKEN="$(cat /tmp/share-api-token)"
API=http://share-broker.share.svc.cluster.local
```

### `GET /healthz` (no auth)

```bash
curl -sS "$API/healthz"
# {"ok": true}
```

### `GET /apps`

```bash
curl -sS -H "Authorization: Bearer $TOKEN" "$API/apps"
# {"apps":[{"app":"caretrack","hostname":"share-caretrack.tail7f3c08.ts.net"}, ...]}
```

### `GET /shares`

```bash
curl -sS -H "Authorization: Bearer $TOKEN" "$API/shares"
# {"shares":[{"name":"share-1a2b3c4d","app":"caretrack","recipient":"alice",
#   "state":"Active","createdAt":"...","expiresAt":"...","note":"..."}]}
```

List responses never include auth keys or join commands.

### `POST /shares`

Body: `{"app":"...","recipient":"...","hours":1..72,"note":"..."}` (`note` is
optional). Waits (bounded, ~60 s, same as the CLI) for state `Active`, then
returns `201`:

```bash
curl -sS -X POST -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"app":"caretrack","recipient":"alice","hours":8,"note":"tax review"}' \
  "$API/shares"
# {"name":"share-1a2b3c4d","app":"caretrack","recipient":"alice",
#  "expiresAt":"2026-12-23T18:00:00Z",
#  "hostname":"share-caretrack.tail7f3c08.ts.net",
#  "joinCommand":"tailscale up --auth-key=... --hostname=..."}
```

This is the only response that contains the join command (it contains the
single-use auth key). Save it for the guest and do not log it. Errors: `400`
invalid input (app not allowlisted, bad hours, bad JSON), `404`/`409`/`500` as
appropriate, and `504` on controller wait timeout with the new share `name` in
the body so the caller can revoke it.

### `POST /shares/<name>/revoke`

Marks `spec.revoked: true` and returns `202` immediately; Tailscale cleanup
happens on the next reconcile pass.

```bash
curl -sS -X POST -H "Authorization: Bearer $TOKEN" \
  "$API/shares/share-1a2b3c4d/revoke"
# {"name":"share-1a2b3c4d","revoked":true}
```

`404` if no such Share exists.

### `POST /shares/revoke-all`

```bash
curl -sS -X POST -H "Authorization: Bearer $TOKEN" "$API/shares/revoke-all"
# {"revoked":["share-1a2b3c4d","share-5e6f7a8b"]}
```

Marks every live Share revoked and returns their names. Unknown paths return
`404`; wrong methods return `405`; request bodies are capped at 64 KiB.

## Expiry, revocation, and sweep

- On first reconcile the controller records `shareId`, `hostname`, `createdAt`,
  `expiresAt` (`createdAt + hours`), and the expected `deviceName`.
- When `now >= expiresAt` or `spec.revoked` becomes true, the controller lists
  devices, matches the guest device (guest tag **and** recorded hostname, with
  the recorded `deviceId` as fallback), calls expire then delete on it, deletes
  the auth key, deletes Secret `share-<shareId>`, and sets state `Expired` or
  `Revoked`. Only devices carrying that app's guest tag are ever matched.
- Any failed Tailscale/Kubernetes call sets state `Failed` with a short message
  and is retried on later passes. A `Failed` share that is past expiry (or
  revoked) is still retried for cleanup.
- The sweep safety net runs every pass: for each guest tag in the allowlist, a
  device carrying that tag that cannot be attributed to a live share (by
  recorded `deviceId`/`deviceName`, or hostname prefix `share-<shareId>`) is
  expired and deleted. Devices without an allowlisted guest tag are never
  touched. This removes guests who joined with a different hostname.

## Adding a new shareable app

1. Add an entry to `share-apps` in `apps/share/configmap.yaml` with its
   `guestTag`, `shareTag`, and `hostname`.
2. Add `apps/share/ingresses/share-<app>.yaml` and list it in
   `apps/share/kustomization.yaml`. Use `share-<app>` in namespace `<app>`,
   `ingressClassName: tailscale`, tags
   `tailscale.com/tags: "tag:k3s,tag:share-<app>"`,
   `gethomepage.dev/enabled: "false"`, and TLS host
   `share-<app>.tail7f3c08.ts.net` pointing at the app's Service.
3. In the Tailscale ACL, add `tag:share-<app>: ["tag:k3s"]` and
   `tag:guest-<app>: ["autogroup:admin"]` to `tagOwners`, plus a grant
   `tag:guest-<app> -> tag:share-<app>` with `ip: ["443"]`.
4. Add `tag:guest-<app>` to the `share-broker` OAuth client's tags in the
   Tailscale console.

No controller code change is needed; the allowlist is reloaded each pass.

## Tests

Pure stdlib tests with stubbed Kubernetes/Tailscale clients (no cluster access):

```bash
python3 -m unittest discover -s apps/share/tests -v
```
