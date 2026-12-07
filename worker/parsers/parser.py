from os.path import splitext

from worker.parsers.ofx_parser import OfxParser

OFX_SUFFIXES = frozenset({".ofx", ".qfx"})


def statement_suffix(file_path):
    return splitext(file_path)[1].lower()


def is_ofx_statement(file_path):
    return statement_suffix(file_path) in OFX_SUFFIXES


class Parser:
    def __init__(self):
        ofx_parser = OfxParser()
        self.parsers = dict.fromkeys(OFX_SUFFIXES, ofx_parser)

    def parse(self, file_path):
        suffix = statement_suffix(file_path)
        parser = self.parsers.get(suffix)

        if parser is None:
            raise ValueError(f"No parser available for file extension {suffix!r}")

        return parser.parse(file_path)
