"""Local account management. Passwords are typed without echo and stored only as salted PBKDF2 hashes.

From implementation/:
  .venv/bin/python -m knight_intake.accounts list
  .venv/bin/python -m knight_intake.accounts set-password akshay
  .venv/bin/python -m knight_intake.accounts add NAME --role reviewer
  .venv/bin/python -m knight_intake.accounts set-role NAME viewer
  .venv/bin/python -m knight_intake.accounts remove NAME
  .venv/bin/python -m knight_intake.accounts remove-bootstrap-copy
Changes apply on the next sign-in; the app re-reads users.json for every login and request.
Set KNIGHT_PRIVATE_DIR to manage a profile other than implementation/.secrets.
"""
import argparse
import getpass
import json
import os
import sys
from pathlib import Path

from .security import PERMISSIONS, password_hash, private_write

MIN_LENGTH = 12


def private_dir() -> Path:
    return Path(os.environ.get("KNIGHT_PRIVATE_DIR") or Path(__file__).resolve().parents[1] / ".secrets")


def ask_password(prompt=getpass.getpass) -> str:
    first = prompt(f"New password (at least {MIN_LENGTH} characters): ")
    if len(first) < MIN_LENGTH:
        raise SystemExit(f"Password must be at least {MIN_LENGTH} characters.")
    if prompt("Repeat the password: ") != first:
        raise SystemExit("Passwords did not match; nothing changed.")
    return first


def main(argv=None, prompt=getpass.getpass):
    parser = argparse.ArgumentParser(description="Manage local Knight Intake accounts.")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list")
    for name in ("set-password", "remove"):
        sub.add_parser(name).add_argument("username")
    add = sub.add_parser("add"); add.add_argument("username"); add.add_argument("--role", choices=sorted(PERMISSIONS), required=True)
    role = sub.add_parser("set-role"); role.add_argument("username"); role.add_argument("role", choices=sorted(PERMISSIONS))
    sub.add_parser("remove-bootstrap-copy")
    args = parser.parse_args(argv)

    folder = private_dir()
    users_file = folder / "users.json"
    if args.command == "remove-bootstrap-copy":
        copy = folder / "LOCAL_LOGIN.txt"
        existed = copy.exists()
        copy.unlink(missing_ok=True)
        print("Removed the plaintext bootstrap copy." if existed else "No bootstrap copy was present.")
        return
    if not users_file.exists():
        raise SystemExit("No accounts yet. Start the app once to create them.")
    users = json.loads(users_file.read_text())

    if args.command == "list":
        for name, item in sorted(users.items()):
            print(f"{name}\t{item.get('role')}")
        return
    if args.command != "add" and args.username not in users:
        raise SystemExit(f"Unknown account {args.username!r}.")
    if args.command == "add":
        if args.username in users:
            raise SystemExit(f"Account {args.username!r} already exists.")
        users[args.username] = {"role": args.role, "password_hash": password_hash(ask_password(prompt))}
    elif args.command == "set-password":
        users[args.username]["password_hash"] = password_hash(ask_password(prompt))
    elif args.command in ("set-role", "remove"):
        remaining = {n: i for n, i in users.items() if n != args.username}
        if args.command == "set-role":
            remaining[args.username] = users[args.username] | {"role": args.role}
        if not any(i.get("role") == "admin" for i in remaining.values()):
            raise SystemExit("At least one administrator account must remain.")
        users = remaining
    private_write(users_file, json.dumps(users, indent=2).encode())
    print(f"Updated {args.username!r}. Passwords are stored only as salted hashes.")
    if args.command == "set-password" and (folder / "LOCAL_LOGIN.txt").exists():
        print("Note: LOCAL_LOGIN.txt still holds the old bootstrap passwords; run remove-bootstrap-copy.", file=sys.stderr)


if __name__ == "__main__":
    main()
