import os

from core.config import DATA_PATH, FAILED_DIR, PROCESSED_DIR
from core.helpers.file import (
    ArchiveError,
    archive_file,
    check_archive_destination,
    move,
)
from core.helpers.logger import log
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
        log(f"Processing file: {file_name}")

        account_name = None
        bank_name = None

        # Processing the data
        try:
            parsed_data = self.parser.parse(file_path)
            log(f"Parsed data from {file_name}")

            if not parsed_data:
                raise ValueError("No transactions found")

            mapped_transactions = []

            for data in parsed_data:
                bank_id = data.get("bank_id")
                account_id = data.get("account_id")

                key = f"{bank_id}:{account_id}"
                mapping = self.valid_mappings.get(key)

                if not mapping:
                    log(f"Account {key} not mapped. Skipping.")
                    raise ValueError(f"Account {key} is not mapped")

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

            self.api_client.get_transactions_by_date(
                from_date=from_date, to_date=to_date, account_ids=list(sure_account_ids)
            )

            for item in mapped_transactions:
                data = item["data"]
                mapping = item["mapping"]

                account_name = mapping.account_name
                bank_name = mapping.bank_name

                transaction = Transaction.from_ofx_data(
                    sure_account_id=mapping.sure_account_id, data=data
                )

                result = self.api_client.create_transaction(transaction=transaction)
                create_transaction(mapping.id, transaction, result)
                upsert_account_sync(mapping.id)

        except ArchiveError as e:
            self._record_archive_failure(e)
        except ValueError as e:
            log(f"Unsupported file {file_name}: {e}")
            self._archive_result(
                file_path,
                archive_file(FAILED_DIR, bank_name, account_name, file_name),
                e,
            )
        except Exception as e:
            log(f"Error processing {file_name}: {e}")
            self._archive_result(
                file_path,
                archive_file(FAILED_DIR, bank_name, account_name, file_name),
                e,
            )
        else:
            self._archive_result(file_path, target)

    def _record_archive_failure(self, error):
        # Don't serialize paths, filenames, OS errors, or statement content.
        log(str(error))
        stats_path = os.path.join(DATA_PATH, "stats.json")
        self.stats.on_failure("incoming statement", error, stats_path)

    def _archive_result(self, file_path, target, processing_error=None):
        stats_path = os.path.join(DATA_PATH, "stats.json")
        try:
            move(file_path, target)
        except ArchiveError as error:
            self._record_archive_failure(error)
            return

        file_name = os.path.basename(file_path)
        if processing_error is None:
            self.stats.on_success(file_name, stats_path)
        else:
            self.stats.on_failure(file_name, processing_error, stats_path)
