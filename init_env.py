"""Create or complete the ignored local .env. Existing values are never changed."""

import os
import secrets
from pathlib import Path

from dotenv import dotenv_values

KEYS = ("FINOPS_DB_PASSWORD", "FINOPS_WEBHOOK_SECRET")
ENV_FILE = Path(__file__).with_name(".env")


def main(path: Path = ENV_FILE) -> int:
    present = dotenv_values(path) if path.exists() else {}
    missing = [key for key in KEYS if not present.get(key)]
    if not missing:
        print(f"{path.name} already has the required local secrets")
        return 0
    needs_newline = path.exists() and not path.read_bytes().endswith(b"\n")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8", newline="\n") as env:
        if needs_newline and path.stat().st_size:
            env.write("\n")
        for key in missing:
            env.write(f"{key}={secrets.token_hex(32)}\n")
    print(f"Added {', '.join(missing)} to {path.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
