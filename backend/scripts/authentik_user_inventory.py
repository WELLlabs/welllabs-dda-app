#!/usr/bin/env python3
"""Read-only check before switching login to authentik: will every user keep their projects?

Compares the users in authentik with the `users` table of one or more app databases
(beta, prod) and reports, per app user, what they own and whether an authentik account
with the same email exists. Nothing is written anywhere.

How the switch links accounts: on first authentik sign-in the backend finds the app
user with the same email (case-insensitive) and attaches the authentik `sub` to it, so
projects carry over. A user is only at risk if no authentik account uses their email.

Usage::

  AUTHENTIK_URL=https://auth.welllabs.org \\
  AUTHENTIK_TOKEN=<admin API token> \\
  BETA_DATABASE_URL=postgresql://... \\
  PROD_DATABASE_URL=postgresql://... \\
    python scripts/authentik_user_inventory.py [--csv out.csv]

Either database URL may be omitted. Needs: httpx, psycopg.
"""

from __future__ import annotations

import argparse
import csv
import os
import sys
from collections import defaultdict

import httpx
import psycopg
from psycopg import sql
from psycopg.rows import dict_row


def fetch_authentik_users(base_url: str, token: str) -> list[dict]:
    users: list[dict] = []
    url = f"{base_url.rstrip('/')}/api/v3/core/users/"
    params = {"page": 1, "page_size": 200}
    with httpx.Client(headers={"Authorization": f"Bearer {token}"}, timeout=30) as client:
        while True:
            resp = client.get(url, params=params)
            resp.raise_for_status()
            data = resp.json()
            users.extend(data["results"])
            if not data["pagination"].get("next"):
                break
            params["page"] = data["pagination"]["next"]
    return users


def user_fk_columns(cur) -> list[tuple[str, str]]:
    """Every (table, column) with a foreign key to users.id."""
    cur.execute(
        """
        SELECT cl.relname AS tbl, a.attname AS col
        FROM pg_constraint c
        JOIN pg_class cl ON cl.oid = c.conrelid
        JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = ANY (c.conkey)
        WHERE c.contype = 'f' AND c.confrelid = 'users'::regclass
        ORDER BY 1, 2
        """
    )
    return [(r["tbl"], r["col"]) for r in cur.fetchall()]


def app_users(db_url: str) -> tuple[list[dict], list[str]]:
    with psycopg.connect(db_url, row_factory=dict_row) as conn, conn.cursor() as cur:
        conn.read_only = True
        cur.execute(
            """
            SELECT u.id, lower(u.email) AS email, u.name, u.is_active, u.is_verified,
                   coalesce(string_agg(DISTINCT o.oauth_name, ','), '') AS linked
            FROM users u LEFT JOIN oauth_account o ON o.user_id = u.id
            GROUP BY u.id
            """
        )
        users = cur.fetchall()
        counts: dict = defaultdict(dict)
        labels: list[str] = []
        # Skip auth plumbing; keep anything that records ownership/membership/authorship.
        for tbl, col in user_fk_columns(cur):
            if tbl in ("oauth_account", "user_qfield_credentials", "accesstoken"):
                continue
            label = f"{tbl}.{col}"
            labels.append(label)
            cur.execute(
                sql.SQL("SELECT {c} AS uid, count(*) AS n FROM {t} WHERE {c} IS NOT NULL GROUP BY 1").format(
                    c=sql.Identifier(col), t=sql.Identifier(tbl)
                )
            )
            for r in cur.fetchall():
                counts[r["uid"]][label] = r["n"]
        for u in users:
            u["refs"] = counts.get(u["id"], {})
        return users, labels


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--csv", help="also write a per-user CSV here")
    args = ap.parse_args()

    base, token = os.environ.get("AUTHENTIK_URL"), os.environ.get("AUTHENTIK_TOKEN")
    if not base or not token:
        sys.exit("Set AUTHENTIK_URL and AUTHENTIK_TOKEN (an admin API token).")
    dbs = {k: os.environ[f"{k.upper()}_DATABASE_URL"] for k in ("beta", "prod") if os.environ.get(f"{k.upper()}_DATABASE_URL")}
    if not dbs:
        sys.exit("Set BETA_DATABASE_URL and/or PROD_DATABASE_URL.")

    ak = fetch_authentik_users(base, token)
    ak_by_email: dict[str, list[dict]] = defaultdict(list)
    for u in ak:
        if u.get("email"):
            ak_by_email[u["email"].strip().lower()].append(u)
    ak_real = [u for u in ak if u.get("type") in (None, "internal", "external")]
    print(f"authentik: {len(ak_real)} users ({sum(1 for u in ak_real if u.get('is_active'))} active), "
          f"{sum(1 for u in ak_real if not u.get('email'))} without email")
    dup = {e: v for e, v in ak_by_email.items() if len(v) > 1}
    if dup:
        print(f"  ! {len(dup)} emails used by more than one authentik user: {', '.join(sorted(dup))}")

    rows: list[dict] = []
    exit_code = 0
    for env, url in dbs.items():
        users, labels = app_users(url)
        print(f"\n== {env}: {len(users)} app users ==")
        at_risk = []
        for u in users:
            match = ak_by_email.get(u["email"], [])
            total = sum(u["refs"].values())
            status = "ok" if match and all(m.get("is_active") for m in match) else (
                "authentik user inactive" if match else "NO AUTHENTIK ACCOUNT")
            row = {"env": env, "email": u["email"], "name": u["name"] or "", "app_active": u["is_active"],
                   "linked": u["linked"], "authentik": status, "owned_rows": total,
                   **{lbl: u["refs"].get(lbl, 0) for lbl in labels}}
            rows.append(row)
            if status != "ok":
                at_risk.append(row)
        with_data = [r for r in at_risk if r["owned_rows"]]
        print(f"  matched in authentik: {len(users) - len(at_risk)}")
        print(f"  not matched:          {len(at_risk)} ({len(with_data)} of them own or share projects)")
        for r in sorted(at_risk, key=lambda r: -r["owned_rows"]):
            detail = ", ".join(f"{k}={r[k]}" for k in labels if r[k])
            print(f"   - {r['email']:<40} {r['authentik']:<24} {detail or 'no data'}")
        if with_data:
            exit_code = 1

    if args.csv:
        keys = sorted({k for r in rows for k in r}, key=lambda k: (k not in ("env", "email", "name"), k))
        with open(args.csv, "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=keys, restval=0)
            w.writeheader()
            w.writerows(rows)
        print(f"\nwrote {args.csv}")
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
