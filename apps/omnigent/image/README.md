# Custom Omnigent images — built in-cluster, pinned to an upstream base.

Two images live here, both `FROM` a pinned upstream base with a single,
deliberate change each. Neither forks the source tree: the changes are a
one-line source patch and an upstream-supported npm install, so they track
upstream instead of drifting from it.

## Why they exist

- **`Dockerfile.omnigent-server-opencode`** — the UI picker omits
  `opencode-native` because `harness_labels` in `omnigent/harness_plugins.py`
  has no entry for it. The harness is already in `valid_harnesses()` (27
  entries), so the catalog filter was never the blocker; the missing *label* is.
  Without a row the harness is unselectable, so it can never be tested.

- **`Dockerfile.omnigent-host-opencode`** — the official `omnigent-host` image
  ships claude / codex / pi / kiro-cli / agy and **no opencode binary**, so a
  sandbox that picks opencode-native has nothing to launch. Upstream's own
  `install-harness-cli.sh` row installs it; the Dockerfile just calls it.
  The same image carries two source patches for the **direct OpenCode Go lane**:
  the runner's tunnel hello frame now advertises `opencode-native` (without that
  row the server never offers the harness on a managed sandbox, even though
  `configured_harness_map()` already reports it ready), and the synthesized
  `@ai-sdk/openai-compatible` provider gets `x-opencode-session` /
  `x-opencode-client` headers — OpenCode Go answers `400 MissingSessionID`
  without a stable per-conversation session id. Both patches assert their anchors
  at build time and drop stale bytecode for the two edited modules.

## Building

```
python3 build-in-cluster.py            # both images, :latest tags
python3 build-in-cluster.py --base=... # re-pin the upstream base
```

Kaniko runs in the `registry` namespace and pushes to the in-cluster registry
(`registry.registry.svc:5000`). The build needs no git credential: the context
is inlined, and everything else comes from the pinned base.

## Traps worth knowing before you edit these

- **The server package is an EDITABLE install.** The module resolves to
  `/build/omnigent/harness_plugins.py`, **not** into site-packages, and it is
  plain source — so a `sed` is enough and there is no `.pyc` to invalidate. An
  earlier plan looked for the file under site-packages and concluded the image
  was compiled bytecode. It is not.
- **Assert in the build, and again against the pushed image.** The first build
  of the server image silently skipped its verification `RUN` and still reported
  success; only a probe pod on the pushed tag proved the patch was really there.
  Treat "kaniko finished" as "layers pushed", never as "the change is in".
- **`harness_labels` is keyed by the picker id**, so adding a row is what makes
  a harness selectable. Flipping `valid_harnesses` does nothing for the catalog.
- **A picker row is not a working session.** The runner advertises its own
  harness list in the hello frame (`runner/transports/ws_tunnel/serve.py`) and
  dispatches through its own tables; the row only lets a session be *created*.
  The hello-frame patch above is what closes that gap for `opencode-native`.

## Host toolchains (v0.27.0-sub8+)

The sandbox runs unprivileged (`uid 1000660000`, `sandbox`) and cannot
`apt-get`, `sudo`, or write to `/opt`. Everything below is therefore installed
in the host image at build time, under `/opt`, and surfaced on `PATH` from
`ENV` lines — not in `$HOME`, because the runner mounts an `emptyDir` over
`/home/omnigent` and would shadow it. `toolchains/` holds the wrapper scripts
and the build-time validation script; `build-in-cluster.py` includes that
directory in the Kaniko context.

| Tool | Version | Where |
|---|---|---|
| gcc / g++ / make / pkg-config | Debian trixie (gcc 14.2) | `/usr/bin` |
| headers (libssl-dev, libffi, libpq, libsqlite3, libyaml, zlib, liblzma) | Debian | — |
| uv + uvx | 0.14.0 | `/usr/local/bin` |
| Python (uv-managed) | 3.12.16 and 3.13.18 | `/opt/uv/python` (`UV_PYTHON_INSTALL_DIR`), dir owned by `sandbox` so `uv python install` still works at runtime |
| Rust (rustup) | stable 1.101 + clippy + rustfmt | `RUSTUP_HOME=/opt/rust/rustup`, proxies in `/opt/rust/cargo/bin` on `PATH`; `CARGO_HOME` left unset so the crate cache lands in writable `$HOME` |
| Node.js | 22.24.0, 24.24.0, 26.15.1 | `/opt/node/<major>`, owned by `sandbox` so `npm i -g` works |
| npm / pnpm | npm 12.2.1, pnpm 12.31.0 | installed into each `/opt/node/<major>` |
| OPA | 1.17.1 (sha256 pinned) | `/usr/local/bin/opa` |
| PostgreSQL | 17.12 server + client | `/usr/lib/postgresql/17/bin` on `PATH` |
| jq, xz, zip, unzip, file | Debian | — |

### Node major selection

`/usr/local/bin/node`, `npm` and `npx` are wrappers (`toolchains/node-select.sh`)
rather than one fixed binary, because the repos disagree: Flock Health pins 22
with `engine-strict=true`, APME/GoodTip declare 24, CareTrack CI runs 26. The
wrapper picks per invocation:

1. `SANDBOX_NODE_VERSION` env var (`26` or `24.15.0`), else
2. the nearest `.nvmrc` or `.node-version` walking up from `$PWD`, else
3. `DEFAULT_NODE_MAJOR` (24).

A version file naming a major that is not installed is ignored, not fatal.
`pnpm` resolves the default (24) node; pnpm works on all three majors.

### PostgreSQL for tests

Every kernel-konsulting repo's tests need a database, and CI runs Postgres as a
service container. Here there is no service manager — run one yourself as the
sandbox user (never as root):

```sh
initdb -D /tmp/pgdata -U postgres --auth=trust
pg_ctl -D /tmp/pgdata -l /tmp/pg.log -o "-k /tmp -p 5432 -c listen_addresses=127.0.0.1" start
psql -h 127.0.0.1 -U postgres -c "select 1"
# ... create the role/db a repo's CI expects, e.g. for APME:
#   create role apme login password 'apme' superuser; create database apme_test owner apme;
pg_ctl -D /tmp/pgdata stop -m fast
```

### Deliberately not installed

- **Playwright browsers / `--with-deps`** — `playwright install --with-deps`
  needs root to apt-install browser libs. The browsers and OS libs are not
  baked in; that tox UI env will still fail on `--with-deps`. Plain
  `playwright install chromium` into a writable `PLAYWRIGHT_BROWSERS_PATH` works
  if an env only needs Chromium plus already-present libs.
- **Podman / Docker** — APME's `podman` integration matrix and container build
  envs cannot run rootless in the sandbox; the OPA-local integration path and
  unit tests do not need them.

### Bumping a toolchain

Versions are `ARG`s at the toolchain block of
`Dockerfile.omnigent-host-opencode` (`NODE_VERSIONS`, `NPM_VERSION`,
`PNPM_VERSION`, `OPA_VERSION`/`OPA_SHA256`, `UV_VERSION`, `DEFAULT_NODE_MAJOR`).
Change the ARG, build a new tag (`python3 build-in-cluster.py
v0.27.0-sub<N+1> --image=host`), then pin the tag and the manifest digest in
`apps/omnigent/configmap-server-config.yaml`. The build's last `RUN` runs
`toolchains/validate-host.sh` as the sandbox user and fails the image on any
mismatch (node selection for 22/24/26, a real gcc compile, uv, cargo+clippy,
OPA, postgres, the Node harness CLIs) — but per the trap above, re-verify the
pushed tag in a probe pod before rolling the server at it.

