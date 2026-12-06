import os
import time

from handlers.ofx_handler import OFXHandler
from parsers.parser import Parser
from processors.ofx_processor import OFXProcessor
from watchdog.observers.polling import PollingObserver as Observer

from core.clients.api_client import ApiClient
from core.config import (
    API_KEY,
    API_URL,
    CONSUME_PATH,
    DATA_PATH,
    FAILED_DIR,
    INTAKE_QUARANTINE_SECONDS,
    PROCESSED_DIR,
)
from core.db import init_db
from core.helpers.file import apply_umask
from core.helpers.logger import log
from core.models.stats import AppStats
from core.services.account_service import get_accounts
from core.services.mapping_validation import validate_mappings

# Restrict permissions of files we create (stats.json, sqlite db, archives)
apply_umask()

# Api validations
if not API_URL:
    raise ValueError("API_URL environment variable is not set")

if not API_KEY:
    raise ValueError("API_KEY environment variable is not set")

log("App started")
log("API config validated")

# Create dir if does not exist
os.makedirs(CONSUME_PATH, exist_ok=True)
os.makedirs(PROCESSED_DIR, exist_ok=True)
os.makedirs(FAILED_DIR, exist_ok=True)

log(f"Consume directory   : {CONSUME_PATH}")
log(f"Processed directory : {CONSUME_PATH}/processed")
log(f"Failed directory    : {CONSUME_PATH}/failed")

parser = Parser()
api_client = ApiClient(base_url=API_URL, api_key=API_KEY)

init_db()

# Fetching Sure account information
log("Fetching Sure account information")
sure_accounts = api_client.get_accounts()
sure_account_ids = {a["id"] for a in sure_accounts}
log(f"Found {len(sure_accounts)} Sure accounts")

# Retrieve the mapped accounts
log("Retrieving mapped accounts")
account_mappings = get_accounts()
log(f"Found {len(account_mappings)} account mappings")

# Validate mappings
log("Validating account mappings against Sure accounts")

valid_mappings, invalid_mappings = validate_mappings(account_mappings, sure_account_ids)

log(f"{len(valid_mappings)} valid account mappings will be used")

if invalid_mappings:
    log(f"{len(invalid_mappings)} account mapping(s) are invalid and will be skipped")

stats_path = os.path.join(DATA_PATH, "stats.json")
stats = AppStats.load(stats_path, valid_mappings)
# The deferred count describes this run's inbox; the startup scan rebuilds it.
stats.deferred = 0
stats.save(stats_path)

# ofx processor
processor = OFXProcessor(
    parser=parser, api_client=api_client, valid_mappings=valid_mappings, stats=stats
)

# Watcher
handler = OFXHandler(
    processor.process,
    inbox=CONSUME_PATH,
    failed_dir=FAILED_DIR,
    quarantine_seconds=INTAKE_QUARANTINE_SECONDS,
    stats=stats,
    stats_path=stats_path,
)

observer = Observer()

observer.schedule(handler, CONSUME_PATH, recursive=False)

observer.start()

log(f"Watching directory: {CONSUME_PATH}")


try:
    # Subscribe before scanning so new arrivals are not missed in between.
    handler.process_existing_files(CONSUME_PATH)
    next_sweep = time.monotonic() + handler.sweep_interval_seconds
    while True:
        time.sleep(1)
        # Stuck statements produce no events: re-check them periodically.
        if time.monotonic() >= next_sweep:
            try:
                handler.sweep_deferred()
            except Exception as error:
                log(f"intake.sweep_failed error={type(error).__name__}")
            next_sweep = time.monotonic() + handler.sweep_interval_seconds

except KeyboardInterrupt:
    pass
finally:
    observer.stop()
    observer.join()
