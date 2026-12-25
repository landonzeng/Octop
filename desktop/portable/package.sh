#!/usr/bin/env bash
# Assemble a relocatable green portable zip for one platform.
#
# Prerequisites:
#   bash desktop/portable/bootstrap-runtime.sh <plat>
#   make build-frontend   # recommended (dashboard inside wheel)
#
# Usage:
#   bash desktop/portable/package.sh                # host platform (online install)
#   bash desktop/portable/package.sh darwin-arm64
#   bash desktop/portable/package.sh windows-amd64 --resume  # 复用同版本完整 staging
#   OCTOP_GREEN_OFFLINE=1 bash desktop/portable/package.sh   # require local wheels
#
# Layout of each zip:
#   Octop-<plat>/
#     runtime/     portable CPython
#     packages/    site-packages (uv --target, relocatable)
#     tools/       Open Computer Use runtime (tools/bin is put on PATH)
#     start.sh / start.bat
#     README.txt
#
# Public filename is Octop-portable-<plat>-<version>.zip (see portable_zip_basename).
# 标准便携包包含 browser 与 charts；Desktop、OCR 和本地
# embedding stay on the Docker :full image, not in this zip.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
# shellcheck source=desktop/portable/_common.sh
source "${REPO_ROOT}/desktop/portable/_common.sh"

TEMPLATES="${REPO_ROOT}/desktop/portable/templates"
require_uv

build_octop_wheel() {
  local wheel_dir="$1"
  mkdir -p "$wheel_dir"
  # Drop previous local octop wheels so we pick the fresh build.
  find "$wheel_dir" -maxdepth 1 -type f -name 'octop-*.whl' -delete 2>/dev/null || true
  if [[ ! -f "${REPO_ROOT}/src/octop/dashboard/index.html" ]]; then
    echo "[package] WARNING: dashboard not built (src/octop/dashboard/index.html missing)." >&2
    echo "  Run: make build-frontend" >&2
  fi
  echo "[package] building octop wheel → ${wheel_dir}" >&2
  uv build --wheel --out-dir "$wheel_dir" "$REPO_ROOT" >&2
  local whl
  whl="$(ls -1 "${wheel_dir}"/octop-*.whl 2>/dev/null | sort | tail -1 || true)"
  if [[ -z "$whl" ]]; then
    echo "[package] failed to build octop-*.whl" >&2
    exit 1
  fi
  # stdout: wheel path only (captured by caller)
  echo "$whl"
}

wheel_cache_usable() {
  local wheel_dir="$1"
  local count
  count="$(find "$wheel_dir" -maxdepth 1 -type f -name '*.whl' 2>/dev/null | wc -l | tr -d ' ')"
  # Need octop + a reasonable set of deps.
  [[ "${count:-0}" -ge 10 ]] &&
    compgen -G "${wheel_dir}/uv-${GREEN_UV_VERSION}-*.whl" >/dev/null
}

# Copy pywin32 DLLs beside portable python.exe so ``import pywintypes`` works.
fix_windows_pywin32() {
  local staging="$1"
  local dll_src="${staging}/packages/pywin32_system32"
  local runtime="${staging}/runtime"
  if [[ ! -d "$dll_src" ]]; then
    echo "[package] pywin32_system32 missing under packages/ — was pywin32 installed?" >&2
    return 1
  fi
  local f
  local copied=0
  for f in "$dll_src"/pywintypes*.dll "$dll_src"/pythoncom*.dll; do
    [[ -f "$f" ]] || continue
    cp -f "$f" "$runtime/"
    copied=$((copied + 1))
  done
  if [[ "$copied" -eq 0 ]]; then
    echo "[package] no pywintypes/pythoncom DLLs found in ${dll_src}" >&2
    return 1
  fi
  echo "[package] copied ${copied} pywin32 DLL(s) → runtime/"
  return 0
}

assemble_one() {
  local plat="$1"
  local runtime="${GREEN_RUNTIMES}/${plat}"
  local wheel_dir="${GREEN_WHEELS}/${plat}"
  local staging="${GREEN_RELEASE}/Octop-${plat}"
  local zip_path="${GREEN_RELEASE}/$(portable_zip_basename "$plat")"
  local pyplat

  if ! pyplat="$(uv_platform "$plat")"; then
    echo "unknown platform: $plat" >&2
    exit 1
  fi

  if [[ ! -d "$runtime" ]]; then
    echo "[package] missing runtime ${runtime}" >&2
    echo "  Run: bash desktop/portable/bootstrap-runtime.sh ${plat}" >&2
    exit 1
  fi

  mkdir -p "$wheel_dir" "$GREEN_RELEASE" "$GREEN_ROOT"
  # 显式续建只复用已完成 staging，版本和归档仍会验证。
  if [[ "${2:-}" != "--resume" ]]; then
  local octop_whl
  octop_whl="$(build_octop_wheel "$wheel_dir")"

  local req_file="${GREEN_ROOT}/requirements-${plat}.txt"
  # 标准便携包包含 browser 和 charts，其余重型依赖留在 Docker full 镜像。
  local export_extra=(--extra browser --extra charts)
  echo "[package] ${plat}: exporting frozen deps → ${req_file}" >&2
  uv export --project "$REPO_ROOT" --frozen --no-dev --no-emit-project --no-hashes \
    "${export_extra[@]}" -o "$req_file" >/dev/null
  # Online --target upgrades need uv to reuse the bundled dependencies. pip
  # ignores installed packages with --target and resolves/downloads them again.
  echo "uv==${GREEN_UV_VERSION}" >> "$req_file"

  # Platform-specific pins / exclusions (see write_green_overrides in _common.sh).
  local override_file=""
  override_file="$(write_green_overrides "$plat" || true)"
  if [[ -n "$override_file" ]]; then
    echo "[package] ${plat}: using overrides → ${override_file}" >&2
    cat "$override_file" >&2 || true
  fi

  echo "[package] ${plat}: staging → ${staging}"
  rm -rf "$staging"
  mkdir -p "${staging}/packages"
  cp -a "$runtime" "${staging}/runtime"

  local common_args=(
    --target "${staging}/packages"
    --python-platform "$pyplat"
    --python-version 3.12
    # Never compile these from sdist. cryptography on Intel macOS links Homebrew
    # OpenSSL. shapely's sdist needs GEOS; 2.2.0 publishes wheels for every
    # portable target, including win_arm64.
    --only-binary cryptography
    --only-binary shapely
  )
  if [[ -n "$override_file" ]]; then
    common_args+=( --overrides "$override_file" )
  fi
  local offline_args=()
  local host
  host="$(host_plat)"
  echo "[package] ${plat}: host=${host} RUNNER_ARCH=${RUNNER_ARCH:-} GREEN_HOST_PLAT=${GREEN_HOST_PLAT:-}" >&2

  # Last-resort correction: packaging windows-arm64 while shell looks amd64, but
  # Actions/toolcache clearly provides ARM64 (matches the failing CI symptom).
  if [[ "$plat" == "windows-arm64" && "$host" == "windows-amd64" ]]; then
    local py_arch=""
    py_arch="$(python_machine_arch 2>/dev/null || true)"
    if [[ "${RUNNER_ARCH:-}" == "ARM64" || "$py_arch" == "arm64" ]]; then
      echo "[package] ${plat}: overriding host windows-amd64 → windows-arm64 (RUNNER_ARCH=${RUNNER_ARCH:-} python=${py_arch:-unknown})" >&2
      host=windows-arm64
    fi
  fi

  # uv pip resolves against the host interpreter. macOS /usr/bin/python3 is
  # often Xcode 3.9, which cannot satisfy octop's requires-python >=3.12.
  if [[ "$plat" == "$host" ]]; then
    local install_python
    install_python="$(runtime_python "${staging}/runtime")"
    if [[ ! -x "$install_python" && ! -f "$install_python" ]]; then
      echo "[package] portable python missing: ${install_python}" >&2
      exit 1
    fi
    echo "[package] ${plat}: resolving with ${install_python}" >&2
    common_args+=( --python "$install_python" )
  else
    uv python install 3.12 >/dev/null
    echo "[package] ${plat}: resolving with uv-managed CPython 3.12" >&2
    common_args+=( --python 3.12 )
  fi

  # Cross-platform: refuse compiling sdists on the host (wrong ABI). Prefer
  # binary wheels only; for Linux use desktop/portable/package-linux-docker.sh.
  if [[ "$plat" != "$host" ]]; then
    common_args+=( --only-binary ":all:" )
    echo "[package] ${plat}: cross-assemble from ${host} (binary wheels only)" >&2
  fi

  if [[ "${OCTOP_GREEN_OFFLINE:-0}" == "1" ]]; then
    if ! wheel_cache_usable "$wheel_dir"; then
      echo "[package] OCTOP_GREEN_OFFLINE=1 but wheels cache incomplete (requires uv==${GREEN_UV_VERSION}): ${wheel_dir}" >&2
      echo "  Run: bash desktop/portable/vendor-wheels.sh ${plat}" >&2
      exit 1
    fi
    echo "[package] ${plat}: offline install from ${wheel_dir}"
    offline_args+=( --no-index --find-links "$wheel_dir" )
  elif wheel_cache_usable "$wheel_dir"; then
    echo "[package] ${plat}: install preferring local wheels (+ PyPI fallback)"
    offline_args+=( --find-links "$wheel_dir" )
  else
    echo "[package] ${plat}: online install from locked requirements"
  fi

  # Install locked deps first, then the local octop wheel without re-resolving deps.
  # bash 3.2 + set -u: empty array expansion is unbound — branch explicitly.
  set +e
  if [[ ${#offline_args[@]} -gt 0 ]]; then
    uv pip install "${common_args[@]}" "${offline_args[@]}" -r "$req_file"
    status=$?
    if [[ $status -eq 0 ]]; then
      uv pip install "${common_args[@]}" "${offline_args[@]}" --no-deps "$octop_whl"
      status=$?
    fi
  else
    uv pip install "${common_args[@]}" -r "$req_file"
    status=$?
    if [[ $status -eq 0 ]]; then
      uv pip install "${common_args[@]}" --no-deps "$octop_whl"
      status=$?
    fi
  fi
  # Windows markers: ensure pywin32 landed (mcp needs pywintypes).
  if [[ $status -eq 0 && "$plat" == windows-* ]]; then
    if [[ ! -d "${staging}/packages/pywin32_system32" ]]; then
      echo "[package] ${plat}: pywin32 missing — installing explicitly" >&2
      if [[ ${#offline_args[@]} -gt 0 ]]; then
        uv pip install "${common_args[@]}" "${offline_args[@]}" pywin32
      else
        uv pip install "${common_args[@]}" pywin32
      fi
      status=$?
    fi
  fi
  set -e
  if [[ $status -ne 0 ]]; then
    echo "[package] install failed for ${plat} (exit ${status})" >&2
    if [[ "$plat" != "$host" && "$plat" == linux-* ]]; then
      echo "  Tip: build Linux zips in Docker:" >&2
      echo "    bash desktop/portable/package-linux-docker.sh ${plat}" >&2
    elif [[ "$plat" != "$host" && "$plat" == windows-* ]]; then
      echo "  Tip: build Windows zips on a Windows host (or CI):" >&2
      echo "    make -f desktop/portable/Makefile green GREEN_PLAT=${plat}" >&2
    fi
    exit "$status"
  fi

  cp "${TEMPLATES}/start.sh" "${staging}/start.sh"
  cp "${TEMPLATES}/start.bat" "${staging}/start.bat"
  cp "${TEMPLATES}/launch.py" "${staging}/launch.py"
  cp "${TEMPLATES}/README.txt" "${staging}/README.txt"
  chmod +x "${staging}/start.sh"

  # Open Computer Use runtime (pinned upstream release, SHA-256 checked) under
  # tools/; launch.py puts tools/bin on PATH for the computer-use connector/skill.
  "$(runtime_python "${staging}/runtime")" \
    "${REPO_ROOT}/desktop/portable/bundle_open_computer_use.py" \
    "$plat" "$staging" "${GREEN_CACHE}/ocu"

  # Windows: pywin32 DLLs must be findable next to python.exe (or on PATH).
  # --target installs leave them under packages/pywin32_system32 only.
  if [[ "$plat" == windows-* ]]; then
    fix_windows_pywin32 "$staging" || {
      echo "[package] WARNING: pywin32 DLL fix failed — Windows runtime may miss pywintypes" >&2
    }
  fi

  # Drop discovery documents, debug symbols, and third-party tests before the
  # zip. The desktop installer copies this same tree (Windows copies the zip).
  local prune_py
  prune_py="$(runtime_python "${staging}/runtime")"
  echo "[package] ${plat}: pruning site-packages"
  "$prune_py" "${REPO_ROOT}/desktop/portable/prune_packages.py" "${staging}/packages"

  # macOS: reject Homebrew-linked native extensions before zipping.
  verify_no_homebrew_dylibs "${staging}/packages" "$plat"

  {
    echo "platform=${plat}"
    echo "python=${PBS_PY}"
    echo "pbs_tag=${PBS_TAG}"
    echo "octop_version=$(octop_version)"
  } > "${staging}/VERSION.txt"

  fi
  if [[ ! -f "${staging}/VERSION.txt" ]] ||
    ! grep -Fxq "octop_version=$(octop_version)" "${staging}/VERSION.txt" ||
    ! grep -Fxq "platform=${plat}" "${staging}/VERSION.txt"; then
    echo "[package] staging missing or version/platform mismatch" >&2
    exit 1
  fi
  echo "[package] ${plat}: zipping → ${zip_path}"
  local zip_name archive_py
  zip_name="$(basename "$zip_path")"
  # 使用宿主便携运行时的绝对路径，切换目录后仍可执行（兼容交叉打包）。
  archive_py="$(runtime_python "$(cd "${GREEN_RUNTIMES}/$(host_plat)" && pwd)")"
  (
    cd "$GREEN_RELEASE"
    partial_zip="${zip_name%.zip}.partial.zip"
    # 任何失败都只清理临时包，已有正式包在 CRC 校验成功前保持不变。
    trap 'rm -f "$partial_zip"' EXIT
    rm -f "$partial_zip"
    if command -v zip >/dev/null 2>&1 && zip -qry "$partial_zip" "Octop-${plat}"; then
      :
    else
      echo "[package] zip unavailable or failed; falling back to Python zipfile" >&2
      rm -f "$partial_zip"
      "$archive_py" - "$partial_zip" "Octop-${plat}" <<'PY'
import os
import shutil
import stat
import sys
import zipfile
from pathlib import Path


# 逐项归档并保存 Unix 权限、符号链接和空目录；绝不遍历链接目标。
def add_entry(archive, path):
    metadata = path.lstat()
    mode = metadata.st_mode
    name = path.as_posix()
    if stat.S_ISDIR(mode):
        name += '/'
    if stat.S_ISLNK(mode):
        info = zipfile.ZipInfo(name)
    else:
        info = zipfile.ZipInfo.from_file(path, name, strict_timestamps=False)
    info.create_system = 3
    info.external_attr = mode << 16
    info.compress_type = zipfile.ZIP_DEFLATED
    if stat.S_ISLNK(mode):
        archive.writestr(info, os.fsencode(os.readlink(path)))
    elif stat.S_ISDIR(mode):
        info.external_attr |= 0x10
        archive.writestr(info, b'')
        for child in path.iterdir():
            add_entry(archive, child)
    else:
        with path.open('rb') as source, archive.open(info, 'w', force_zip64=True) as target:
            shutil.copyfileobj(source, target)


with zipfile.ZipFile(sys.argv[1], 'w', compression=zipfile.ZIP_DEFLATED) as archive:
    add_entry(archive, Path(sys.argv[2]))
PY
    fi
    "$archive_py" - "$partial_zip" <<'PY'
import sys
import zipfile

with zipfile.ZipFile(sys.argv[1]) as archive:
    bad_file = archive.testzip()
    if bad_file is not None:
        raise RuntimeError(f'ZIP CRC check failed: {bad_file}')
print('[package] ZIP CRC check OK')
PY
    mv -f "$partial_zip" "$zip_name"
  )
  echo "[package] wrote ${zip_path}"
}

main() {
  local plat="${1:-}"
  local resume="${2:-}"
  if [[ "$plat" == "--resume" ]]; then
    plat=""
    resume="--resume"
  fi
  if [[ -n "$resume" && "$resume" != "--resume" ]] || [[ $# -gt 2 ]]; then
    echo "usage: package.sh [platform] [--resume]" >&2
    exit 1
  fi
  if [[ -z "$plat" ]]; then
    plat="$(host_plat)"
  fi
  if ! is_known_plat "$plat"; then
    echo "unknown platform: $plat (known: ${ALL_PLATS[*]})" >&2
    exit 1
  fi
  assemble_one "$plat" "$resume"
}

main "$@"
