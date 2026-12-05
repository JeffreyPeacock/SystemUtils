#!/usr/bin/env bash
# Scan every Video tree into the database.
source "$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/fm-common.sh"

fm_require_video_dirs
fm_require_min_size
fm_run --min-size "$FM_MIN_SIZE" scan "$FM_VIDEO_DIRS"
