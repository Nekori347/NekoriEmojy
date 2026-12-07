from types import SimpleNamespace

from services.library_index import LibraryIndex
from services.storage import StorageService


def test_gallery_and_quick_source_can_find_pinyin_and_interleaved_ocr(tmp_path):
    index = LibraryIndex(tmp_path / 'resources')

    def add(filename, name='', ocr='', tags=''):
        path = index.root / filename
        path.write_bytes(b'fixture only')
        rid = index.register(path, display_name=name or filename)
        index.set_search_fields(rid, tags=tags, ocr_text=ocr)
        return rid

    fuzzy = add('interleaved.png', ocr='今微天風要很開舒心服')
    exact = add('exact.png', ocr='今天要開心')
    named = add('a.png', name='貓貓')
    named_file = add('開飯.png', name='Other')
    tagged = add('b.png', tags='摸魚')
    categorized = add('c.png')
    node = index.create_node('常用')
    index.add_membership(categorized, node)
    # A shuffled short word and a wrong longer phrase must not broaden to weak hits.
    add('unrelated.png', ocr='天今不難過')

    def results(query, limit=None):
        return [r['id'] for r in StorageService.search_records(
            SimpleNamespace(index=index), query, limit)]

    assert results('今天要开心') == [exact, fuzzy]
    assert results('今天要开心', 1) == [exact]
    assert results('今天') == [exact]
    assert not results('今天要高兴')
    for query, rid in [('maomao', named), ('mm', named), ('kaifan', named_file),
                       ('kf', named_file), ('moyu', tagged), ('my', tagged),
                       ('changyong', categorized), ('cy', categorized)]:
        assert results(query) == [rid]

    assert index.ocr_info(fuzzy)['text'] == '今微天風要很開舒心服'


def test_two_column_hints_do_not_turn_into_unordered_search():
    from services.search_text import search_projection, search_query

    projection = search_projection(ocr_text='今微天風要很開舒心服')
    assert search_query('今天要开心微风很舒服').rank(projection) == 2
    assert search_query('微风很舒服今天要开心').rank(projection) == 2
    assert search_query('今天天要开心').rank(projection) is None
    assert search_query('开心服风').rank(projection) is None
    assert search_query('今微').rank(projection) == 0
    assert search_query('今风').rank(projection) is None
