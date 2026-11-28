"""Identity bootstrap + key-auth CLI.

    python -m omli.identity create-admin <username>   # first admin (prompts for password)
    python -m omli.identity create <username> [--role member|admin]
    python -m omli.identity list

Key-based auth (ed25519 challenge-response — the public half only ever touches this CLI):

    python -m omli.identity enroll-key <username> <pubkey.pem> [--by who]
    python -m omli.identity revoke-key <username> <pubkey_id> [--by who]
    python -m omli.identity list-keys <username>
    python -m omli.identity issue-challenge                 # a fresh nonce to sign
    python -m omli.identity verify-challenge <username> <challenge> <token>

Passwords are read interactively (never as an argument, so they don't land in shell
history). The private signing key is never passed here — enroll the PUBLIC key exported
from the LocalSign ceremony tool. This is the supported way to seed identities and keys.
"""

from __future__ import annotations

import getpass
from pathlib import Path
from typing import Optional

from omli.identity import keyauth
from omli.identity.store import ROLES, UserStore


def main(argv: Optional[list[str]] = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(prog="omli.identity", description="OMLi identity bootstrap")
    sub = parser.add_subparsers(dest="cmd", required=True)

    ca = sub.add_parser("create-admin", help="create the first admin user")
    ca.add_argument("username")
    cm = sub.add_parser("create", help="create a user")
    cm.add_argument("username")
    cm.add_argument("--role", default="member", choices=ROLES)
    sub.add_parser("list", help="list users")

    ek = sub.add_parser("enroll-key", help="enroll a user's PUBLIC auth key")
    ek.add_argument("username")
    ek.add_argument("pubkey", help="path to the PEM public key")
    ek.add_argument("--by", default="cli")
    rk = sub.add_parser("revoke-key", help="revoke an enrolled key by pubkey_id")
    rk.add_argument("username")
    rk.add_argument("pubkey_id")
    rk.add_argument("--by", default="cli")
    lk = sub.add_parser("list-keys", help="list a user's active enrolled keys")
    lk.add_argument("username")
    sub.add_parser("issue-challenge", help="print a fresh challenge to sign")
    vc = sub.add_parser("verify-challenge", help="verify a signed challenge token")
    vc.add_argument("username")
    vc.add_argument("challenge")
    vc.add_argument("token")
    args = parser.parse_args(argv)

    store = UserStore()

    if args.cmd in ("create-admin", "create"):
        role = "admin" if args.cmd == "create-admin" else args.role
        if store.by_username(args.username):
            print(f"user {args.username!r} already exists")
            return 1
        pw = getpass.getpass("Password: ")
        if pw != getpass.getpass("Confirm password: "):
            print("passwords do not match")
            return 1
        user = store.create_user(args.username, pw, role=role)
        print(f"created {user.username} ({user.role}) uid={user.uid}")
        return 0

    if args.cmd == "list":
        for user in store.all():
            flag = " [disabled]" if user.disabled else ""
            print(f"{user.uid}  {user.username}  {user.role}{flag}")
        return 0

    if args.cmd == "issue-challenge":
        print(keyauth.issue_challenge())
        return 0

    if args.cmd in ("enroll-key", "revoke-key", "list-keys", "verify-challenge"):
        user = store.by_username(args.username)
        if user is None:
            print(f"no such user: {args.username!r}")
            return 1

        if args.cmd == "enroll-key":
            pem = Path(args.pubkey).read_text(encoding="utf-8")
            try:
                pubkey_id = keyauth.public_key_id(pem)
            except Exception as exc:
                print(f"not a usable public key: {exc}")
                return 1
            store.enroll_key(user.uid, pem, pubkey_id, by=args.by)
            print(f"enrolled key {pubkey_id} for {user.username}")
            return 0

        if args.cmd == "revoke-key":
            store.revoke_key(user.uid, args.pubkey_id, by=args.by)
            print(f"revoked key {args.pubkey_id} for {user.username}")
            return 0

        if args.cmd == "list-keys":
            if not user.enrolled_keys:
                print(f"{user.username} has no active enrolled keys")
                return 0
            for k in user.enrolled_keys:
                print(f"{k.pubkey_id}  {k.algo}  enrolled {k.enrolled_at} by {k.enrolled_by}")
            return 0

        if args.cmd == "verify-challenge":
            ok = keyauth.verify_login(store, args.username, args.challenge, args.token)
            print("OK — authenticated" if ok else "FAIL — not authenticated")
            return 0 if ok else 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
