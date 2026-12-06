import os

from core.config import DATA_PATH, FAILED_DIR, PROCESSED_DIR
from core.helpers.errors import (
    UnmappedAccountError,
    UnsupportedFileError,
    classify_error,
)
from core.helpers.file import (
    ArchiveError,
    archive_file,
    check_archive_destination,
    move,
)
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

            # Preserve the original file-level archive layout: when a file
            # contains multiple mappings, the last one determines its archive.
            last_mapping = mapped_transactions[-1]["mapping"]
            target = archive_file(
                PROCESSED_DIR,
                last_mapping.bank_name,
                last_mapping.account_name,
                file_name,
                from_date,
                to_date,
            )
            check_archive_destination(target)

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

        except ArchiveError as e:
            self._record_archive_failure(file_name, e)
        except Exception as e:
            # Exception text may contain payees, amounts, account numbers or
            # full API URLs: keep it out of default logs and stats.json.
            category = classify_error(e)
            log(f"file.failed file={label} error={category}")
            log_sensitive(f"Error processing {file_name}: {type(e).__name__}: {e}")
            self._archive_result(
                file_path,
                archive_file(FAILED_DIR, bank_name, account_name, file_name),
                category,
            )
        else:
            # Counts only: no payees, amounts or account numbers.
            log(
                f"file.processed file={label} transactions={len(mapped_transactions)} "
                f"created={created} duplicates={duplicates} rejected={rejected}"
            )
            self._archive_result(file_path, target)

    def _record_archive_failure(self, file_name, error):
        # Default log and stats: opaque label + fixed code only. Never paths,
        # file names, OS errors or statement content.
        category = classify_error(error)
        log(f"file.archive_failed file={file_label(file_name)} error={category}")
        log_sensitive(f"Archiving {file_name} failed: {error}")
        stats_path = os.path.join(DATA_PATH, "stats.json")
        self.stats.on_failure(file_name, category, stats_path)

    def _archive_result(self, file_path, target, processing_error=None):
        stats_path = os.path.join(DATA_PATH, "stats.json")
        file_name = os.path.basename(file_path)
        try:
            move(file_path, target)
        except ArchiveError as error:
            self._record_archive_failure(file_name, error)
            return

        if processing_error is None:
            self.stats.on_success(file_name, stats_path)
        else:
            self.stats.on_failure(file_name, processing_error, stats_path)
