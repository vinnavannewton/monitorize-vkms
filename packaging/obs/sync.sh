#!/usr/bin/env bash
# Synchronize prepared Monitorize VKMS DKMS sources to Open Build Service (OBS)
# or promote a verified staging package to stable.
#
# Usage:
#   ./packaging/obs/sync.sh --dry-run
#   ./packaging/obs/sync.sh --project home:USER:monitorize:testing [--working-tree]
#   ./packaging/obs/sync.sh --project home:USER:monitorize:testing --promote home:USER:monitorize

set -euo pipefail

readonly SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
readonly PROJECT_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"
readonly OBS_API="${OBS_API:-https://api.opensuse.org}"
readonly PKG_NAME="monitorize-vkms"

OBS_PROJECT=""
PROMOTE_TO=""
DRY_RUN=0
WORKING_TREE=0
SELECTED_TARGET="all"
COMMIT_MSG=""

usage() {
    cat <<'USAGE'
Usage: ./packaging/obs/sync.sh [OPTIONS]

Options:
  --project OBS_PROJECT   Target OBS project (e.g. home:vinnavan:monitorize:testing).
  --promote STABLE_PRJ    Promote verified package from --project to STABLE_PRJ via `osc copypac`.
  --target TARGET         Single target (arch, rpm, deb) or 'all' (default: all).
  --working-tree          Archive current working tree instead of HEAD (for pre-commit :testing builds).
  --message MSG           Custom OBS commit message.
  --dry-run               Prepare and validate sources locally without OBS credentials.
  -h, --help              Show this help message.
USAGE
}

while (( $# )); do
    case "$1" in
        --project) OBS_PROJECT="$2"; shift 2 ;;
        --promote) PROMOTE_TO="$2"; shift 2 ;;
        --target) SELECTED_TARGET="$2"; shift 2 ;;
        --working-tree) WORKING_TREE=1; shift ;;
        --message) COMMIT_MSG="$2"; shift 2 ;;
        --dry-run) DRY_RUN=1; shift ;;
        -h|--help) usage; exit 0 ;;
        *) echo "Unknown option: $1" >&2; usage >&2; exit 2 ;;
    esac
done

version="$(tr -d '[:space:]' < "${PROJECT_ROOT}/VERSION")"
commit="$(git -C "${PROJECT_ROOT}" rev-parse --short HEAD 2>/dev/null || echo unknown)"
COMMIT_MSG="${COMMIT_MSG:-Sync ${PKG_NAME} ${version} (${commit})}"

if (( DRY_RUN )); then
    echo "[dry-run] Running OBS source preparation and validation..."
    "${SCRIPT_DIR}/validate.sh"
    echo "[dry-run] Would sync ${PKG_NAME} ${version} (${commit}) to ${OBS_PROJECT:-<OBS_PROJECT>} (target=${SELECTED_TARGET})"
    if [[ -n "${PROMOTE_TO}" ]]; then
        echo "[dry-run] Would promote ${OBS_PROJECT:-<STAGING>}/${PKG_NAME} -> ${PROMOTE_TO}/${PKG_NAME}"
    fi
    exit 0
fi

[[ -n "${OBS_PROJECT}" ]] || { echo "Error: --project is required unless --dry-run is set." >&2; exit 2; }

if [[ -z "${PROMOTE_TO}" && "${SELECTED_TARGET}" != "all" ]]; then
    echo "Error: live OBS sync requires --target all because all 7 targets share one unified OBS package (${PKG_NAME})." >&2
    echo "Use --dry-run or packaging/obs/prepare.sh --target ${SELECTED_TARGET} for single-target inspection." >&2
    exit 2
fi

command -v osc >/dev/null 2>&1 || { echo "Error: 'osc' CLI is required." >&2; exit 1; }

if [[ -n "${PROMOTE_TO}" ]]; then
    echo "Promoting ${OBS_PROJECT}/${PKG_NAME} -> ${PROMOTE_TO}/${PKG_NAME}..."
    osc -A "${OBS_API}" copypac "${OBS_PROJECT}" "${PKG_NAME}" "${PROMOTE_TO}" "${PKG_NAME}"
    echo "Promotion complete. Current stable status:"
    osc -A "${OBS_API}" results "${PROMOTE_TO}" "${PKG_NAME}" || true
    exit 0
fi

work_dir="$(mktemp -d)"
trap 'rm -rf "${work_dir}"' EXIT

prep_args=(--output-dir "${work_dir}/prepared" --target "${SELECTED_TARGET}")
if (( WORKING_TREE )); then
    prep_args+=(--working-tree)
fi
"${SCRIPT_DIR}/prepare.sh" "${prep_args[@]}"

echo "Checking out ${OBS_PROJECT}/${PKG_NAME}..."
osc -A "${OBS_API}" checkout "${OBS_PROJECT}" "${PKG_NAME}" -o "${work_dir}/obs-wc"

find "${work_dir}/obs-wc" -maxdepth 1 -type f -not -name '.*' -delete
cp -a "${work_dir}/prepared/${PKG_NAME}/." "${work_dir}/obs-wc/"

cd "${work_dir}/obs-wc"
osc -A "${OBS_API}" addremove
osc -A "${OBS_API}" status
osc -A "${OBS_API}" commit -m "${COMMIT_MSG}"

echo "=== OBS Build Status (${OBS_PROJECT}/${PKG_NAME}) ==="
osc -A "${OBS_API}" results "${OBS_PROJECT}" "${PKG_NAME}" || true
