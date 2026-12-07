#!/usr/bin/env bash
# Called from the reviewed workflow checkout, with cwd at the exact source.
# Each invocation builds independently; no cache or artifact from PR CI is used.
set -euo pipefail
test "$#" -eq 0
test "$(pwd -P)" = "$(git rev-parse --show-toplevel)"
# The caller records metadata before invoking this script. Only metadata may
# exist in release/; never accept preexisting binaries or manifests.
if [[ -e release || -L release ]]; then
  [[ -d release && ! -L release ]]
  if [[ -n "$(find release -mindepth 1 -maxdepth 1 ! -name meta -print -quit)" ]]; then
    echo "Unexpected preexisting release output" >&2
    exit 1
  fi
  [[ ! -L release/meta ]]
fi
if [[ -e build.log || -L build.log ]]; then
  echo "Unexpected preexisting build log" >&2
  exit 1
fi
submodules="$(git submodule status --recursive)"
if grep -Eq '^[-+U]' <<< "$submodules"; then
  echo "Submodule checkout is not at the recorded revision" >&2
  exit 1
fi
cp bootloader/keys/production/pubkeys.c bootloader/keys/selfsigned/pubkeys.c
docker build --platform linux/amd64 -t specter-reproducible .
docker run --rm --platform linux/amd64 \
  --network none \
  -v "$PWD:/app" \
  -e HOST_UID="$(id -u)" -e HOST_GID="$(id -g)" \
  specter-reproducible ./build_firmware.sh main bootloader assemble ownership \
  | tee build.log
for artifact in initial_firmware.bin specter_upgrade.bin specter_upgrade_unsigned.bin; do
  [[ -f "release/$artifact" && ! -L "release/$artifact" && -s "release/$artifact" ]]
done
cmp release/specter_upgrade.bin release/specter_upgrade_unsigned.bin
(
  cd release
  sha256sum initial_firmware.bin specter_upgrade.bin specter_upgrade_unsigned.bin > sha256.presign.txt
  sha256sum --check sha256.presign.txt
)
