"""Preview a statement against an existing local database without writes."""

import argparse
import json
from pathlib import Path

from milestone_route import load_route
from parsers.milestone_statement import prepare_statement
from processors.milestone_processor import verify_route
from sqlalchemy import create_engine

from core.db import database_url
from core.services.local_reconciliation import preview_local_import


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--route", required=True, type=Path)
    parser.add_argument("file", type=Path)
    args = parser.parse_args(argv)
    try:
        route = load_route(args.route)
        url = database_url()
        if url.get_backend_name() == "sqlite":
            # Do not create an empty database or run migrations during preview.
            if not url.database or not Path(url.database).is_file():
                raise ValueError("preview requires an existing database")
            url = url.set(
                database=Path(url.database).resolve().as_uri(),
                query={**url.query, "mode": "ro", "uri": "true"},
            )
        engine = create_engine(url)
        try:
            verify_route(engine, route)
            parsed = prepare_statement(
                args.file,
                account_id=route.account_id,
                binding=route.binding,
                csv_profile=route.csv_profile,
                complete_ofx=route.complete_ofx,
            )
            result = preview_local_import(engine, parsed.evidence, parsed.observations)
        finally:
            engine.dispose()
    except Exception as error:
        parser.exit(1, f"Preview refused ({type(error).__name__}); nothing was sent.\n")
    print(
        json.dumps(
            {
                "new": result.new_count,
                "matched": result.match_count,
                "needs_review": result.review_count,
                "exact_replay": result.replayed,
            }
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
