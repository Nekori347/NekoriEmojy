"""Cached field-specific lookup. Original names, tags and OCR remain untouched."""
from functools import lru_cache
import re
import threading
from typing import NamedTuple

from opencc import OpenCC
from pypinyin import Style, lazy_pinyin


_converter = OpenCC('t2s')
_lock = threading.Lock()
_HAN = re.compile(r'[\u3400-\u4dbf\u4e00-\u9fff\U00020000-\U000323af]')
_LATIN_QUERY = re.compile(r'[a-z0-9 ]{2,80}')
_REMOVE_NONWORD = re.compile(r'[\W_]+')
_MAX_OCR_SCAN = 512
_MAX_OCR_QUERY = 24


@lru_cache(maxsize=16384)
def normalize_search(text):
    text = str(text or '').casefold()
    if text.isascii():
        return text
    with _lock:
        return _converter.convert(text)


@lru_cache(maxsize=8192)
def _pinyin_forms(folded):
    if not _HAN.search(folded):
        return ()
    words = lazy_pinyin(folded, style=Style.NORMAL)
    # Preserve searchable Latin text inside mixed names without transliterating OCR.
    units = [piece for word in words for piece in re.findall(r'[a-z0-9]+', word)]
    return (''.join(units), ''.join(piece[0] for piece in units)) if units else ()


class SearchProjection(NamedTuple):
    metadata: tuple
    aliases: tuple
    ocr: str
    ocr_compact: str


def search_projection(display_name='', filename='', tags='', ocr_text='', *categories):
    values = tuple(dict.fromkeys(normalize_search(value) for value in
                                 (display_name, filename, *tags.split(), *categories) if value))
    aliases = tuple(alias for value in values if (alias := _pinyin_forms(value)))
    ocr = normalize_search(ocr_text)
    return SearchProjection(values, aliases, ocr,
                            _REMOVE_NONWORD.sub('', ocr[:_MAX_OCR_SCAN]) if ocr else '')


class SearchQuery(NamedTuple):
    text: str
    latin: str
    order_hint: str
    swaps: tuple

    def rank(self, item):
        if not self.text:
            return 0
        if item is None:
            return None
        if any(self.text in value for value in item.metadata) or self.text in item.ocr:
            return 0
        if self.latin and any(self.latin in full or initials.startswith(self.latin)
                              for full, initials in item.aliases):
            return 1
        query = self.order_hint
        text = item.ocr_compact
        if not query or not text:
            return None
        if query in text:
            # Typical OCR line breaks and spaces shouldn't break longer exact phrases.
            return 0
        # The two columns can arrive in row-major order. Match a consecutive
        # fragment in a lane, or a tight fragment spanning both lanes. Never
        # reorder/store OCR, and never match on an unordered bag of characters.
        if query in text[::2] or query in text[1::2]:
            return 2
        if any(variant in text for variant in self.swaps):
            return 2
        size = len(query)
        if len(text) >= size:
            for lead, first_lane in ((query[0], 0), (query[size//2], 1)):
                start = text.find(lead)
                while 0 <= start <= len(text) - size:
                    chunk = text[start:start+size]
                    if chunk[first_lane::2] + chunk[1-first_lane::2] == query:
                        return 2
                    start = text.find(lead, start+1)
        return None


@lru_cache(maxsize=128)
def search_query(keyword):
    text = normalize_search(keyword.strip())
    latin = text.replace(' ', '') if _LATIN_QUERY.fullmatch(text) else ''
    compact = _REMOVE_NONWORD.sub('', text)
    # Two/three character keywords search exactly. Four-character phrases
    # must have several distinct characters before OCR order tolerance applies.
    hint = (compact if 4 <= len(compact) <= _MAX_OCR_QUERY
            and len(set(compact)) >= 3 and all(_HAN.fullmatch(c) for c in compact) else '')
    swaps = tuple(hint[:i] + hint[i+1] + hint[i] + hint[i+2:]
                  for i in range(len(hint)-1) if hint[i] != hint[i+1])
    return SearchQuery(text, latin if len(latin) >= 2 else '', hint, swaps)
