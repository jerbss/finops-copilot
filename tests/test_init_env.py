from pathlib import Path

from dotenv import dotenv_values

import init_env


def test_completes_env_without_overwriting_existing_values(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    env.write_text("FINOPS_DB_PASSWORD=keep-this-volume-password\n", encoding="utf-8")
    assert init_env.main(env) == 0
    values = dotenv_values(env)
    assert values["FINOPS_DB_PASSWORD"] == "keep-this-volume-password"
    assert len(values["FINOPS_WEBHOOK_SECRET"] or "") == 64
    before = env.read_text(encoding="utf-8")
    assert init_env.main(env) == 0
    assert env.read_text(encoding="utf-8") == before


def test_creates_every_secret_when_env_is_missing(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    assert init_env.main(env) == 0
    assert set(dotenv_values(env)) == set(init_env.KEYS)


def test_operator_is_added_once(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    assert init_env.main(env, operator="jerbss") == 0
    assert init_env.main(env, operator="someone-else") == 0
    assert dotenv_values(env)["FINOPS_OPERATORS"] == "jerbss"
