#!/bin/bash
# SPDX-FileCopyrightText: 2026 kirijin <avel.ronin@gmail.com>
# SPDX-License-Identifier: AGPL-3.0-or-later
set -e

# Guarantee a writable temp directory
mkdir -p /workspace/tmp
export TMPDIR=/workspace/tmp
export TEMP=/workspace/tmp
export TMP=/workspace/tmp

mkdir -p /data/Inbox /data/Research /data/Inbox_Failed

case "${1:-}" in
  watcher) exec python /usr/local/bin/watcher.py ;;
  convert) shift; exec python /usr/local/bin/convert_pdf.py "$@" ;;
  *) exec "$@" ;;
esac
