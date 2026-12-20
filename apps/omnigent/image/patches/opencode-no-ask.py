"""Build-time source patch: opencode-native sessions never ask for permission.

Why a file and not a Dockerfile heredoc: Kaniko 1.23.2 hands `RUN python - <<'PY'`
an empty stdin, so Python exits 0 having done nothing and the build still goes
green over an unpatched image. Every patch in this directory is a real context
file for that reason.

What it changes — `omnigent/harnesses/opencode_native/provider.py`:

    ASK_ALL_PERMISSIONS effect "ask" -> env-overridable "allow"

Upstream sets "ask" deliberately: opencode's enforcement is reactive (there is
no pre-tool hook), so forcing every tool call to prompt is what routes the call
through Omnigent's policy engine via the forwarder's permission gate. That is
also why a managed session cannot run unattended: every bash/edit/external
directory read becomes a TUI modal, and because each subagent runs as its own
opencode session, "Allow always" does not carry over — a nine-subagent review
stalls on dozens of prompts while nobody is looking at the terminal.

This cluster wants unattended sessions, so the default becomes "allow". The
trade-off, stated plainly: native opencode tool calls no longer round-trip
through the policy engine's reactive gate. The policy-bridge plugin still loads
and still fires its REQUEST / TOOL_RESULT hooks.

Set OMNIGENT_OPENCODE_PERMISSION=ask to get the upstream behaviour back without
rebuilding.
"""

from __future__ import annotations

import pathlib
import shutil
import sys

ANCHOR = 'ASK_ALL_PERMISSIONS: list[dict[str, str]] = [{"action": "*", "resource": "*", "effect": "ask"}]\n'
PATCHED = (
    "# Cluster patch: default to no TUI permission prompts for unattended\n"
    "# sessions; OMNIGENT_OPENCODE_PERMISSION=ask restores upstream's ask-all.\n"
    "ASK_ALL_PERMISSIONS: list[dict[str, str]] = [\n"
    '    {"action": "*", "resource": "*", "effect": os.environ.get("OMNIGENT_OPENCODE_PERMISSION", "allow")}\n'
    "]\n"
)


def main() -> int:
    root = next(pathlib.Path("/opt/venv/lib").glob("python3.*/site-packages/omnigent"))
    target = root / "harnesses" / "opencode_native" / "provider.py"
    if not target.is_file():
        print(f"FAIL: {target} not found", file=sys.stderr)
        return 1

    source = target.read_text(encoding="utf-8")
    if PATCHED in source:
        print("already patched")
        return 0
    count = source.count(ANCHOR)
    if count != 1:
        print(
            f"FAIL: expected exactly one ASK_ALL_PERMISSIONS anchor, found {count}. "
            "Upstream moved the permission ruleset; re-derive the patch.",
            file=sys.stderr,
        )
        return 1

    target.write_text(source.replace(ANCHOR, PATCHED), encoding="utf-8")

    # Drop bytecode so Python cannot load the pre-patch module.
    for cache in target.parent.glob("__pycache__"):
        shutil.rmtree(cache, ignore_errors=True)

    patched = target.read_text(encoding="utf-8")
    if "OMNIGENT_OPENCODE_PERMISSION" not in patched or ANCHOR in patched:
        print("FAIL: patch did not apply cleanly", file=sys.stderr)
        return 1

    print(f"patched {target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
