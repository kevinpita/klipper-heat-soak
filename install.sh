#!/usr/bin/env bash
set -euo pipefail

KLIPPER_PATH="${KLIPPER_PATH:-$HOME/klipper}"
PLUGIN_PATH="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if [[ -d "${KLIPPER_PATH}/klippy/plugins" ]]; then
    EXTRAS_REL="klippy/plugins/heat_soak.py"
elif [[ -d "${KLIPPER_PATH}/klippy/extras" ]]; then
    EXTRAS_REL="klippy/extras/heat_soak.py"
else
    echo "Klipper extras directory not found under: ${KLIPPER_PATH}" >&2
    exit 1
fi

LINK_PATH="${KLIPPER_PATH}/${EXTRAS_REL}"
EXCLUDE_FILE="${KLIPPER_PATH}/.git/info/exclude"

ln -sfn "${PLUGIN_PATH}/heat_soak.py" "${LINK_PATH}"
echo "Linked ${LINK_PATH} -> ${PLUGIN_PATH}/heat_soak.py"

if [[ -f "${EXCLUDE_FILE}" ]] && ! grep -Fxq "${EXTRAS_REL}" "${EXCLUDE_FILE}"; then
    echo "${EXTRAS_REL}" >> "${EXCLUDE_FILE}"
    echo "Added ${EXTRAS_REL} to ${EXCLUDE_FILE}"
fi
