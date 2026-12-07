"""Operator-attested source and target for one dedicated worker inbox."""

import json
import tomllib
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

from core.csv_profiles import CsvProfile, load_csv_profile
from core.services.account_resolver import AccountBinding, SourceAccount
from core.services.provenance import sha256_bytes


class RouteError(ValueError):
    """Non-sensitive configuration error."""


@dataclass(frozen=True, slots=True)
class ImportRoute:
    account_id: int
    binding: AccountBinding = field(repr=False)
    csv_profile: CsvProfile | None = field(default=None, repr=False)
    complete_ofx: bool = False


def load_route(path: str | Path) -> ImportRoute:
    path = Path(path)
    try:
        with path.open("rb") as source:
            data = tomllib.load(source)
        if data.keys() - {
            "local_account_id",
            "sure_account_id",
            "ofx",
            "csv_profile",
            "complete_ofx",
        }:
            raise ValueError
        account_id = data["local_account_id"]
        target = data["sure_account_id"]
        complete = data.get("complete_ofx", False)
        if (
            type(account_id) is not int
            or account_id <= 0
            or not isinstance(target, str)
            or not target.strip()
            or type(complete) is not bool
        ):
            raise ValueError
        ofx = data.get("ofx", {})
        if not isinstance(ofx, dict) or ofx.keys() - {
            key.name for key in fields(SourceAccount)
        }:
            raise ValueError
        if any(
            not isinstance(value, str) or not value.strip() for value in ofx.values()
        ):
            raise ValueError
        evidence = SourceAccount(**ofx)
        profile_path = data.get("csv_profile")
        profile = load_csv_profile(path.parent / profile_path) if profile_path else None
        if bool(ofx) == (profile is not None) or (complete and not ofx):
            raise ValueError
        if ofx and (
            not evidence.account_id
            or not (
                evidence.bank_id
                or (evidence.institution_org and evidence.institution_fid)
            )
            or evidence.account_kind not in {"bank", "credit_card"}
            or (evidence.account_kind == "bank" and not evidence.account_type)
        ):
            raise ValueError
        return ImportRoute(
            account_id, AccountBinding(evidence, target), profile, complete
        )
    except (OSError, KeyError, TypeError, ValueError):
        raise RouteError("invalid import route configuration") from None


BROWSER_UPLOAD_PREFIX = "browser-upload-"


def browser_route_prefix(route: ImportRoute) -> str:
    """Bind a browser handoff to the exact route read by the worker."""
    encoded = json.dumps(asdict(route), sort_keys=True).encode()
    return f"{BROWSER_UPLOAD_PREFIX}{sha256_bytes(encoded)[:32]}-"
