import re
from codecs import BOM_UTF8, lookup
from io import BytesIO

from ofxparse import OfxParserException

from worker.parsers.ofx_source import (
    OfxStatementReader,
    flag_duplicate_references,
    source_metadata,
)

_XML_WHITESPACE = b" \t\r\n"
_XML_START = re.compile(rb"(?:<\?xml\s|<\?ofx\s|<ofx(?:\s|>))", re.IGNORECASE)
_XML_DECLARATION = re.compile(rb"<\?xml\s[^?]*\?>", re.IGNORECASE)
_XML_ENCODING = re.compile(rb"\bencoding\s*=\s*(['\"])([A-Za-z0-9_.-]+)\1")
_XML_CODECS = frozenset({"ascii", "cp1252", "iso8859-1", "iso8859-15", "utf-8"})


def _xml_payload(raw):
    raw = raw.lstrip(_XML_WHITESPACE)
    return raw.removeprefix(BOM_UTF8).lstrip(_XML_WHITESPACE)


def _xml_encoding(prefix):
    payload = _xml_payload(prefix)
    if not _XML_START.match(payload):
        return None

    declaration = _XML_DECLARATION.match(payload)
    if re.match(rb"<\?xml\s", payload, re.IGNORECASE) and declaration is None:
        raise OfxParserException("Invalid or overlong OFX XML declaration")
    encoding = _XML_ENCODING.search(declaration.group()) if declaration else None
    try:
        codec = lookup(encoding.group(2).decode("ascii")).name if encoding else "utf-8"
    except LookupError:
        raise OfxParserException("Unsupported OFX XML encoding") from None
    if codec not in _XML_CODECS:
        raise OfxParserException("Unsupported OFX XML encoding")
    if codec != "utf-8" and prefix.lstrip(_XML_WHITESPACE).startswith(BOM_UTF8):
        raise OfxParserException("Conflicting OFX XML encoding markers")
    return codec


class OfxParser:
    def parse(self, file_path, *, allow_missing_fitid_for_inspection=False):
        # Keep ofxparse responsible for SGML and XML statement parsing. Its
        # input adapter needs a legacy header to avoid ASCII for headerless
        # files, so use a synthetic one for the normalised XML stream only.
        with open(file_path, "rb") as source:
            encoding = _xml_encoding(source.read(16 * 1024))
            source.seek(0)
            if encoding is None:
                ofx = OfxStatementReader.parse(source)
            else:
                payload = _xml_payload(source.read())
                if encoding != "utf-8":
                    payload = payload.decode(encoding).encode("utf-8")
                with BytesIO() as stream:
                    stream.write(b"ENCODING:UTF-8\n\n")
                    stream.write(payload)
                    stream.seek(0)
                    ofx = OfxStatementReader.parse(stream)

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
