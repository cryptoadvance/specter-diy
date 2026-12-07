#!/usr/bin/env bash
# Offline orchestration tests. Docker is mocked; no real firmware is produced.
set -euo pipefail
script="$(cd "$(dirname "$0")/.." && pwd)/build-production-firmware.sh"
repo_root="$(cd "$(dirname "$script")/.." && pwd)"
workflow="$repo_root/.github/workflows/reproducible-build.yml"
grep -Fq 'working-directory: source' "$workflow"
grep -Fq 'release/meta/production-pubkeys.sha256' "$workflow"
if grep -Fq 'source/release/meta/production-pubkeys.sha256' "$workflow"; then
  echo "Summary path must be relative to source/ working directory" >&2
  exit 1
fi
grep -Fq 'bash "$GITHUB_WORKSPACE/trusted/tools/build-production-firmware.sh"' "$workflow"
root="$(mktemp -d)"
trap 'rm -rf "$root"' EXIT
mkdir -p "$root/bin"
cat > "$root/bin/docker" <<'MOCK'
#!/usr/bin/env bash
set -euo pipefail
case "$1" in
  build) exit 0 ;;
  run)
    [[ " $* " == *" --network none "* ]]
    [[ " $* " == *" ./build_firmware.sh main bootloader assemble ownership "* ]]
    case "${BUILD_CASE:-ok}" in
      fail) exit 1 ;;
      missing) exit 0 ;;
    esac
    mkdir -p release
    printf 'initial' > release/initial_firmware.bin
    printf 'upgrade' > release/specter_upgrade.bin
    cp release/specter_upgrade.bin release/specter_upgrade_unsigned.bin
    case "${BUILD_CASE:-ok}" in
      mismatch) echo different > release/specter_upgrade_unsigned.bin ;;
      empty) : > release/initial_firmware.bin ;;
      symlink) rm release/initial_firmware.bin; ln -s specter_upgrade.bin release/initial_firmware.bin ;;
    esac
    ;;
  *) exit 2 ;;
esac
MOCK
chmod +x "$root/bin/docker"
export PATH="$root/bin:$PATH"
fixture() {
  mkdir -p "$root/$1/bootloader/keys/"{production,selfsigned} "$root/$1/release/meta"
  cd "$root/$1"
  git init -q
  git -c user.name=Test -c user.email=test@example.invalid commit --allow-empty -qm fixture
  echo 'public key fixture' > bootloader/keys/production/pubkeys.c
}
reject() {
  if bash "$script"; then echo "Unexpected success: $PWD" >&2; exit 1; fi
}
fixture success
bash "$script"
cmp bootloader/keys/{production,selfsigned}/pubkeys.c
(cd release && sha256sum --check sha256.presign.txt)
test ! -e release/sha256.txt
reject
for case_name in fail missing mismatch empty symlink; do
  fixture "$case_name"
  BUILD_CASE="$case_name" reject
  test ! -e release/sha256.presign.txt
done
fixture stale_log
touch build.log
reject
fixture stale_manifest
touch release/sha256.txt
reject
echo 'Shared unsigned production build contract passed'
