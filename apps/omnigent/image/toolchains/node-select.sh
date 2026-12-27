# Shared resolver for the node/npm/npx wrappers in /usr/local/bin.
#
# The host image carries several Node majors under /opt/node/<major> because
# the repos disagree on what they support: Flock Health pins 22 with
# engine-strict in .npmrc, APME and GoodTip require 24, CareTrack's CI runs 26.
# A wrapper picks the major per invocation:
#
#   1. SANDBOX_NODE_VERSION (e.g. "26" or "24.15.0") if set;
#   2. otherwise the nearest .nvmrc or .node-version walking up from $PWD;
#   3. otherwise DEFAULT_NODE_MAJOR (24).
#
# A version file naming a major that is not installed is ignored rather than
# failing the command, so a stray .nvmrc cannot brick every node call.

node_select_major() {
  if [ -n "${SANDBOX_NODE_VERSION:-}" ]; then
    printf '%s\n' "${SANDBOX_NODE_VERSION%%.*}"
    return 0
  fi

  dir=$PWD
  depth=0
  while [ -n "$dir" ] && [ "$dir" != "/" ] && [ "$depth" -lt 16 ]; do
    for f in .nvmrc .node-version; do
      [ -f "$dir/$f" ] || continue
      raw=$(tr -d ' \t\r\n' < "$dir/$f" 2>/dev/null) || raw=
      case "$raw" in
        v*) raw=${raw#v} ;;
      esac
      maj=$(printf '%s' "$raw" | sed -n 's/^\([0-9][0-9]*\).*/\1/p')
      if [ -n "$maj" ] && [ -x "/opt/node/$maj/bin/node" ]; then
        printf '%s\n' "$maj"
        return 0
      fi
    done
    dir=$(dirname "$dir")
    depth=$((depth + 1))
  done

  printf '%s\n' "${DEFAULT_NODE_MAJOR:-24}"
}
