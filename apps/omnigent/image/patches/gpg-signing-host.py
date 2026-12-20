"""Import the agent's GPG signing key inside a managed Omnigent sandbox.

Same idea as the podman ai-development-sandbox's ``agent-container-init.sh``,
adapted to the Kubernetes sandbox launcher: the runner Secret carries the
armored private key straight from the ``gpg signing`` item's **Notes**
(``AI_GPG_KEY``) and the host imports it into ``~/.gnupg`` at startup, then
configures git to sign commits and tags. Nothing is duplicated in the vault and
no identity is hardcoded — commit name/email are derived from the imported key's
UID (and the connected-GitHub attribution, when present, still runs after this
and may override them).

WHAT
    * appends ``configure_host_gpg_signing()`` to
      ``omnigent/git_credential_github.py`` — the module that already owns the
      host's git configuration (best-effort helpers, sandbox-only gate);
    * calls it from ``omnigent/host/connect.py`` just before
      ``configure_host_git()``.

The key payload is popped from ``os.environ`` once read, so harness subprocesses
do not inherit it; the private key still lives in the sandbox user's
``~/.gnupg`` (necessary for signing, same as the podman sandbox).

VERIFY
    Asserts both source anchors, compiles the edited modules, drops stale
    bytecode for them, and re-checks the edits — a green Kaniko build is not
    evidence, so this exits non-zero when anything is missing.
"""

from __future__ import annotations

import pathlib
import py_compile
import sys

SITE = pathlib.Path("/opt/venv/lib/python3.12/site-packages/omnigent")
GIT_MOD = SITE / "git_credential_github.py"
CONNECT_MOD = SITE / "host" / "connect.py"

GPG_FUNC = r'''

def configure_host_gpg_signing() -> None:
    """Import the sandbox's GPG signing key and enable signed commits/tags.

    Sandbox-only, mirroring the other host integrations. The runner Secret may
    carry ``AI_GPG_KEY`` (the ASCII-armored private key, straight from the
    Vaultwarden item's Notes) or its base64 form ``AI_GPG_KEY_B64``. Imports the
    key into ``~/.gnupg``, sets git's ``user.signingkey`` and ``commit.gpgsign``
    / ``tag.gpgsign``, sets commit name/email from the key UID unless the GitHub
    connection overrides later, and removes the bootstrap env var so child
    processes do not inherit the key. Best-effort: never raises (gpg or a key
    may be absent).
    """
    if not _in_sandbox():
        return
    armored = (os.environ.pop("AI_GPG_KEY", "") or "").strip()
    key_b64 = (os.environ.pop("AI_GPG_KEY_B64", "") or "").strip()
    if not armored and not key_b64:
        return
    import re
    import shutil

    if armored:
        raw_key = armored.encode()
    else:
        import base64

        try:
            raw_key = base64.b64decode(key_b64, validate=False)
        except Exception:
            return
    gpg = shutil.which("gpg")
    if not gpg:
        return
    gnupg_home = Path.home() / ".gnupg"
    try:
        gnupg_home.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(gnupg_home, 0o700)
    except OSError:
        return
    env = dict(os.environ)
    env["GNUPGHOME"] = str(gnupg_home)
    try:
        imported = subprocess.run(
            [gpg, "--batch", "--import"],
            input=raw_key,
            env=env,
            check=False,
            capture_output=True,
            timeout=_TIMEOUT_S,
        )
        if imported.returncode != 0:
            return
        listing = subprocess.run(
            [gpg, "--list-secret-keys", "--with-colons"],
            env=env,
            check=False,
            capture_output=True,
            timeout=_TIMEOUT_S,
            text=True,
        )
    except (OSError, subprocess.SubprocessError):
        return
    fingerprint = ""
    uid = ""
    saw_secret = False
    for line in listing.stdout.splitlines():
        fields = line.split(":")
        if fields[0] == "sec":
            saw_secret = True
        elif fields[0] == "fpr" and saw_secret and len(fields) > 9 and not fingerprint:
            fingerprint = fields[9]
        elif fields[0] == "uid" and len(fields) > 9 and not uid:
            uid = fields[9]
    if not fingerprint:
        return
    if uid:
        match = re.match(r"^(?P<name>.*?)\s*<(?P<email>[^>]+)>\s*$", uid)
        if match:
            name = re.sub(r"\s*\([^)]*\)\s*$", "", match.group("name")).strip()
            email = match.group("email").strip()
            if name:
                _git_config("user.name", name)
            if email:
                _git_config("user.email", email)
    _git_config("gpg.program", gpg)
    _git_config("user.signingkey", fingerprint)
    _git_config("commit.gpgsign", "true")
    _git_config("tag.gpgsign", "true")
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        subprocess.run(
            [gpg, "--batch", "--import-ownertrust"],
            input=f"{fingerprint}:6:\n".encode(),
            env=env,
            check=False,
            capture_output=True,
            timeout=_TIMEOUT_S,
        )
'''

CONNECT_OLD = """    from omnigent.git_credential_github import (
        configure_host_gh,
        configure_host_git,
        start_host_gh_refresh,
    )

    configure_host_git(server_url, identity.host_id)"""

CONNECT_FINAL = """    from omnigent.git_credential_github import (
        configure_host_gh,
        configure_host_git,
        configure_host_gpg_signing,
        start_host_gh_refresh,
    )

    configure_host_git(server_url, identity.host_id)
    # Import the sandbox GPG signing key (when the runner Secret carries
    # AI_GPG_KEY), enable signed commits/tags, and set user.name/user.email from
    # the imported key UID AFTER the GitHub attribution above so a signed commit
    # carries the signing key's email rather than the GitHub owner id.
    configure_host_gpg_signing()"""

# Earlier revisions of this patch (present on host images v0.20.0-sub2/sub3),
# which put the GPG call BEFORE configure_host_git — the GitHub owner then
# overwrote user.email with an address that does not match the signing key.
CONNECT_PREV_A = """    from omnigent.git_credential_github import (
        configure_host_gh,
        configure_host_git,
        configure_host_gpg_signing,
        start_host_gh_refresh,
    )

    # Import the sandbox GPG signing key (when the runner Secret carries
    # AI_GPG_KEY_B64) and enable signed commits/tags. Runs before the GitHub
    # attribution below so a connected owner still wins for user.name/email.
    configure_host_gpg_signing()
    configure_host_git(server_url, identity.host_id)"""

CONNECT_PREV_B = """    from omnigent.git_credential_github import (
        configure_host_gh,
        configure_host_git,
        configure_host_gpg_signing,
        start_host_gh_refresh,
    )

    # Import the sandbox GPG signing key (when the runner Secret carries
    # AI_GPG_KEY) and enable signed commits/tags. Runs before the GitHub
    # attribution below so a connected owner still wins for user.name/email.
    configure_host_gpg_signing()
    configure_host_git(server_url, identity.host_id)"""

# v0.26 host/connect.py: GitHub setup is begin_host_github_setup() + finish(),
# not configure_host_git(). Add the import and call the GPG hook right after
# finish_github_setup() so the signing key's UID email still wins.
CONNECT_V026_IMPORT = "    from omnigent.git_credential_github import begin_host_github_setup, start_host_gh_refresh"
CONNECT_V026_IMPORT_FINAL = """    from omnigent.git_credential_github import (
        begin_host_github_setup,
        configure_host_gpg_signing,
        start_host_gh_refresh,
    )"""
CONNECT_V026_CALL_OLD = "    finish_github_setup()\n"
CONNECT_V026_CALL_FINAL = """    finish_github_setup()
    # Import the sandbox GPG signing key (when the runner Secret carries
    # AI_GPG_KEY) and enable signed commits/tags. Runs after the GitHub
    # attribution so a signed commit carries the key's UID email.
    configure_host_gpg_signing()
"""

MAIN_ANCHOR = "\n\ndef main(argv: list[str] | None = None) -> int:\n"
FUNC_MARKER = "def configure_host_gpg_signing() -> None:"
MAIN_MARKER = "def main(argv: list[str] | None = None) -> int:"


def _drop_pycache(module: pathlib.Path) -> None:
    for pyc in module.parent.joinpath("__pycache__").glob(f"{module.stem}.*.pyc"):
        pyc.unlink(missing_ok=True)


def main() -> int:
    git_src = GIT_MOD.read_text()
    connect_src = CONNECT_MOD.read_text()
    # The git module patch: insert on a fresh image, or replace the earlier
    # revision of the function when rebuilding on an already-patched base.
    if FUNC_MARKER in git_src:
        start = git_src.index(FUNC_MARKER)
        end = git_src.index(MAIN_MARKER, start)
        git_src = git_src[:start] + GPG_FUNC.strip("\n") + "\n\n\n" + git_src[end:]
    else:
        if git_src.count(MAIN_ANCHOR) != 1:
            print(f"FATAL: main() anchor not found exactly once in {GIT_MOD}")
            return 1
        git_src = git_src.replace(MAIN_ANCHOR, GPG_FUNC + MAIN_ANCHOR, 1)
    # The connect.py call site: insert on a fresh image, or upgrade either
    # earlier revision (call before configure_host_git) to the final ordering.
    if "configure_host_gpg_signing" not in connect_src:
        if connect_src.count(CONNECT_V026_IMPORT) == 1 and connect_src.count(CONNECT_V026_CALL_OLD) == 1:
            connect_src = connect_src.replace(CONNECT_V026_IMPORT, CONNECT_V026_IMPORT_FINAL, 1)
            connect_src = connect_src.replace(CONNECT_V026_CALL_OLD, CONNECT_V026_CALL_FINAL, 1)
        elif connect_src.count(CONNECT_OLD) == 1:
            connect_src = connect_src.replace(CONNECT_OLD, CONNECT_FINAL, 1)
        else:
            print(f"FATAL: GitHub setup anchor not found exactly once in {CONNECT_MOD}")
            return 1
    elif CONNECT_PREV_B in connect_src:
        connect_src = connect_src.replace(CONNECT_PREV_B, CONNECT_FINAL, 1)
    elif CONNECT_PREV_A in connect_src:
        connect_src = connect_src.replace(CONNECT_PREV_A, CONNECT_FINAL, 1)
    GIT_MOD.write_text(git_src)
    CONNECT_MOD.write_text(connect_src)
    _drop_pycache(GIT_MOD)
    _drop_pycache(CONNECT_MOD)
    for module in (GIT_MOD, CONNECT_MOD):
        py_compile.compile(str(module), doraise=True)
    if FUNC_MARKER not in GIT_MOD.read_text():
        print("FATAL: function missing after patch")
        return 1
    connect_final_src = CONNECT_MOD.read_text()
    call_marker = "    configure_host_gpg_signing()\n"
    if call_marker not in connect_final_src:
        print("FATAL: call site missing after patch")
        return 1
    order_anchor = "configure_host_git(server_url, identity.host_id)"
    if order_anchor not in connect_final_src:
        order_anchor = "finish_github_setup()"
    if order_anchor not in connect_final_src or connect_final_src.index(order_anchor) > connect_final_src.index(
        call_marker
    ):
        print("FATAL: GPG hook must be called AFTER GitHub attribution (key UID email must win)")
        return 1
    print("ok: GPG signing hook installed in host module")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
