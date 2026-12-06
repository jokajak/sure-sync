from datetime import datetime
from decimal import Decimal

from core.money import (
    AmountError,
    ofx_amount_to_nature,
    parse_decimal,
    to_api_string,
    validate_sure_amount,
)

class Transaction:
    def __init__(
        self,
        account_id: str,
        date: str,
        amount: Decimal | int | str,
        name: str,
        description: str = None,
        notes: str = None,
        currency: str = None,
        category_id: str = None,
        merchant_id: str = None,
        nature: str = "expense",
        tag_ids: list[str] = None
    ):
        self.account_id = account_id
        self.date = date #YYYY-MM-DD
        # Exact amount; never a float. Sent to Sure as an absolute value
        # together with an explicit nature so Sure's sign handling is
        # deterministic.
        self.amount = parse_decimal(amount)
        self.name = name
        self.description = description
        self.notes = notes
        self.currency = currency
        self.category_id = category_id
        self.merchant_id = merchant_id
        self.nature = nature
        self.tag_ids = tag_ids or []

    def to_json(self):
        data = {
            "account_id": self.account_id,
            "date": self.date,
            # Fixed-point string: requests' json= cannot encode Decimal, and a
            # float would lose precision.
            "amount": to_api_string(self.amount),
            "name": self.name,
            "nature": self.nature,
        }

        if self.description:
            data["description"] = self.description
        if self.notes:
            data["notes"] = self.notes
        if self.currency:
            data["currency"] = self.currency
        if self.category_id:
            data["category_id"] = self.category_id
        if self.merchant_id:
            data["merchant_id"] = self.merchant_id
        if self.tag_ids:
            data["tag_ids"] = self.tag_ids

        return data
    
    @classmethod
    def from_ofx_data(cls, sure_account_id, data):
        txn_date = data.get("date")

        if isinstance(txn_date, datetime):
            txn_date = txn_date.date().isoformat()
        
        # The sign of OFX TRNAMT is authoritative (positive = money into the
        # account); TRNTYPE (dep, debit, pos, int, ...) is only a hint and is
        # inconsistent across banks, so it is not used for the nature.
        raw_amount = data.get("amount")
        if raw_amount is None:
            raise AmountError("Transaction has no amount")
        txn_amount, txn_nature = ofx_amount_to_nature(raw_amount)
        validate_sure_amount(txn_amount)

        txn_description = data.get("description") or data.get("payee") or "Transaction"

        transaction = Transaction(
            account_id=sure_account_id,
            date=txn_date,
            amount=txn_amount,
            name=txn_description,
            description=txn_description,
            nature=txn_nature,
            currency=data.get("currency")
        )

        return transaction

