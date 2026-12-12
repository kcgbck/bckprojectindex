#!/usr/bin/env bash
set -euo pipefail

if [[ -z "${RCLONE_CONFIG_DATA:-}" ]]; then
  echo '{"state":"AUTH_REQUIRED","last_error":"RCLONE_CONFIG_MISSING"}'
  exit 1
fi

umask 077
work="$(mktemp -d "$RUNNER_TEMP/law-drive.XXXXXXXX")"
archive=rclone-v1.76.1-linux-amd64.zip
trap 'find "$work" -maxdepth 1 -type f -delete; rmdir -- "$work"' EXIT
printf '%s\n' "$RCLONE_CONFIG_DATA" > "$work/rclone.conf"
unset RCLONE_CONFIG_DATA
curl --fail --silent --show-error --proto '=https' --tlsv1.2 --retry 2 --max-time 90 \
  "https://downloads.rclone.org/v1.76.1/$archive" -o "$work/$archive"
(
  cd "$work"
  printf '76e009a1d5d9325eeec3f9e0f6140c48f7b06a8cc66cec4d8ce8f1024ffa6c31  %s\n' "$archive" | sha256sum --check --status
  unzip -p "$archive" rclone-v1.76.1-linux-amd64/rclone > rclone
  chmod 0700 rclone
)
PATH="$work:$PATH" python3 -B law_drive_sync.py "$@" --rclone-config "$work/rclone.conf"
