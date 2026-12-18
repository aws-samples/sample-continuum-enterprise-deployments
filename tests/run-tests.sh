#!/bin/bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

# Unit tests (pytest with botocore Stubber; no AWS calls) and template lint (cfn-lint).
# Needs Python 3.12 or later: PYTHON=python3.12 tests/run-tests.sh
set -euo pipefail
cd "$(dirname "$0")/.."
[ -x .venv/bin/python ] || "${PYTHON:-python3}" -m venv .venv
.venv/bin/pip install --quiet -r tests/requirements.txt
.venv/bin/python -m pytest -q tests/unit
# The exporter runs on the Lambda runtime's boto3, so also test it against the first boto3 with Continuum.
[ -d .venv/boto3-1.43.118 ] || .venv/bin/pip install --quiet --target .venv/boto3-1.43.118 boto3==1.43.118 botocore==1.43.118
PYTHONPATH=.venv/boto3-1.43.118 .venv/bin/python -m pytest -q tests/unit/test_exporter.py
.venv/bin/cfn-lint common/*.yaml path-a-standalone/*.yaml path-b-organizations/*.yaml
echo "unit tests (also exporter on boto3 1.43.118) and cfn-lint passed"
