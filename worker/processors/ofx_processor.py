import os

from core.config import DATA_PATH, FAILED_DIR, PROCESSED_DIR
from core.helpers.errors import (
    UnmappedAccountError,
    UnsupportedFileError,
    classify_error,
)
from core.helpers.file import archive_file, move
from core.helpers.labels import file_label
from core.helpers.logger import log, log_sensitive
from core.helpers.redact import mask_account_key
from core.models.transaction import Transaction
from core.services.account_service import upsert_account_sync
from core.services.transaction_service import create_transaction


class OFXProcessor:
    def __init__(self, parser, api_client, valid_mappings, stats):
        self.parser = parser
        self.api_client = api_client
        self.valid_mappings = valid_mappings
        self.stats = stats

    def process(self, file_path):
        file_name = os.path.basename(file_path)
        # Default logs carry only the opaque label (the same one stored in
        # stats.json): file names can contain names, dates and amounts.
        label = file_label(file_name)
        log(f"file.processing file={label}")
        log_sensitive(f"Processing file: {file_name}")

        account_name = None
        bank_name = None

        # Processing the data
        try:
            parsed_data = self.parser.parse(file_path)
            log(f"file.parsed file={label}")

            if not parsed_data:
                raise UnsupportedFileError("no transactions found")

            mapped_transactions = []

            for data in parsed_data:
                bank_id = data.get("bank_id")
                account_id = data.get("account_id")

                key = f"{bank_id}:{account_id}"
                mapping = self.valid_mappings.get(key)

                if not mapping:
                    masked_key = mask_account_key(key)
                    log(f"account.unmapped account={masked_key} file={label}")
                    raise UnmappedAccountError(f"account {masked_key} is not mapped")

                mapped_transactions.append({"data": data, "mapping": mapping})

            transaction_dates = [
                item["data"].get("date") for item in mapped_transactions
            ]

            from_date = min(transaction_dates)
            to_date = max(transaction_dates)

            sure_account_ids = list(
                {item["mapping"].sure_account_id for item in mapped_transactions}
            )

            # Result unused today (pre-existing); the lookup is kept so request
            # behaviour is unchanged until reconciliation (#6) replaces it.
            self.api_client.get_transactions_by_date(
                from_date=from_date, to_date=to_date, account_ids=list(sure_account_ids)
            )

            created = duplicates = rejected = 0

            for item in mapped_transactions:
                data = item["data"]
                mapping = item["mapping"]

                account_name = mapping.account_name
                bank_name = mapping.bank_name

                transaction = Transaction.from_ofx_data(
                    sure_account_id=mapping.sure_account_id, data=data
                )

                result = self.api_client.create_transaction(transaction=transaction)
                if getattr(result, "is_duplicate", False):
                    duplicates += 1
                elif getattr(result, "is_successful", False):
                    created += 1
                else:
                    rejected += 1
                create_transaction(mapping.id, transaction, result)
                upsert_account_sync(mapping.id)

            move(
                file_path,
                archive_file(
                    PROCESSED_DIR,
                    bank_name,
                    account_name,
                    file_name,
                    from_date,
                    to_date,
                ),
            )

            # Counts only: no payees, amounts or account numbers.
            log(
                f"file.processed file={label} transactions={len(mapped_transactions)} "
                f"created={created} duplicates={duplicates} rejected={rejected}"
            )
            self.stats.on_success(file_name, os.path.join(DATA_PATH, "stats.json"))

        except Exception as e:
            # Exception text may contain payees, amounts, account numbers or
            # full API URLs: keep it out of default logs and stats.json.
            category = classify_error(e)
            log(f"file.failed file={label} error={category}")
            log_sensitive(f"Error processing {file_name}: {type(e).__name__}: {e}")
            move(
                file_path, archive_file(FAILED_DIR, bank_name, account_name, file_name)
            )

            self.stats.on_failure(
                file_name, category, os.path.join(DATA_PATH, "stats.json")
            )
