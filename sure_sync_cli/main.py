"""``sure-sync`` local command-line interface.

Configuration is read from the environment (``API_URL``, ``API_KEY``,
``DATA_PATH``, ``DATABASE_URL``), optionally seeded from a ``--env-file``.

Database selection follows ``core.db.database_url()``: ``DATABASE_URL`` wins;
otherwise SQLite at ``DATA_PATH/sure-sync.db``. Unlike the containers (whose
default ``DATA_PATH`` is ``/app/data``), the CLI defaults ``DATA_PATH`` to a
per-user platform data directory (see ``core.paths``) when it is unset.

``core.config`` reads the environment at import time, so imports from
``core`` happen lazily, *after* the environment has been prepared.

Nothing printed here may contain credentials: API and database URLs are
reduced to host/port (or the SQLite path), and client errors are summarized
rather than echoed, because ``requests`` errors embed full request URLs.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Sequence
from urllib.parse import urlparse

from core.paths import ensure_data_path_env, load_env_file

NOT_IMPLEMENTED = {
    "import": "#5/#6",
    "sync": "#7",
    "review": "#13",
}
NOT_IMPLEMENTED_MSG = "not implemented yet; tracked in #5/#6/#7/#13"

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2


class CliError(Exception):
    """User-facing error; printed without a traceback."""


# --------------------------------------------------------------------------- #
# Parser
# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sure-sync",
        description="Sync bank OFX exports into Sure from your own machine.",
    )
    parser.add_argument(
        "--env-file",
        metavar="PATH",
        help="load KEY=VALUE settings (API_URL, API_KEY, DATA_PATH, DATABASE_URL) "
        "from this file; "
        "variables already set in the environment take precedence",
    )
    sub = parser.add_subparsers(dest="command", metavar="COMMAND")
    sub.required = True

    # accounts ---------------------------------------------------------------
    accounts = sub.add_parser("accounts", help="manage bank -> Sure account mappings")
    acc_sub = accounts.add_subparsers(dest="accounts_command", metavar="SUBCOMMAND")
    acc_sub.required = True

    acc_list = acc_sub.add_parser("list", help="list local account mappings")
    acc_list.add_argument("--json", action="store_true", help="output JSON")
    acc_list.set_defaults(func=cmd_accounts_list)

    acc_map = acc_sub.add_parser("map", help="create or update an account mapping")
    acc_map.add_argument(
        "--bank-id", required=True, help="bank/routing id from the OFX file (BANKID)"
    )
    acc_map.add_argument(
        "--account-id",
        required=True,
        help="bank account number from the OFX file (ACCTID)",
    )
    acc_map.add_argument(
        "--sure-account-id", required=True, help="target Sure account id"
    )
    acc_map.add_argument("--bank-name", required=True, help="display name of the bank")
    acc_map.add_argument(
        "--account-name", required=True, help="display name of the account"
    )
    acc_map.add_argument("--notes", help="optional free-form notes")
    acc_map.add_argument(
        "--no-verify",
        action="store_true",
        help="do not check that the Sure account id exists via the API",
    )
    acc_map.set_defaults(func=cmd_accounts_map)

    acc_sure = acc_sub.add_parser("sure", help="list accounts available in Sure")
    acc_sure.add_argument("--json", action="store_true", help="output JSON")
    acc_sure.set_defaults(func=cmd_accounts_sure)

    # status -----------------------------------------------------------------
    status = sub.add_parser("status", help="show local configuration and state")
    status.add_argument("--json", action="store_true", help="output JSON")
    status.set_defaults(func=cmd_status)

    # not yet implemented ----------------------------------------------------
    imp = sub.add_parser(
        "import",
        help=f"import OFX files (not implemented yet; {NOT_IMPLEMENTED['import']})",
    )
    imp.add_argument("files", nargs="+", metavar="FILE", help="OFX/QFX files to import")
    imp.set_defaults(func=cmd_not_implemented)

    sync = sub.add_parser(
        "sync",
        help=f"sync pending transactions to Sure (not implemented yet; {NOT_IMPLEMENTED['sync']})",
    )
    sync.set_defaults(func=cmd_not_implemented)

    review = sub.add_parser(
        "review",
        help=f"review imported transactions (not implemented yet; {NOT_IMPLEMENTED['review']})",
    )
    review.set_defaults(func=cmd_not_implemented)

    return parser


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def _safe_host(url: str | None) -> str | None:
    """``hostname[:port]`` of ``url`` -- never userinfo, path or query."""
    if not url:
        return None
    try:
        parsed = urlparse(url)
        host = parsed.hostname
        port = parsed.port
    except ValueError:
        return "(invalid URL)"
    if not host:
        return "(invalid URL)"
    if ":" in host:  # IPv6 literal
        host = f"[{host}]"
    return f"{host}:{port}" if port else host


def _describe_request_error(exc: Exception, url: str | None) -> str:
    """Summarize a client error without echoing URLs, params or bodies."""
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None)
    detail = f"HTTP {status}" if status is not None else type(exc).__name__
    host = _safe_host(url)
    return f"{detail} from {host}" if host else detail


def _database_url():
    from core.db import database_url

    try:
        return database_url()
    except ValueError as exc:
        # core.db raises fixed messages that never include the URL itself.
        raise CliError(str(exc)) from None


def _describe_database(url) -> str:
    """Credential-free description: the SQLite path, or driver://host[:port]/db."""
    if url.get_backend_name() == "sqlite":
        return url.database or ":memory:"
    host = url.host or ""
    if ":" in host:
        host = f"[{host}]"
    if url.port:
        host = f"{host}:{url.port}"
    return f"{url.drivername}://{host}/{url.database or ''}"


def _init_db():
    """Apply pending Alembic migrations to the configured database."""
    from sqlalchemy.exc import SQLAlchemyError

    from core.db import init_db

    url = _database_url()
    try:
        init_db()
    except RuntimeError as exc:  # e.g. psycopg missing; fixed message
        raise CliError(str(exc)) from None
    except SQLAlchemyError as exc:
        # Driver messages may echo connection parameters; keep it to the class.
        raise CliError(
            f"cannot open database {_describe_database(url)} ({type(exc).__name__})"
        ) from None


def _api_client():
    api_url = os.environ.get("API_URL")
    if not api_url:
        raise CliError("API_URL is not set (export it or pass --env-file)")
    from core.clients.api_client import ApiClient

    return ApiClient(base_url=api_url, api_key=os.environ.get("API_KEY"))


def _fetch_sure_accounts() -> list[dict]:
    import requests

    client = _api_client()
    try:
        return list(client.get_accounts())
    except requests.RequestException as exc:
        detail = _describe_request_error(exc, os.environ.get("API_URL"))
        raise CliError(f"failed to fetch Sure accounts: {detail}") from None
    except (AttributeError, TypeError, ValueError):
        host = _safe_host(os.environ.get("API_URL"))
        raise CliError(f"unexpected response from Sure at {host}") from None


def _print_table(rows: list[dict], columns: list[tuple[str, str]]) -> None:
    widths = {
        key: max([len(title)] + [len(str(r.get(key) or "")) for r in rows])
        for key, title in columns
    }
    print("  ".join(title.ljust(widths[key]) for key, title in columns).rstrip())
    for r in rows:
        print(
            "  ".join(
                str(r.get(key) or "").ljust(widths[key]) for key, _ in columns
            ).rstrip()
        )


# --------------------------------------------------------------------------- #
# Commands
# --------------------------------------------------------------------------- #
def cmd_accounts_list(args) -> int:
    _init_db()
    from core.services.account_mapping import mapping_to_public_dict
    from core.services.account_service import get_accounts

    rows = [mapping_to_public_dict(a) for a in get_accounts()]
    if args.json:
        print(json.dumps(rows, indent=2, ensure_ascii=False))
        return EXIT_OK
    if not rows:
        print("No account mappings. Create one with: sure-sync accounts map --help")
        return EXIT_OK
    _print_table(
        rows,
        [
            ("id", "ID"),
            ("bank_name", "BANK"),
            ("account_number", "ACCOUNT"),
            ("account_name", "NAME"),
            ("sure_account_id", "SURE ACCOUNT ID"),
        ],
    )
    return EXIT_OK


def cmd_accounts_map(args) -> int:
    from core.services.account_mapping import (
        mask_account_number,
        sure_account_ids,
        upsert_mapping,
    )

    if not args.no_verify:
        known = sure_account_ids(_fetch_sure_accounts())
        if str(args.sure_account_id) not in known:
            raise CliError(
                f"Sure account id '{args.sure_account_id}' was not found in Sure "
                "(run 'sure-sync accounts sure' to list ids, or pass --no-verify)"
            )

    _init_db()
    account, created = upsert_mapping(
        bank_id=args.bank_id,
        account_id=args.account_id,
        sure_account_id=args.sure_account_id,
        bank_name=args.bank_name,
        account_name=args.account_name,
        notes=args.notes,
    )
    verb = "Created" if created else "Updated"
    print(
        f"{verb} mapping {account.id}: {account.bank_name} "
        f"{mask_account_number(account.account_id)} -> Sure account {account.sure_account_id}"
    )
    return EXIT_OK


def cmd_accounts_sure(args) -> int:
    accounts = _fetch_sure_accounts()
    rows = [{"id": a.get("id"), "name": a.get("name")} for a in accounts]
    if args.json:
        print(json.dumps(rows, indent=2, ensure_ascii=False))
        return EXIT_OK
    if not rows:
        print("No accounts returned by Sure.")
        return EXIT_OK
    _print_table(rows, [("id", "ID"), ("name", "NAME")])
    return EXIT_OK


def cmd_status(args) -> int:
    _init_db()
    from core.helpers.file import read_json
    from core.services.account_service import get_accounts

    # Read at call time (set by ensure_data_path_env), not core.config's
    # import-time snapshot.
    data_path = os.environ["DATA_PATH"]
    db_url = _database_url()
    stats = read_json(os.path.join(data_path, "stats.json")) or {}
    info = {
        "data_path": data_path,
        "database_backend": db_url.get_backend_name(),
        "database": _describe_database(db_url),
        "api_host": _safe_host(os.environ.get("API_URL")),
        "api_key_set": bool(os.environ.get("API_KEY")),
        "mappings": len(get_accounts()),
        "metrics": stats.get("metrics"),
    }
    if args.json:
        print(json.dumps(info, indent=2))
        return EXIT_OK

    print(f"Data dir : {info['data_path']}")
    print(f"Database : {info['database_backend']} {info['database']}")
    print(f"API host : {info['api_host'] or '(API_URL not set)'}")
    print(f"API key  : {'set' if info['api_key_set'] else 'not set'}")
    print(f"Mappings : {info['mappings']}")
    metrics = info["metrics"]
    if metrics:
        print(
            "Metrics  : processed={processed} success={success} failed={failed}".format(
                processed=metrics.get("processed", 0),
                success=metrics.get("success", 0),
                failed=metrics.get("failed", 0),
            )
        )
    else:
        print("Metrics  : (no stats.json yet)")
    return EXIT_OK


def cmd_not_implemented(args) -> int:
    print(f"sure-sync {args.command}: {NOT_IMPLEMENTED_MSG}", file=sys.stderr)
    return EXIT_USAGE


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #
def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.func is cmd_not_implemented:
        return cmd_not_implemented(args)

    try:
        if args.env_file:
            try:
                load_env_file(args.env_file)
            except OSError as exc:
                raise CliError(f"cannot read env file {args.env_file}: {exc}") from exc
        ensure_data_path_env()
        return args.func(args)
    except CliError as exc:
        print(f"sure-sync: error: {exc}", file=sys.stderr)
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
