from core.helpers.logger import log
from core.helpers.redact import mask_account, mask_account_key


def mapping_key(mapping) -> str:
    return f"{mapping.bank_id}:{mapping.account_id}"


def validate_mappings(account_mappings, sure_account_ids):
    """Split account mappings into valid ones (keyed by ``bank_id:account_id``)
    and the keys of mappings that point to a non-existent Sure account."""
    valid_mappings = {}
    invalid_mappings = []
    sure_account_ids = set(sure_account_ids)

    for mapping in account_mappings:
        key = mapping_key(mapping)

        if mapping.sure_account_id in sure_account_ids:
            valid_mappings[key] = mapping
        else:
            log(
                f"Mapping for '{mask_account_key(key)}' points to non-existent "
                f"Sure account ID '{mask_account(mapping.sure_account_id)}'"
            )
            invalid_mappings.append(key)

    return valid_mappings, invalid_mappings
