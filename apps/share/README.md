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
  (`python3 /app/share.py serve`, one pass every 20 s). The same pod carries the
  CLI. The script is mounted from the `share-broker-script` ConfigMap; the
  allowlist is mounted at `/etc/share/apps.json`.
- `share-broker-oauth` ExternalSecret mirrors `k3s/share-broker`
  (`CLIENT_ID`/`CLIENT_SECRET`) into `client_id`/`client_secret` using the
  existing `bitwarden-fields` ClusterSecretStore.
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
- Its Client ID and Client Secret stored in Vaultwarden item
  **`k3s/share-broker`** as custom fields `CLIENT_ID` and `CLIENT_SECRET`.
  If ESO cannot see a newly created item, force the bridge to refresh:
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

```bash
python3 -m unittest discover -s apps/share/tests -v
```
