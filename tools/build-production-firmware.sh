#!/usr/bin/env bash
# Called from the reviewed workflow checkout, with cwd at the exact source.
# Each invocation builds independently; no cache or artifact from PR CI is used.
set -euo pipefail
test "$(pwd -P)" = "$(git rev-parse --show-toplevel)"

# Prepare a new output tree before any workflow step writes metadata into it.
# Refuse even a dangling symlink so output redirections cannot follow it.
if [[ "$#" -eq 1 && "$1" == "--prepare" ]]; then
  if [[ -e release || -L release ]]; then
    echo "Unexpected preexisting release output" >&2
    exit 1
  fi
  if [[ -e build.log || -L build.log ]]; then
    echo "Unexpected preexisting build log" >&2
    exit 1
  fi
  mkdir -p release/meta
  exit 0
fi

test "$#" -eq 0

metadata_files=(
  source-commit.txt
  submodules.txt
  production-pubkeys.sha256
  production-keys.txt
)

validate_metadata_files() {
  local path name
  local -a entries
  if [[ ! -d release || -L release || ! -d release/meta || -L release/meta ]]; then
    echo "Release output directories are missing or unsafe" >&2
    return 1
  fi

  mapfile -d '' entries < <(find release/meta -mindepth 1 -maxdepth 1 -print0)
  for path in "${entries[@]}"; do
    if [[ ! -f "$path" || -L "$path" ]]; then
      echo "Unexpected non-regular metadata entry: $path" >&2
      return 1
    fi
    name="${path##*/}"
    case "$name" in
      source-commit.txt|submodules.txt|production-pubkeys.sha256|production-keys.txt) ;;
      *)
        echo "Unexpected preexisting metadata: $path" >&2
        return 1
        ;;
    esac
  done

  for name in "${metadata_files[@]}"; do
    if [[ ! -f "release/meta/$name" || -L "release/meta/$name" ]]; then
      echo "Missing or unsafe build metadata: release/meta/$name" >&2
      return 1
    fi
  done
}

validate_build_inputs() {
  local current_commit recorded_commit current_submodules recorded_submodules
  local current_pubkeys recorded_pubkeys
  current_commit="$(git rev-parse HEAD)"
  recorded_commit="$(cat release/meta/source-commit.txt)"
  if [[ "$current_commit" != "$recorded_commit" ]]; then
    echo "Source commit changed during the production build" >&2
    return 1
  fi

  current_submodules="$(git submodule status --recursive)"
  recorded_submodules="$(cat release/meta/submodules.txt)"
  if grep -Eq '^[-+U]' <<< "$current_submodules" || [[ "$current_submodules" != "$recorded_submodules" ]]; then
    echo "Submodule revisions changed during the production build" >&2
    return 1
  fi

  current_pubkeys="$(sha256sum bootloader/keys/production/pubkeys.c)"
  recorded_pubkeys="$(cat release/meta/production-pubkeys.sha256)"
  if [[ "$current_pubkeys" != "$recorded_pubkeys" ]]; then
    echo "Production public keys changed during the production build" >&2
    return 1
  fi
}

assert_release_root() {
  local mode="$1"
  local unexpected
  if [[ ! -d release || -L release ]]; then
    echo "Release output directory is missing or unsafe" >&2
    return 1
  fi
  case "$mode" in
    metadata-only)
      unexpected="$(find release -mindepth 1 -maxdepth 1 ! -name meta -print -quit)"
      ;;
    build-output)
      unexpected="$(find release -mindepth 1 -maxdepth 1 \
        ! -name meta \
        ! -name initial_firmware.bin \
        ! -name specter_upgrade.bin \
        ! -name specter_upgrade_unsigned.bin \
        -print -quit)"
      ;;
    *)
      echo "Unknown release validation mode: $mode" >&2
      return 1
      ;;
  esac
  if [[ -n "$unexpected" ]]; then
    echo "Unexpected preexisting release output: $unexpected" >&2
    return 1
  fi
}

if [[ -e build.log || -L build.log ]]; then
  echo "Unexpected preexisting build log" >&2
  exit 1
fi

assert_release_root metadata-only
validate_metadata_files
validate_build_inputs
metadata_paths=()
for name in "${metadata_files[@]}"; do
  metadata_paths+=("release/meta/$name")
done
metadata_snapshot="$(sha256sum "${metadata_paths[@]}")"

cp bootloader/keys/production/pubkeys.c bootloader/keys/selfsigned/pubkeys.c
docker build --platform linux/amd64 -t specter-reproducible .

build_log="$(mktemp)"
trap 'rm -f -- "$build_log"' EXIT
docker_status=0
docker run --rm --platform linux/amd64 \
  --network none \
  -v "$PWD:/app" \
  -e HOST_UID="$(id -u)" -e HOST_GID="$(id -g)" \
  specter-reproducible ./build_firmware.sh main bootloader assemble ownership \
  | tee "$build_log" || docker_status=$?

if [[ -e build.log || -L build.log ]]; then
  echo "Build container created an unexpected build log" >&2
  exit 1
fi
cp -- "$build_log" build.log
if [[ "$docker_status" -ne 0 ]]; then
  exit "$docker_status"
fi

assert_release_root build-output
validate_metadata_files
validate_build_inputs
if [[ "$(sha256sum "${metadata_paths[@]}")" != "$metadata_snapshot" ]]; then
  echo "Build metadata changed during the production build" >&2
  exit 1
fi
[[ -f build.log && ! -L build.log && -s build.log ]]

for artifact in initial_firmware.bin specter_upgrade.bin specter_upgrade_unsigned.bin; do
  [[ -f "release/$artifact" && ! -L "release/$artifact" && -s "release/$artifact" ]]
done

if [[ -e release/sha256.presign.txt || -L release/sha256.presign.txt ]]; then
  echo "Unexpected preexisting pre-sign manifest" >&2
  exit 1
fi

cmp release/specter_upgrade.bin release/specter_upgrade_unsigned.bin
(
  cd release
  sha256sum initial_firmware.bin specter_upgrade.bin specter_upgrade_unsigned.bin > sha256.presign.txt
  sha256sum --check sha256.presign.txt
)
[[ -f release/sha256.presign.txt && ! -L release/sha256.presign.txt && -s release/sha256.presign.txt ]]
