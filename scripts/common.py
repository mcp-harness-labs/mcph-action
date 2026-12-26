"""What both steps of the action share. Standard library only."""

from __future__ import annotations

import os


def flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() == "true"


def escape(message: str) -> str:
    """Workflow commands take one line."""
    return message.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def notice(message: str) -> None:
    print(f"::notice::{escape(message)}", flush=True)


def warning(message: str) -> None:
    print(f"::warning::{escape(message)}", flush=True)


def error(message: str) -> None:
    print(f"::error::{escape(message)}", flush=True)


def set_output(name: str, value: object) -> None:
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as stream:
        stream.write(f"{name}={value}\n")
