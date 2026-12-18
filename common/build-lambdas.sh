#!/bin/bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

# Build the provider and exporter Lambda zips. The provider bundles pinned packages, so it runs on a known
# boto3 whatever the Lambda runtime includes (1.43.127 in the python3.12-3.14 base images on 2026-12-16).
# The exporter uses the runtime's boto3. THIRD-PARTY-LICENSES lists what the provider bundles: update it when
# you change the pins.
# Usage: [PYTHON=python3.12] build-lambdas.sh <output-dir>   (Python 3.12 or later: an older pip may not
# resolve packages for --python-version 3.12)
set -euo pipefail
D="$(cd "$(dirname "$0")" && pwd)"; OUT="${1:?output dir}"; mkdir -p "$OUT"; OUT="$(cd "$OUT" && pwd)"
B=$(mktemp -d); trap 'rm -rf "$B"' EXIT
# Resolve for the Lambda runtime (python3.12), not for whichever Python runs this script.
"${PYTHON:-python3}" -m pip install --quiet --target "$B/deps" --python-version 3.12 --only-binary=:all: \
  boto3==1.45.2 botocore==1.45.2 s3transfer==0.19.4 jmespath==1.1.0 python-dateutil==4.0.0 tzdata==2026.6 urllib3==2.8.1
build() { local name=$1 src=$2 deps=${3:-}; local d="$B/$name"; mkdir -p "$d"; [ -z "$deps" ] || cp -R "$deps/." "$d"; cp "$src" "$d/"
  (cd "$d" && rm -f "$OUT/$name.zip" && zip -qr "$OUT/$name.zip" .); echo "$OUT/$name.zip  sha256=$(shasum -a 256 "$OUT/$name.zip" | cut -c1-12)"; }
build continuum-provider "$D/provider/handler.py" "$B/deps"
build continuum-exporter "$D/exporter/continuum_to_securityhub.py"
