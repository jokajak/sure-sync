from codecs import BOM_UTF8
from io import BytesIO

from ofxparse import OfxParserException
from parsers.ofx_source import (
    OfxStatementReader,
    flag_duplicate_references,
    source_metadata,
)


class OfxParser:
    def parse(self, file_path, *, allow_missing_fitid_for_inspection=False):
        # Let ofxparse decode legacy SGML statements using their own headers
        # rather than decoding through the host system's default text codec.
        with open(file_path, "rb") as f:
            prefix = f.read(len(BOM_UTF8) + len(b"<?xml"))
            f.seek(0)
            if prefix.removeprefix(BOM_UTF8).startswith(b"<?xml"):
                # ofxparse defaults to ASCII when there are no legacy
                # headers. Supply the encoding for UTF-8 OFX 2.x XML.
                xml = f.read().removeprefix(BOM_UTF8)
                ofx = OfxStatementReader.parse(BytesIO(b"ENCODING:UTF-8\n\n" + xml))
            else:
                ofx = OfxStatementReader.parse(f)

        data = []
        for statement_number, account in enumerate(ofx.accounts, start=1):
            for row_number, transaction in enumerate(
                account.statement.transactions, start=1
            ):
                # Do not let inspection of previously rejected rows make
                # them eligible for the legacy worker's automatic delivery.
                if (
                    not allow_missing_fitid_for_inspection
                    and not (transaction.id or "").strip()
                ):
                    raise OfxParserException("Missing or empty FITID")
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
                        "source": source_metadata(
                            account,
                            transaction,
                            statement_number,
                            row_number,
                            ofx.signon,
                        ),
                    }
                )
        flag_duplicate_references(data)
        return data
