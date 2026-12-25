"""Build-time patch for the Harness² custom harness (host image only).

Harness² (``harness2-omnigent``, rust-runtime branch) contributes its harness
through the ``omnigent.community.harness`` entry point, so once the wheel is
installed the runner registry (``omnigent.runtime.harnesses``) resolves
``harness2`` dynamically. What it does NOT do is advertise it: the tunnel
hello frame lists the harness kinds the runner can spawn as a hard-coded list
(``runner/transports/ws_tunnel/serve.py``) and the server refuses to route a
managed session to a harness the runner did not advertise.

This patch appends ``"harness2"`` to that list, asserts the runner registry
really resolves the harness module, and drops stale ``.pyc`` files for the
edited module so Python cannot load bytecode from the base image.

The anchors are asserted, so a moved list in an upstream bump fails the build
loudly instead of shipping an image where the harness is installed but never
offered.
"""

from __future__ import annotations

import pathlib
import re
import sys

HELLO_BLOCK = re.compile(
    r"(?m)^(?P<indent>[ \t]*)harnesses=\[\n(?P<body>(?:.*\n)*?)(?P=indent)\],"
)


def main() -> int:
    root = next(pathlib.Path("/opt/venv/lib").glob("python3.*/site-packages/omnigent"))

    serve = root / "runner/transports/ws_tunnel/serve.py"
    text = serve.read_text()
    matches = [
        m for m in HELLO_BLOCK.finditer(text)
        if '"claude-native"' in m.group("body") and '"pi"' in m.group("body")
    ]
    if not matches:
        print("FATAL: hello-frame harnesses list anchor not found in serve.py")
        return 1
    patched = False
    for match in reversed(matches):
        body = match.group("body")
        if '"harness2"' in body:
            continue
        entry_indent = match.group("indent") + "    "
        new_body = body + f'{entry_indent}"harness2",\n'
        text = text[: match.start("body")] + new_body + text[match.end("body"):]
        patched = True
        break
    if patched:
        serve.write_text(text)
    if not any('"harness2"' in m.group("body") for m in HELLO_BLOCK.finditer(serve.read_text())):
        print("FATAL: harness2 not present in hello-frame harnesses list after patch")
        return 1

    # The registry must resolve the community module from the installed wheel.
    from omnigent.harness_plugins import harness_catalog, harness_modules  # noqa: PLC0415

    modules = harness_modules()
    if modules.get("harness2") != "omnigent.community.harness.harness2.app":
        print(f"FATAL: harness2 module not registered: {modules.get('harness2')!r}")
        return 1
    rows = {row["id"] for row in harness_catalog()}
    if "harness2" not in rows:
        print(f"FATAL: harness2 missing from harness_catalog: {sorted(rows)}")
        return 1
    import omnigent.community.harness.harness2.app as h2app  # noqa: PLC0415, F401

    for cache in (root / "runner/transports/ws_tunnel").glob("__pycache__"):
        for pyc in cache.glob("serve.*.pyc"):
            pyc.unlink(missing_ok=True)
    print("patched: harness2 advertised in hello frame; community plugin resolves")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
