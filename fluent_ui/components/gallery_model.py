"""Lightweight ordered entries; no QWidget, thumbnail or view ownership."""
from dataclasses import dataclass
from difflib import SequenceMatcher
from services.library_index import ROOT


def entry_id(entry):
    return f"{entry['kind']}:{entry['id']}"


def occurrence_id(entry):
    return entry_id(entry), entry.get('_parent', '')


@dataclass(frozen=True)
class GalleryStatistics:
    counts: dict | None = None
    global_tags: dict | None = None
    scope_tags: dict | None = None

    def ready(self, scope, need_counts):
        return (self.global_tags is not None and (scope is None or self.scope_tags is not None)
                and (not need_counts or self.counts is not None))


class GalleryEntryModel:
    def __init__(self, storage):
        self.storage = storage
        self.direct = {}
        self.snapshots = {}
        self._view_epochs = {}
        self._search_snapshot_epoch = None
        self.projected = {}
        self.animation = {}
        self._location_stamps = {}
        self._statistics_epoch = None
        self._statistics_counts = None
        self._statistics_global = None
        self._statistics_scopes = {}

    def bind_projection(self, entries):
        """Index occurrences only when the logical projection changes."""
        self.projected = {}
        for index,entry in enumerate(entries):
            key=entry['path'] if entry['kind']=='resource' else entry['id']
            self.projected.setdefault(key,[]).append((index,entry))

    def selected_entries(self, keys, parents):
        chosen=[]
        for key in keys:
            occurrences=self.projected.get(key,())
            if occurrences:
                chosen.append(next((item for item in occurrences if item[1]['_parent']==parents.get(key)),occurrences[0]))
        return [entry for _,entry in sorted(chosen,key=lambda item:item[0])]

    def entries_of(self, parent):
        if parent not in self.direct:
            self.direct[parent] = self.storage.entries_of(parent)
        return self.direct[parent]

    def location_cache(self, index, revision):
        epoch = index, revision
        return {parent: rows for parent, rows in self.direct.items()
                if self._location_stamps.get(parent) == epoch}

    def accept_location(self, index, revision, direct):
        # Only a catalog commit invalidates ordered rows. Search text and
        # successful-use history have independent consumers.
        self.direct.update(direct)
        for parent in direct:
            self._location_stamps[parent] = index, revision

    def read_location(self, location, scope, expanded, cached):
        """Read only the ordered rows needed by the requested projection."""
        direct = {}
        def read(parent):
            if parent in direct:
                return
            rows = cached.get(parent)
            direct[parent] = rows if rows is not None else self.storage.entries_of(parent)
            for row in direct[parent]:
                if row['kind'] == 'node' and row['id'] in expanded:
                    read(row['id'])
        read(scope)
        if location not in direct:
            direct[location] = self.storage.entries_of(location)
        return direct

    def statistics_seed(self, index, revision, scope):
        epoch = index, revision
        if self._statistics_epoch != epoch:
            self._statistics_epoch = epoch
            self._statistics_counts = self._statistics_global = None
            self._statistics_scopes.clear()
        tags = self._statistics_global if scope == ROOT else self._statistics_scopes.get(scope)
        return GalleryStatistics(self._statistics_counts, self._statistics_global, tags)

    def read_statistics(self, scope, need_counts, seed):
        """Read derived sidebar values on the separate statistics worker."""
        counts = seed.counts
        tags = seed.global_tags
        scoped = seed.scope_tags
        if need_counts and counts is None:
            counts = self.storage.subtree_resource_counts()
        if tags is None:
            tags = self.storage.tag_usage()
        if scope == ROOT:
            scoped = tags
        elif scope is not None and scoped is None:
            scoped = self.storage.tag_usage(node_id=scope)
        return GalleryStatistics(counts, tags, scoped)

    def accept_statistics(self, index, revision, scope, statistics):
        self.statistics_seed(index, revision, scope)
        if statistics.counts is not None:
            self._statistics_counts = statistics.counts
        self._statistics_global = statistics.global_tags
        if scope is not None and scope != ROOT:
            self._statistics_scopes[scope] = statistics.scope_tags

    def remember_view(self, signature, entries, position, epoch=None):
        self.snapshots.pop(signature, None)
        self.snapshots[signature] = (list(entries), position)
        self._view_epochs[signature] = epoch
        if len(self.snapshots) > 24:
            oldest = next(iter(self.snapshots))
            del self.snapshots[oldest]
            self._view_epochs.pop(oldest, None)

    def location_snapshot(self, signature, epoch):
        saved = self.snapshots.get(signature)
        if saved is None:
            return None
        entries, position = saved
        return (entries if epoch == self._view_epochs.get(signature) else None), position

    def validate_search_snapshots(self, index):
        epoch = index, index.search_revision
        if epoch != self._search_snapshot_epoch:
            self._search_snapshot_epoch = epoch
            for signature, (_, position) in self.snapshots.items():
                if signature[1]:
                    self.snapshots[signature] = (None, position)

    def invalidate_projections(self, *, lens=None):
        for signature, (_, position) in self.snapshots.items():
            if lens is None or (signature[-1] == lens and not signature[1]):
                self.snapshots[signature] = (None, position)

    def invalidate(self):
        self.direct.clear()
        self._location_stamps.clear()
        self.animation.clear()
        self.invalidate_projections()

    def sync(self, parents=None, paths=(), *, nodes=None, counts=None, partial_counts=False):
        """Read ordered identities, fetching resource records only when changed.

        Existing records survive insertion/removal/order changes. A Tag edit
        supplies its paths and doesn't query membership at all.
        """
        self.invalidate_projections()
        changed = {record['id']: record for record in self.storage.index.resource_records(paths)} if paths else {}
        for identity in self.animation.keys() & changed.keys():
            self.animation[identity] = self.storage.index.animation_attribute(changed[identity])
        # An explicitly empty parent set updates fields, not membership.
        # Visible child counts are unchanged and need no library-wide scan.
        if counts is None and (parents is None or parents):
            counts = self.storage.node_counts()
        nodes = self.storage.index.nodes() if nodes is None else nodes
        node_records = {node['id']: node for node in nodes}
        for parent in self.direct.keys() - node_records.keys() - {ROOT}:
            self.direct.pop(parent)
            self._location_stamps.pop(parent, None)
        for parent in list(self.direct):
            old = self.direct[parent]
            records = {entry_id(e): e for e in old}
            order = (self.storage.index.content(parent) if parents is None or parent in parents
                     else [{'kind': e['kind'], 'id': e['id'], 'position': e['position']} for e in old])
            updated = []
            for item in order:
                previous = records.get(entry_id(item))
                if item['kind'] == 'resource':
                    record = changed.get(item['id'])
                    if previous is None and record is None:
                        record = self.storage.index.resource_by_id(item['id'])
                    if record is not None:
                        value = dict(kind='resource', id=record['id'], name=record['display_name'],
                                     path=self.storage.index.absolute_path(record), status=record['status'],
                                     tags=record['tags'], resource=record, position=item['position'])
                    elif previous is not None:
                        value = previous if previous['position'] == item['position'] else dict(previous, position=item['position'])
                    else:
                        continue
                else:
                    record = node_records.get(item['id'])
                    if record is None:
                        continue
                    if previous is not None and (counts is None or
                            (partial_counts and record['id'] not in counts)):
                        children, total = previous['children'], previous['total']
                    else:
                        stats = (counts or {}).get(record['id'], {})
                        if previous is None and partial_counts and not stats:
                            stats = self.storage.node_counts((record['id'],))[record['id']]
                        children, total = stats.get('children', 0), stats.get('resources', 0)
                    value = dict(kind='node', id=record['id'], name=record['name'], icon=record['icon'],
                                 children=children, total=total,
                                 node=record, position=item['position'])
                updated.append(value)
            self.direct[parent] = updated
        return node_records

    @staticmethod
    def patch(entries, incoming):
        """Splice changed identity ranges; metadata-only edits never relayout."""
        before = [occurrence_id(e) for e in entries]
        after = [occurrence_id(e) for e in incoming]
        first = len(entries)
        if before != after:
            operations = SequenceMatcher(None, before, after, autojunk=False).get_opcodes()
            for tag, i, j, a, b in reversed(operations):
                if tag != 'equal':
                    entries[i:j] = incoming[a:b]
                    first = min(first, i)
        for i, value in enumerate(incoming):
            if entries[i] != value:
                if any(entries[i].get(k) != value.get(k) for k in ('_depth', '_source_label')):
                    first = min(first, i)
                entries[i] = value
        return first

    def patch_normal(self, entries, root, expanded):
        """Keep entry objects; edit only changed ranges in the mixed stream."""
        from services.library_index import ROOT
        desired = []
        records = {}
        def visit(parent, depth):
            for value in self.entries_of(parent):
                if parent == ROOT and value['kind'] == 'node':
                    continue
                key = (entry_id(value), parent)
                desired.append(key)
                records[key] = value, depth
                if value['kind'] == 'node' and value['id'] in expanded:
                    visit(value['id'], depth+1)
        visit(root, 0)
        before = [occurrence_id(e) for e in entries]
        first = len(entries)
        for tag, i, j, a, b in reversed(SequenceMatcher(None, before, desired, autojunk=False).get_opcodes()):
            if tag != 'equal':
                entries[i:j] = [dict(records[key][0], _parent=key[1], _depth=records[key][1])
                                for key in desired[a:b]]
                first = min(first, i)
        for entry in entries:
            value, depth = records[occurrence_id(entry)]
            entry.update(value)
            entry['_depth'] = depth
        return first


def project_gallery(storage, entries_of, content_node, keyword, search_scope,
                    filter_state, active_tags, expanded, content_sort, root_label):
    """Pure row projection. No access to view or widget state from a read worker."""
    from services.resource_sort import ResourceSort
    from services.search_text import search_query
    query = search_query(keyword)
    keyword = query.text
    projections = storage.index.search_projections() if keyword else {}
    member_rows = storage.index.memberships() if keyword or filter_state.unclassified else ()
    classified = {row['resource_id'] for row in member_rows} if filter_state.unclassified else set()
    def matches(entry):
        if not active_tags and not filter_state.is_active():
            return True
        tags = set(storage.parse_tags(entry['tags'])) if active_tags or filter_state.no_tag else set()
        return active_tags.issubset(tags) and matches_filter(
            filter_state, storage, entry, tags, entry['id'] in classified)
    def collect(parent, depth):
        result = []
        for original in entries_of(parent):
            entry = dict(original, _parent=parent, _depth=depth)
            if entry['kind'] == 'resource' and not matches(entry):
                continue
            if parent == ROOT and entry['kind'] == 'node':
                continue
            result.append(entry)
            if entry['kind'] == 'node' and entry['id'] in expanded:
                result.extend(collect(entry['id'], depth+1))
        return result
    if not keyword:
        return ResourceSort(content_sort).project(collect(content_node, 0))
    search_node = ROOT if search_scope == 'all' else content_node
    scope = ({n['id'] for n in storage.index.subtree(search_node)} | {search_node}
             if search_node != ROOT else set())
    memberships = {}
    for member in member_rows:
        if search_node == ROOT or member['node_id'] in scope:
            memberships.setdefault(member['resource_id'], []).append(member['node_id'])
    # One pass over the (small) node tree instead of a per-hit ancestor
    # walk, which opened a database connection for every result row.
    node_paths = {row['id']: row['path'] for row in storage.node_choice_rows()}
    result = []
    ranks = {}
    for original in entries_of(ROOT):
        if original['kind'] != 'resource' or not matches(original):
            continue
        rank = query.rank(projections.get(original['id']))
        if rank is None:
            continue
        ranks[original['id']] = rank
        parents = memberships.get(original['id'], [])
        if search_node != ROOT and not parents:
            continue
        parent = ROOT if search_node == ROOT else (content_node if content_node in parents else parents[0])
        names = [node_paths[p] for p in parents if p in node_paths]
        source_label = ' · '.join(names) if names else root_label
        result.append(dict(original, _parent=parent, _depth=0, _source_label=source_label, _unclassified_source=not parents))
    return sorted(ResourceSort(content_sort).project(result), key=lambda entry: ranks[entry['id']])


def matches_filter(state, storage, entry, tags, classified):
    if not state.is_active():
        return True
    if state.no_tag and tags:
        return False
    if state.unclassified and classified:
        return False
    if state.missing:
        return entry["status"] == "missing"
    animated = storage.is_animated(entry["path"])
    if state.is_gif and not state.is_static and not animated:
        return False
    if state.is_static and not state.is_gif and animated:
        return False
    return True

