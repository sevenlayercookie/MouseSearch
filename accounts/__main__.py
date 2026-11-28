"""Account recovery from the command line, for when nobody can sign in.

    python -m accounts list
    python -m accounts reset-password <username>        # prompts for the new password
    python -m accounts create-admin <username>
    python -m accounts disable-auth                     # turn sign-in off in config.json

In Docker: ``docker exec -it mousesearch python -m accounts reset-password admin``.
Restart MouseSearch after ``disable-auth``. Uses DATA_PATH like the app (default ./data).
"""
from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
from pathlib import Path

from . import store
from .permissions import ROLE_ADMIN


def _data_path() -> Path:
    return Path(os.getenv("DATA_PATH", "./data")).resolve()


def _read_password(args) -> str:
    if args.password_stdin:
        return sys.stdin.readline().rstrip("\n")
    first = getpass.getpass("New password: ")
    if first != getpass.getpass("Repeat it: "):
        raise SystemExit("The passwords don't match.")
    return first


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m accounts", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list", help="List accounts")
    for name in ("reset-password", "create-admin"):
        cmd = sub.add_parser(name)
        cmd.add_argument("username")
        cmd.add_argument("--password-stdin", action="store_true", help="Read the password from stdin")
    sub.add_parser("disable-auth", help="Turn sign-in off (restart MouseSearch afterwards)")
    args = parser.parse_args(argv)

    data_path = _data_path()
    if args.command == "disable-auth":
        config_file = data_path / "config.json"
        config = json.loads(config_file.read_text()) if config_file.exists() else {}
        config["AUTH_ENABLED"] = False
        config_file.write_text(json.dumps(config, indent=4))
        print(f"Sign-in turned off in {config_file}. Restart MouseSearch.")
        if str(os.getenv("AUTH_ENABLED", "")).strip().lower() in {"1", "true", "yes", "on"}:
            print("Note: config.json now overrides the AUTH_ENABLED environment variable.")
        return 0

    store.configure(data_path / "users.db")
    try:
        if args.command == "list":
            for user in store.list_users():
                state = "" if user["enabled"] else " (disabled)"
                print(f"{user['username']:<24} {user['role']:<6} {user['download_policy']:<13}{state}")
            return 0
        user = store.get_user_by_username(args.username)
        if args.command == "reset-password":
            if user is None:
                raise SystemExit(f"No account named '{args.username}'. Use create-admin to make one.")
            store.set_password(user["id"], _read_password(args))
            if not user["enabled"]:
                store.update_user(user["id"], {"enabled": True})
            print(f"Password for '{user['username']}' changed; their sessions were signed out.")
        elif args.command == "create-admin":
            if user is not None:
                raise SystemExit(f"'{args.username}' already exists. Use reset-password instead.")
            created = store.create_user(args.username, password=_read_password(args), role=ROLE_ADMIN,
                                        download_policy="unrestricted")
            print(f"Created administrator '{created['username']}'.")
        return 0
    except store.AccountError as exc:
        raise SystemExit(str(exc))
    finally:
        store.close()


if __name__ == "__main__":
    sys.exit(main())
