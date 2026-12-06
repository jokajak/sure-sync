from codecs import BOM_UTF8
from io import BytesIO

from ofxparse import OfxParser as OfxLibParser


class OfxParser:
    def parse(self, file_path):
        # Let ofxparse decode legacy SGML statements using their own headers
        # rather than decoding through the host system's default text codec.
        with open(file_path, "rb") as f:
            prefix = f.read(len(BOM_UTF8) + len(b"<?xml"))
            f.seek(0)
            if prefix.removeprefix(BOM_UTF8).startswith(b"<?xml"):
                # ofxparse defaults to ASCII when there are no legacy
                # headers. Supply the encoding for UTF-8 OFX 2.x XML.
                xml = f.read().removeprefix(BOM_UTF8)
                ofx = OfxLibParser.parse(BytesIO(b"ENCODING:UTF-8\n\n" + xml))
            else:
                ofx = OfxLibParser.parse(f)

        data = []
        for account in ofx.accounts:
            for transaction in account.statement.transactions:
                data.append(
                    {
                        "bank_id": account.routing_number,
                        "account_id": account.account_id,
                        "transaction_id": transaction.id,
                        "type": transaction.type,
                        "date": transaction.date,
                        "amount": transaction.amount,
                        "description": transaction.memo,
                        "payee": getattr(transaction, "payee", None),
                        "currency": account.statement.currency,
                    }
                )
        return data
