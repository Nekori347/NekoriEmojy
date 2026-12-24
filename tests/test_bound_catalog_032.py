"""Catalog-bound delivery, real source files; no OS input or native clipboard."""
from pathlib import Path

import pytest

from services.library_index import LibraryIndex
from services.resource_availability import ResourceAvailability
from services.send_target import SendResult
from test_send_delivery_transactions import transaction, install_real_catalog, assert_payloads


def test_known_delivery_never_uses_generic_resource_lookup(transaction, monkeypatch):
    t = transaction
    path = t.path('a')
    index, identity = install_real_catalog(t, path)

    def unused_generic_lookup(*args, **kwargs):
        raise AssertionError('known ID delivery must not depend on unbound resource lookup')

    monkeypatch.setattr(type(index), 'resource', unused_generic_lookup)
    t.service.send(path, t.clipboard, t.storage,
                   lambda r: t.outcomes.append((r, t.service.last_outcome.reason)),
                   expected_resource_id=identity, expected_library=index)
    t.until(lambda: t.outcomes and not t.service.busy)
    assert t.outcomes == [(SendResult.SENT, 'input_submitted')]
    assert_payloads(t.seen, [path])
    assert t.kept == [path]


@pytest.mark.parametrize('path_case', ['different_resource', 'outside_library'])
def test_known_delivery_does_not_accept_other_path(transaction, tmp_path, path_case):
    t = transaction
    root = tmp_path / 'catalog'
    root.mkdir()
    registered = root / 'a.png'
    Path(t.path('a')).replace(registered)
    index, identity = install_real_catalog(t, registered)
    other = Path(t.path('b'))
    if path_case == 'different_resource':
        p = root / 'b.png'
        other.replace(p)
        index.register(p)
        other = p
    t.service.send(str(other), t.clipboard, t.storage,
                   lambda r: t.outcomes.append((r, t.service.last_outcome.reason)),
                   expected_resource_id=identity, expected_library=index)
    t.until(lambda: t.outcomes and not t.service.busy)
    assert t.outcomes == [(SendResult.CANCELLED, 'resource_changed')]
    assert not t.seen and not t.kept


def test_path_index_migration_preserves_records_and_uses_index(tmp_path):
    index = LibraryIndex(tmp_path)
    first = tmp_path / 'MiXeD.png'
    first.write_bytes(b'sample')
    index.register(first)
    original = index.resource(first)
    with index.connect(search=False) as db:
        db.execute('DROP INDEX IF EXISTS resource_relative_path_nocase')
    reopened = LibraryIndex(tmp_path)
    assert reopened.resource_by_id(original['id']) == original
    assert reopened.resource(tmp_path / 'mixed.png')['id'] == original['id']
    with reopened.connect(search=False) as db:
        details = [row[3] for row in db.execute('EXPLAIN QUERY PLAN SELECT * FROM resources '
                    'WHERE relative_path=? COLLATE NOCASE ORDER BY rowid LIMIT 1', ('unused',))]
    assert any('SEARCH resources USING INDEX resource_relative_path_nocase' in d for d in details)


def test_ambiguous_casefold_binding_is_not_accepted(transaction):
    t = transaction
    path = t.path('a')
    index, identity = install_real_catalog(t, path)
    with index.connect() as db:
        db.execute("INSERT INTO resources(id,filename,relative_path,display_name,library_added_seq) "
                   "VALUES('duplicate','A.png','A.png','other',999999)")
    # A malformed catalogue may contain case-colliding rows. The generic
    # legacy lookup remains deterministic; both known sends must fail closed.
    assert index.resource(path)['id'] == identity
    for expected in (identity, 'duplicate'):
        t.service.send(path, t.clipboard, t.storage,
                       lambda r: t.outcomes.append((r, t.service.last_outcome.reason)),
                       expected_resource_id=expected, expected_library=index)
    t.until(lambda: len(t.outcomes) == 2 and not t.service.busy)
    assert t.outcomes == [(SendResult.CANCELLED, 'resource_changed')] * 2
    assert not t.seen and not t.kept
