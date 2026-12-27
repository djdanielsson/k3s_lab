#!/bin/sh
# Build-time validation for the host image toolchains, run as the sandbox user.
# $1 is a scratch dir containing pin22/.nvmrc and pin26/.node-version.
# Any mismatch fails the image build instead of the first session.
set -eu

tmp=${1:?scratch dir required}

echo "default node: $(node --version)  npm: $(npm --version)  pnpm: $(pnpm --version)"
case "$(node --version)" in
  v24.*) ;;
  *) echo "default node is not 24" >&2; exit 1 ;;
esac

cd "$tmp/pin22"
echo "pin22 node: $(node --version)"
case "$(node --version)" in
  v22.*) ;;
  *) echo ".nvmrc 22 not honoured" >&2; exit 1 ;;
esac

cd "$tmp/pin26"
echo "pin26 node: $(node --version)"
case "$(node --version)" in
  v26.*) ;;
  *) echo ".node-version 26 not honoured" >&2; exit 1 ;;
esac

cd "$tmp"
echo "unpinned node: $(node --version)"
echo "SANDBOX_NODE_VERSION=26 -> $(SANDBOX_NODE_VERSION=26 node --version)"
case "$(SANDBOX_NODE_VERSION=26 node --version)" in
  v26.*) ;;
  *) echo "SANDBOX_NODE_VERSION override ignored" >&2; exit 1 ;;
esac

echo "npm 12.2.1: $(npm --version)"

gcc --version | head -1
printf '#include <stdio.h>\nint main(void){puts("gcc ok");return 0;}\n' > hello.c
gcc -O2 -o hello hello.c
./hello

uv --version
uv python list --only-installed | head -5

cargo --version
rustc --version
cargo clippy --version
cargo fmt --version

opa version | head -1

postgres --version
initdb --version | head -1

codex --version | head -1
pi --version | head -1

echo "host toolchain validation OK"
