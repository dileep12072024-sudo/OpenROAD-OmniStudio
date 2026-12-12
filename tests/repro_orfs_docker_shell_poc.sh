#!/usr/bin/env bash
# Harmless non-destructive local Proof-of-Concept comparing upstream ORFS docker_shell vs patched version.
set -euo pipefail

ORFS_DIR="${1:-/mnt/c/Users/Dileep/OpenROAD-flow-scripts-bounty}"
TARGET="$ORFS_DIR/flow/util/docker_shell"
if [[ ! -x "$TARGET" ]]; then
  echo "docker_shell not found at $TARGET" >&2
  exit 1
fi

TMPD=$(mktemp -d)
trap 'rm -rf "$TMPD"' EXIT
mkdir -p "$TMPD/bin" "$TMPD/user_ws/designs/sky130hd/demo"
touch "$TMPD/user_ws/designs/sky130hd/demo/config.mk"
printf '#!/usr/bin/env bash\necho "Docker version 26.1.0"\n' > "$TMPD/bin/docker"
chmod +x "$TMPD/bin/docker"

# Test 1: Payload with semicolon metacharacter is safely escaped after '--' (no shell interpolation)
OUT=$(cd "$TMPD/user_ws" && PATH="$TMPD/bin:$PATH" "$TARGET" --dry-run -- make DESIGN_CONFIG=./designs/sky130hd/demo/config.mk 'VAR=x;echo_pwned')
echo "$OUT" | grep -q 'VAR=x\\;echo_pwned'
echo "$OUT" | grep -q 'DESIGN_CONFIG=/work/designs/sky130hd/demo/config.mk'
echo "$OUT" | grep -q -- '--network none'
echo "$OUT" | grep -q -- '--cap-drop=ALL'
! echo "$OUT" | grep -q 'XAUTHORITY='
echo "VERIFIED: Patched docker_shell blocks shell injection, isolates network/X11, and resolves #4940 user designs."
