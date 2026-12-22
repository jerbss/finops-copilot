"""Create or complete the ignored local .env. Existing values are never changed."""

import argparse
import os
import re
import secrets
from pathlib import Path

from dotenv import dotenv_values

KEYS = ("FINOPS_DB_PASSWORD", "FINOPS_WEBHOOK_SECRET")
ENV_FILE = Path(__file__).with_name(".env")
OPERATOR = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,38}")


def main(path: Path = ENV_FILE, operator: str | None = None) -> int:
    present = dotenv_values(path) if path.exists() else {}
    additions = {key: secrets.token_hex(32) for key in KEYS if not present.get(key)}
    if operator and not present.get("FINOPS_OPERATORS"):
        if not OPERATOR.fullmatch(operator):
            raise SystemExit("Invalid operator name")
        additions["FINOPS_OPERATORS"] = operator
    if not additions:
        print(f"{path.name} already has the required local settings")
        return 0
    needs_newline = path.exists() and not path.read_bytes().endswith(b"\n")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8", newline="\n") as env:
        if needs_newline and path.stat().st_size:
            env.write("\n")
        for key, value in additions.items():
            env.write(f"{key}={value}\n")
    print(f"Added {', '.join(additions)} to {path.name}")
    return 0


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--operator", help="Allow this name to requeue failed events")
    raise SystemExit(main(operator=cli.parse_args().operator))
