"""Local first-user initialization, one-time web setup, and explicit account recovery."""

import argparse
import getpass
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from backend.db import init_db, one
from backend.auth import bootstrap, NewUser
from backend.accounts import init_auth, setup_token, change, initialized


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action",
        nargs="?",
        choices=["init", "setup-token", "reset-password"],
        default="init",
    )
    parser.add_argument(
        "--username", help="Account to recover (password is always entered privately)"
    )
    args = parser.parse_args()
    init_db()
    init_auth()
    if args.action == "setup-token":
        token = setup_token()
        print("Open /admin and enter this one-time setup code (valid 30 minutes):")
        print(token)
        print(
            "Generating another code revokes this one. Do not put it in URLs or logs."
        )
        return
    if args.action == "init" and initialized():
        raise SystemExit(
            "Already initialized. Use /admin to manage users, or reset-password --username NAME for local recovery."
        )
    username = args.username or input("Username: ").strip()
    user = one("SELECT id FROM admin_users WHERE username_key=?", (username.lower(),))
    if args.action == "reset-password" and not user:
        raise SystemExit("Account not found; no changes made.")
    password = getpass.getpass("New password (8+ characters): ")
    if password != getpass.getpass("Confirm password: "):
        raise SystemExit("Passwords do not match; no changes made.")
    NewUser(username=username, password=password)
    if args.action == "init":
        bootstrap(username, password)
        print("First account administrator created. Log in at /admin.")
    else:
        change(user["id"], password=password, enabled=True, role="owner", recovery=True)
        print(
            "Account recovered as an enabled account administrator; its sessions revoked. Other users unchanged."
        )


if __name__ == "__main__":
    try:
        main()
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
