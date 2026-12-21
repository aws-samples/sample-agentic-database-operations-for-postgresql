#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""`deployment/configure.py --schema` describes every deployment setting as JSON.

It prints one entry per setting, keyed by name, with its type (and choices or bounds),
default, whether it is required and a one-line description. It needs no deploy.config
and makes no AWS call, so a tool can read it from a fresh checkout. The schema must cover
exactly the keys deploy.config.example documents, so a setting added to one and not the
other fails here.

Hermetic: runs with a stub `aws` first on PATH that records any call, and a CONFIG_FILE
that does not exist.

    python3 tests/test_configure_schema.py      (from the repository root)
"""
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent

passed = failed = 0


def check(cond, msg):
    global passed, failed
    if cond:
        passed += 1
        print(f"  ok   {msg}")
    else:
        failed += 1
        print(f"  FAIL {msg}")


example_keys = [m.group(1) for m in (
    re.match(r"^\s*([A-Z_][A-Z0-9_]*)\s*=", line)
    for line in (REPO / "deploy.config.example").read_text(encoding="utf-8").splitlines()) if m]

with tempfile.TemporaryDirectory() as tmp:
    tmp = Path(tmp)
    marker = tmp / "aws-called"
    stub = tmp / "bin" / "aws"
    stub.parent.mkdir()
    stub.write_text(f"#!/bin/sh\necho \"$@\" >> '{marker}'\nexit 1\n")
    stub.chmod(0o755)
    config = tmp / "deploy.schema-test.config"
    env = {k: v for k, v in os.environ.items() if not k.startswith("AWS_")}
    env.update(PATH=f"{stub.parent}{os.pathsep}{env.get('PATH', '')}", CONFIG_FILE=str(config),
               AWS_CONFIG_FILE=os.devnull, AWS_SHARED_CREDENTIALS_FILE=os.devnull)
    proc = subprocess.run([sys.executable, str(REPO / "deployment/configure.py"), "--schema"],
                          cwd=tmp, env=env, capture_output=True, text=True, timeout=60)
    aws_called = marker.exists()
    config_written = config.exists()

print("══ configure.py --schema runs without a config file or AWS ══")
check(proc.returncode == 0, f"exits 0 (got {proc.returncode}; stderr: {proc.stderr.strip()[-300:]!r})")
check(not aws_called, "makes no aws call")
check(not config_written, "creates no deploy config")
try:
    schema = json.loads(proc.stdout)
except ValueError as exc:
    schema = None
    check(False, f"stdout is JSON ({exc})")
else:
    check(isinstance(schema, dict) and schema, "stdout is one non-empty JSON object")

if isinstance(schema, dict):
    print("")
    print("══ it covers deploy.config.example ══")
    check(len(example_keys) == len(set(example_keys)) and example_keys,
          f"deploy.config.example lists {len(example_keys)} distinct keys")
    missing = [k for k in example_keys if k not in schema]
    extra = [k for k in schema if k not in example_keys]
    check(not missing, f"every example key is in the schema (missing: {missing})")
    check(not extra, f"every schema key is in the example (extra: {extra})")

    print("")
    print("══ every entry is complete ══")
    types = {"string", "email", "region", "bool", "enum", "number", "integer", "cidr", "port_range"}
    for key, entry in schema.items():
        problems = []
        if entry.get("name") != key:
            problems.append("name")
        if entry.get("type") not in types:
            problems.append(f"type {entry.get('type')!r}")
        if not isinstance(entry.get("default"), str):
            problems.append("default")
        if not isinstance(entry.get("required"), bool):
            problems.append("required")
        if not (isinstance(entry.get("description"), str) and entry["description"].strip()):
            problems.append("description")
        if entry.get("type") in ("bool", "enum"):
            choices = entry.get("choices") or []
            if not choices or (entry.get("default") and entry["default"] not in choices):
                problems.append(f"choices {choices} / default {entry.get('default')!r}")
        if entry.get("type") in ("number", "integer") and not (
                entry.get("minimum") <= float(entry["default"]) <= entry.get("maximum")):
            problems.append("default outside its bounds")
        check(not problems, f"{key}: {entry.get('type')}, default {entry.get('default')!r}"
                            + (f" — bad {', '.join(problems)}" if problems else ""))

    required = sorted(k for k, e in schema.items() if e.get("required"))
    check(required == sorted(["RESOURCE_PREFIX", "AWS_REGION", "STACK_NAME", "ARTIFACTS_BUCKET",
                              "INITIAL_ADMIN_EMAIL"]),
          f"the required settings are the five --verify checks ({required})")
    check(schema.get("AUDIT_VAULT", {}).get("live") is True
          and schema.get("AUDIT_RETENTION_DAYS", {}).get("live") is False,
          "live marks the settings read back from the stack")
    check(schema.get("ENABLE_WEB_SEARCH", {}).get("regions") == ["ap-northeast-1", "eu-west-1", "us-east-1"],
          "a Region-limited feature names its Regions")

print("")
print(f"pass={passed} fail={failed}")
sys.exit(1 if failed else 0)
