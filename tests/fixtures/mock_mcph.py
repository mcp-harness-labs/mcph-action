#!/usr/bin/env python3
"""Stands in for mcph: answers each command with fixed output and logs how it was called."""

import json
import os
import pathlib
import sys

args = sys.argv[1:]
if args == ["--version"]:
    print("mcph 1.2.2")
    sys.exit(0)
command = args[2:]  # after -c CONFIG
if log := os.environ.get("MOCK_LOG"):
    with open(log, "a") as stream:
        stream.write(json.dumps({"args": command, "env": sorted(os.environ)}) + "\n")

TARGET, TOOL = "a" * 64, "b" * 64
redact = "--redact" in command
scenario = json.loads(os.environ.get("MOCK_SCENARIO", "{}"))


def emit(data, names, code=0):
    if redact:
        pathlib.Path(command[command.index("--local-lookup") + 1]).write_text(json.dumps(names))
        print(json.dumps(data))
    else:
        print("local report")
    sys.exit(code)


if command[:2] == ["doctor", "run"]:
    if scenario.get("doctor_broken"):
        print("Error: bad config", file=sys.stderr)
        sys.exit(2)
    servers = [{"target_id": TARGET} for _ in range(scenario.get("servers", 1))]
    emit({"servers": servers}, {"target": {TARGET: "orders"}}, scenario.get("doctor_exit", 0))
if command[:2] == ["server", "inspect"]:
    emit({"target_id": TARGET}, {"tool": {TOOL: "get_order"}})
if command[:2] == ["trace", "check"]:
    if "--format" not in command:
        sys.exit(0)
    diagnostic = {"category": "schema", "message": "call: arguments do not match schema: 'secret-value' is not one of []", "seq": 6}
    entry = {"path": command[2], "valid": False, "diagnostics": [diagnostic]}
    print(json.dumps({"files_checked": 1, "passed": 0, "failed": 1, "results": [entry]}))
    sys.exit(1)
if command[:2] == ["eval", "run"]:
    pathlib.Path(command[command.index("--report") + 1]).write_text("{}")
    print("the agent answered something private")
    sys.exit(0)
if command[:3] == ["eval", "report", "print"]:
    emit({"outcomes": []}, {})
if command[:2] == ["eval", "estimate"]:
    if scenario.get("suites"):
        emit({"cells": [{}]}, {})
    print("Error: no suites", file=sys.stderr)
    sys.exit(2)
sys.exit(f"unexpected command: {command}")
