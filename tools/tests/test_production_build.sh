#!/usr/bin/env bash
# Offline orchestration tests. Docker is mocked; no real firmware is produced.
set -euo pipefail
script="$(cd "$(dirname "$0")/.." && pwd)/build-production-firmware.sh"
repo_root="$(cd "$(dirname "$script")/.." && pwd)"
workflow="$repo_root/.github/workflows/reproducible-build.yml"
contract="$repo_root/.github/workflows/production-build-contract.yml"
grep -Fq 'working-directory: source' "$workflow"
grep -Fq 'bash "$GITHUB_WORKSPACE/trusted/tools/build-production-firmware.sh" --prepare' "$workflow"
grep -Fq 'release/meta/production-pubkeys.sha256' "$workflow"
if grep -Fq 'source/release/meta/production-pubkeys.sha256' "$workflow"; then
  echo "Summary path must be relative to source/ working directory" >&2
  exit 1
fi
grep -Fq 'bash "$GITHUB_WORKSPACE/trusted/tools/build-production-firmware.sh"' "$workflow"
grep -Fq -- '--network none' "$workflow"
grep -Fq -- '-v "$PWD:/app:ro"' "$workflow"
grep -Fq 'run: bash -n tools/build-production-firmware.sh' "$contract"
grep -Fq 'run: bash -n tools/tests/test_production_build.sh' "$contract"
grep -Fq 'name: Verify pre-sign artifacts after metadata write' "$workflow"
grep -Fq 'sha256sum --check sha256.presign.txt' "$workflow"
prepare_line="$(grep -nF 'build-production-firmware.sh" --prepare' "$workflow" | head -1 | cut -d: -f1)"
ancestry_line="$(grep -nF 'name: Refuse unreviewed refs' "$workflow" | cut -d: -f1)"
metadata_line="$(grep -nF 'name: Record exact build inputs' "$workflow" | cut -d: -f1)"
[[ -n "$ancestry_line" && -n "$prepare_line" && -n "$metadata_line" && "$ancestry_line" -lt "$prepare_line" && "$prepare_line" -lt "$metadata_line" ]]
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
      unexpected-output) printf 'unexpected\n' > release/unexpected.bin ;;
      release-symlink) rm -rf release; ln -s missing-release release ;;
      mutate-key) printf 'changed key\n' > bootloader/keys/production/pubkeys.c ;;
      mutate-metadata)
        printf 'replacement key metadata\n' > release/meta/production-keys.txt
        ;;
      mutate-source-commit)
        printf '0000000000000000000000000000000000000000\n' > release/meta/source-commit.txt
        ;;
      mutate-submodules)
        printf 'unrecorded submodule state\n' > release/meta/submodules.txt
        ;;
      build-log-symlink)
        rm -f build.log
        ln -s bootloader/keys/production/pubkeys.c build.log
        ;;
    esac
    printf 'mock build output\n'
    ;;
  *) exit 2 ;;
esac
MOCK
chmod +x "$root/bin/docker"
export PATH="$root/bin:$PATH"
fixture() {
  mkdir -p "$root/$1/bootloader/keys/"{production,selfsigned}
  cd "$root/$1"
  git init -q
  git -c user.name=Test -c user.email=test@example.invalid commit --allow-empty -qm fixture
  echo 'public key fixture' > bootloader/keys/production/pubkeys.c
}
prepare_metadata() {
  bash "$script" --prepare
  git rev-parse HEAD > release/meta/source-commit.txt
  git submodule status --recursive > release/meta/submodules.txt
  sha256sum bootloader/keys/production/pubkeys.c > release/meta/production-pubkeys.sha256
  printf 'fixture keys\n' > release/meta/production-keys.txt
}
reject() {
  if bash "$script"; then echo "Unexpected success: $PWD" >&2; exit 1; fi
}
reject_prepare() {
  if bash "$script" --prepare; then echo "Unexpected prepare success: $PWD" >&2; exit 1; fi
}
fixture preexisting_release
mkdir -p release/meta
touch release/meta/stale.txt
reject_prepare
fixture preexisting_release_symlink
ln -s missing-target release
reject_prepare
fixture preexisting_log
touch build.log
reject_prepare
fixture success
prepare_metadata
bash "$script"
cmp bootloader/keys/{production,selfsigned}/pubkeys.c
(cd release && sha256sum --check sha256.presign.txt)
test ! -e release/sha256.txt
reject
for case_name in fail missing mismatch empty symlink unexpected-output release-symlink mutate-key mutate-metadata mutate-source-commit mutate-submodules build-log-symlink; do
  fixture "$case_name"
  prepare_metadata
  BUILD_CASE="$case_name" reject
  test ! -e release/sha256.presign.txt
done
fixture stale_log
prepare_metadata
touch build.log
reject
fixture stale_manifest
prepare_metadata
touch release/sha256.txt
reject
fixture stale_metadata
prepare_metadata
touch release/meta/unexpected.txt
reject
fixture metadata_symlink
prepare_metadata
ln -s ../specter_upgrade.bin release/meta/signing-message.txt
reject
echo 'Shared unsigned production build contract passed'
