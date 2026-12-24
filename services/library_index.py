"""The authoritative library catalog. No Qt dependency and no image decoding.

Stable IDs describe resources and recursive nodes. Content entries are both
membership and manual position: resources and direct children share one order.
ROOT is a virtual library view, never a user category.
"""
import json
import os
import sqlite3
import uuid
from concurrent.futures import CancelledError
from threading import Lock, RLock
import math
from contextlib import contextmanager
from pathlib import Path
from weakref import WeakValueDictionary

ROOT = "__library__"
SCHEMA_VERSION = 3
# Storage keys are not UI ordinals. Leave room between committed entries so a
# sequential import can fill one ordinal gap without moving the entire suffix.
_POSITION_GAP = 1024
_DAY_NS = 86_400 * 1_000_000_000


class SortTargetChanged(ValueError):
    """Selected occurrence or destination vanished while waiting to commit."""


def _usage_decay(elapsed_ns, days):
    return 2.0 ** (-max(0, elapsed_ns) / (days * _DAY_NS))


def _usage_score(short, long, elapsed_ns):
    return 2 * math.log1p(short * _usage_decay(elapsed_ns, 3)) + math.log1p(
        long * _usage_decay(elapsed_ns, 30))


_ANIMATION_UNKNOWN = """status='normal' AND CASE WHEN json_valid(metadata_json)
    THEN NOT COALESCE(json_extract(metadata_json,'$.animation.v')=1 AND
                      json_type(metadata_json,'$.animation.animated') IN ('true','false'),0)
    ELSE 1 END"""


class StaleTagDrop(ValueError):
    """The queued edit no longer matches the tag or scope the user chose."""


class CategoryPromotionConflict(ValueError):
    """A promoted child name is already occupied by a surviving sibling."""


class ResourceBinding:
    """In-flight consumers can observe media changes without opening the database."""
    def __init__(self):
        self._publication_gate = RLock()
        self.state = (0, 0)  # attempt number, writes in progress

    @contextmanager
    def publication(self, captured):
        # Never hold this across storage IO or database work. A writer which
        # began first invalidates the offer; a writer which begins second
        # cannot change the immutable file already offered to the receiver.
        with self._publication_gate:
            yield self.unchanged(captured)

    @contextmanager
    def changing(self):
        with self._publication_gate:
            generation, writers = self.state
            self.state = generation + 1, writers + 1
        try:
            yield
        finally:
            with self._publication_gate:
                generation, writers = self.state
                self.state = generation, writers - 1

    def unchanged(self, captured):
        return captured[1] == 0 and self.state == captured


class LibraryIndex:
    def __init__(self, root):
        self._revision_lock = Lock()
        self._binding_lock = Lock()
        self._bindings = WeakValueDictionary()
        self.catalog_revision = self.search_revision = self.recent_revision = 0
        self._search_projections = {}
        self._search_snapshot = None
        self.root = Path(root).expanduser().resolve()
        from services.backup_activity import activity_for
        self.backup_activity = activity_for(self.root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.path = self.root / "index.sqlite3"
        with self.connect(create=True) as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version not in (0, 1, 2, SCHEMA_VERSION):
                raise ValueError(f"Unsupported library schema: {version}")
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS resources (
                    id TEXT PRIMARY KEY, filename TEXT NOT NULL UNIQUE,
                    relative_path TEXT NOT NULL UNIQUE, display_name TEXT NOT NULL,
                    tags TEXT NOT NULL DEFAULT '', ocr_text TEXT NOT NULL DEFAULT '',
                    metadata_json TEXT NOT NULL DEFAULT '{}',
                    status TEXT NOT NULL DEFAULT 'normal' CHECK(status IN ('normal','missing')),
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                -- Non-unique: the old binary uniqueness contract is retained.
                -- This exactly matches the shared absolute-path lookup below.
                CREATE INDEX IF NOT EXISTS resource_relative_path_nocase
                    ON resources(relative_path COLLATE NOCASE);
                CREATE TABLE IF NOT EXISTS nodes (
                    id TEXT PRIMARY KEY, parent_id TEXT REFERENCES nodes(id),
                    name TEXT NOT NULL, icon TEXT NOT NULL DEFAULT '',
                    UNIQUE(parent_id, name)
                );
                CREATE TABLE IF NOT EXISTS content (
                    parent_id TEXT NOT NULL REFERENCES nodes(id) ON DELETE CASCADE,
                    resource_id TEXT REFERENCES resources(id) ON DELETE CASCADE,
                    node_id TEXT REFERENCES nodes(id) ON DELETE CASCADE,
                    position INTEGER NOT NULL,
                    CHECK((resource_id IS NULL) != (node_id IS NULL)),
                    UNIQUE(parent_id, resource_id), UNIQUE(node_id)
                );
                CREATE INDEX IF NOT EXISTS content_order ON content(parent_id, position);
                CREATE INDEX IF NOT EXISTS content_resource ON content(resource_id);
                CREATE TABLE IF NOT EXISTS recent (
                    resource_id TEXT PRIMARY KEY REFERENCES resources(id) ON DELETE CASCADE,
                    used_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS resource_usage (
                    resource_id TEXT PRIMARY KEY REFERENCES resources(id) ON DELETE CASCADE,
                    short_score REAL NOT NULL,
                    long_score REAL NOT NULL,
                    updated_at INTEGER NOT NULL,
                    use_count INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS library_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS resource_unseen (
                    resource_id TEXT PRIMARY KEY REFERENCES resources(id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS task_checkpoints (
                    task_id TEXT NOT NULL, unit_id TEXT NOT NULL, kind TEXT NOT NULL,
                    payload TEXT NOT NULL, PRIMARY KEY(task_id,unit_id)
                );
            """)
            db.execute("INSERT OR IGNORE INTO nodes(id,name) VALUES (?,?)", (ROOT, "Library"))
            db.execute("INSERT OR IGNORE INTO library_meta VALUES ('library_id',?)", (uuid.uuid4().hex,))
            # The first v0.2.9 Demo could preserve heat before the exact tally
            # existed. Keep those rows; counts start at zero rather than infer
            # nonexistent history from rounded, decayed scores.
            usage_columns = {row['name'] for row in db.execute('PRAGMA table_info(resource_usage)')}
            if 'use_count' not in usage_columns:
                db.execute('ALTER TABLE resource_usage ADD COLUMN use_count INTEGER NOT NULL DEFAULT 0')
            columns = {row['name'] for row in db.execute('PRAGMA table_info(resources)')}
            if 'ocr_state_json' not in columns:
                db.execute("ALTER TABLE resources ADD COLUMN ocr_state_json TEXT NOT NULL DEFAULT '{}'")
            if 'library_added_seq' not in columns:
                db.execute('ALTER TABLE resources ADD COLUMN library_added_seq INTEGER')
            # Best-effort history only. Same-second imports use the stable ID.
            next_seq = db.execute('SELECT COALESCE(MAX(library_added_seq),0) FROM resources').fetchone()[0]
            for row in db.execute('SELECT id FROM resources WHERE library_added_seq IS NULL '
                                  'ORDER BY created_at ASC, id ASC').fetchall():
                next_seq += 1
                db.execute('UPDATE resources SET library_added_seq=? WHERE id=?', (next_seq, row['id']))
            db.execute('CREATE UNIQUE INDEX IF NOT EXISTS resource_added_seq ON resources(library_added_seq)')
            db.execute(f'CREATE INDEX IF NOT EXISTS resources_pending_animation ON resources(id) WHERE {_ANIMATION_UNKNOWN}')
            db.execute("INSERT INTO library_meta VALUES ('next_resource_seq',?) "
                       "ON CONFLICT(key) DO UPDATE SET value=MAX(CAST(value AS INTEGER),CAST(excluded.value AS INTEGER))",
                       (str(next_seq + 1),))
            db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")

    @contextmanager
    def connect(self, *, search=True, create=False, change='catalog'):
        """Publish only the projections affected by a committed change.

        The default is conservative: new/renamed/retagged/moved/removed
        resources affect membership, keyword results and recent row display.
        OCR changes only searchable text; send history only recent ordering.
        Existing search=False transactions hold auxiliary state, not projections.
        """
        if change not in ('catalog', 'text', 'history'):
            raise ValueError(f'Unknown index change: {change}')
        activity = self.backup_activity
        db = sqlite3.connect(self.path.as_uri() + ('?mode=rwc' if create else '?mode=rw'), uri=True, timeout=30)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        writing=False
        if activity.tracking:
            def trace(sql):
                nonlocal writing
                if not writing and sql.lstrip().split(None,1)[0].upper() in {'INSERT','UPDATE','DELETE','REPLACE','CREATE','ALTER','DROP'}:
                    writing=True;activity.writer(True)
            db.set_trace_callback(trace)
        try:
            with db:
                yield db
            if search and db.total_changes:
                self._advance_revisions(change)
        finally:
            db.close()
            if writing:activity.writer(False)

    def _advance_revisions(self, change):
        with self._revision_lock:
            if change == 'catalog':
                self.catalog_revision += 1
            if change != 'history':
                self.search_revision += 1
            if change != 'text':
                self.recent_revision += 1

    def watch_resource_binding(self, resource_id):
        # Entries exist only while a sender or writer holds a strong reference.
        with self._binding_lock:
            return self._bindings.setdefault(resource_id, ResourceBinding())

    @contextmanager
    def changing_resource_binding(self, resource_id):
        """Cover a delete, rebind or replacement, including storage commit/rollback."""
        binding = self.watch_resource_binding(resource_id)
        with binding.changing():
            yield

    @staticmethod
    def increment_usage(db, resource_id, used_at):
        # The caller already holds the recent-write transaction. An older event
        # contributes its decayed impulse without moving the reference time back.
        previous = db.execute(
            'SELECT short_score,long_score,updated_at FROM resource_usage WHERE resource_id=?',
            (resource_id,)).fetchone()
        if previous is None:
            short = long = 1.0
            updated_at = used_at
        else:
            updated_at = max(previous['updated_at'], used_at)
            short = (previous['short_score'] * _usage_decay(updated_at - previous['updated_at'], 3)
                     + _usage_decay(updated_at - used_at, 3))
            long = (previous['long_score'] * _usage_decay(updated_at - previous['updated_at'], 30)
                    + _usage_decay(updated_at - used_at, 30))
        db.execute(
            'INSERT INTO resource_usage(resource_id,short_score,long_score,updated_at,use_count) VALUES (?,?,?,?,1) '
            'ON CONFLICT(resource_id) DO UPDATE SET short_score=excluded.short_score,long_score=excluded.long_score, '
            'updated_at=excluded.updated_at,use_count=resource_usage.use_count+1',
            (resource_id, short, long, updated_at))

    def frequent_records(self, limit, now_ns):
        if limit <= 0:
            return []
        with self.connect() as db:
            db.create_function('usage_rank', 3, lambda short, long, timestamp:
                               _usage_score(short, long, now_ns - timestamp))
            # Start with counted rows rather than scanning the entire catalog.
            rows = db.execute(
                "SELECT r.* FROM resource_usage u CROSS JOIN resources r ON r.id=u.resource_id "
                "WHERE r.status='normal' ORDER BY usage_rank(u.short_score,u.long_score,u.updated_at) "
                "DESC,u.updated_at DESC,u.resource_id ASC LIMIT ?", (limit,))
            return [dict(row) for row in rows]

    def relative_path(self, path):
        # Resolve junctions as well as '..'; the library never owns outside files.
        return Path(path).resolve().relative_to(self.root).as_posix()

    def absolute_path(self, resource):
        """Absolute path of a stored resource, resolved without a syscall.

        Path.resolve() asks the filesystem for the real path of every component,
        and this runs once per rendered card and once per search hit: on a
        three-thousand-resource library that alone cost seconds of start-up and
        search time. relative_path() already stores a normalised,
        library-relative path, so a lexical join is both cheaper and sufficient;
        the containment check below stays lexical for the same reason.
        """
        root = str(self.root)
        path = os.path.normpath(os.path.join(root, resource["relative_path"]))
        folded_root = os.path.normcase(root)
        folded = os.path.normcase(path)
        if folded != folded_root and not folded.startswith(folded_root + os.sep):
            raise ValueError(f"资源路径超出资源库范围: {resource['relative_path']}")
        return folded

    def resources(self):
        with self.connect() as db:
            return [dict(r) for r in db.execute("SELECT r.* FROM content c JOIN resources r "
                    "ON c.resource_id=r.id WHERE c.parent_id=? ORDER BY c.position", (ROOT,))]

    def resource(self, value):
        with self.connect() as db:
            row = self._resource_row(db, value)
            return dict(row) if row else None

    def preview_snapshot(self, value):
        """Resource and ordered category labels from one read transaction."""
        with self.connect(search=False) as db:
            db.execute('BEGIN')
            row = self._resource_row(db, value)
            if row is None:
                return None, ()
            categories = []
            for (parent,) in db.execute(
                    'SELECT parent_id FROM content WHERE resource_id=? AND parent_id!=?',
                    (row['id'], ROOT)):
                trail, visited = [], set()
                while parent and parent != ROOT and parent not in visited:
                    visited.add(parent)
                    node = db.execute(
                        'SELECT n.name,n.parent_id,c.position FROM nodes n JOIN content c '
                        'ON c.node_id=n.id WHERE n.id=?', (parent,)).fetchone()
                    if node is None:
                        break
                    trail.append((node['position'], node['name'].replace('%', '%25').replace('/', '%2F')))
                    parent = node['parent_id']
                if trail and parent == ROOT:
                    ordered = tuple(reversed(trail))
                    categories.append((tuple(i for i, _ in ordered), ' / '.join(n for _, n in ordered)))
            return dict(row), tuple(label for _, label in sorted(categories))

    def resource_path_ids(self, paths):
        """A narrow scan snapshot; not one legacy-path lookup per result."""
        from services.resource_identity import source_path_key
        wanted = {source_path_key(path) for path in paths}
        with self.connect() as db:
            return {key: row['id'] for row in db.execute('SELECT id, relative_path FROM resources')
                    if (key := source_path_key(self.root / row['relative_path'])) in wanted}

    def resource_ids(self, values):
        """Resolve one batch through a single catalog connection."""
        with self.connect() as db:
            return [row['id'] if (row := self._resource_row(db, value)) else None for value in values]

    def resource_records(self, values):
        """Read a changed batch using the existing identity rules, one connection."""
        with self.connect() as db:
            return [dict(row) for value in values if (row := self._resource_row(db, value)) is not None]

    def _resource_row(self, db, value):
        row = db.execute("SELECT * FROM resources WHERE id=? OR filename=?", (str(value), str(value))).fetchone()
        if row is None and Path(value).is_absolute():
            try:
                relative = self.relative_path(value)
            except ValueError:
                return None
            row = db.execute("SELECT * FROM resources WHERE relative_path=? COLLATE NOCASE "
                             "ORDER BY rowid LIMIT 1", (relative,)).fetchone()
        return row

    def bound_resource_record(self, resource_id, path):
        """Minimal record for an already identified resource at an action path.

        Keep real-path containment and case semantics. A malformed catalogue
        with two case-colliding physical paths is not an unambiguous binding.
        The primary key selects the known row; the matching NOCASE index makes
        the collision guard a bounded probe instead of a catalogue scan.
        No cached row survives between action boundaries.
        """
        if not Path(path).is_absolute():
            # Preserve the legacy filename/ID alias contract for non-absolute
            # callers; normal gallery and quick-panel delivery uses full paths.
            record = self.resource(path)
            if record is None or record['id'] != str(resource_id):
                return None
            return {key: record[key] for key in ('id', 'relative_path', 'status')}
        try:
            relative = self.relative_path(path)
        except ValueError:
            return None
        with self.connect(search=False) as db:
            row = db.execute(
                'SELECT r.id,r.relative_path,r.status FROM resources r '
                'WHERE r.id=? AND r.relative_path=? COLLATE NOCASE '
                'AND NOT EXISTS (SELECT 1 FROM resources other '
                'WHERE other.relative_path=r.relative_path COLLATE NOCASE AND other.id<>r.id)',
                (str(resource_id), relative)).fetchone()
            return dict(row) if row else None

    def resource_by_id(self, resource_id):
        with self.connect() as db:
            row = db.execute("SELECT * FROM resources WHERE id=?", (str(resource_id),)).fetchone()
            return dict(row) if row else None

    def node(self, node_id):
        with self.connect() as db:
            row = db.execute("SELECT * FROM nodes WHERE id=?", (str(node_id),)).fetchone()
            return dict(row) if row else None

    def node_path(self, node_id, *, nodes=None):
        """Ancestors from the library root down to this node; ROOT itself is excluded."""
        chain = []
        current = str(node_id)
        from contextlib import nullcontext
        with self.connect() if nodes is None else nullcontext() as db:
            seen = set()
            while current and current != ROOT and current not in seen:
                seen.add(current)
                row = (db.execute("SELECT id,parent_id,name,icon FROM nodes WHERE id=?", (current,)).fetchone()
                       if nodes is None else nodes.get(current))
                if row is None:
                    break
                chain.append(dict(row))
                current = row["parent_id"]
        chain.reverse()
        return chain

    def child_nodes(self, parent_id=ROOT):
        with self.connect() as db:
            return [dict(r) for r in db.execute(
                "SELECT n.*, c.position FROM content c JOIN nodes n ON c.node_id=n.id "
                "WHERE c.parent_id=? ORDER BY c.position", (parent_id or ROOT,))]

    def entries(self, parent_id=ROOT):
        """Direct content of one node: interleaved resources and child nodes in manual order."""
        parent_id = parent_id or ROOT
        with self.connect() as db:
            db.execute("BEGIN")
            result = []
            for record in db.execute(
                    "SELECT r.*, c.position AS content_position FROM content c "
                    "JOIN resources r ON c.resource_id=r.id WHERE c.parent_id=?", (parent_id,)):
                resource = dict(record)
                result.append({"kind": "resource", "position": resource.pop("content_position"),
                               "record": resource})
            for record in db.execute(
                    "SELECT n.*, c.position AS content_position, "
                    "SUM(child.resource_id IS NOT NULL) AS resource_count, "
                    "SUM(child.node_id IS NOT NULL) AS child_count "
                    "FROM content c JOIN nodes n ON c.node_id=n.id "
                    "LEFT JOIN content child ON child.parent_id=n.id "
                    "WHERE c.parent_id=? GROUP BY n.id, c.position", (parent_id,)):
                node = dict(record)
                result.append({"kind": "node", "position": node.pop("content_position"),
                               "resource_count": node.pop("resource_count"),
                               "child_count": node.pop("child_count"), "record": node})
        result.sort(key=lambda entry: entry["position"])
        for position, entry in enumerate(result):
            entry["position"] = position
        return result

    def subtree(self, node_id=ROOT):
        """All descendants of a node as a flat list with depth, used by packages."""
        node_id = node_id or ROOT
        with self.connect() as db:
            rows = db.execute("WITH RECURSIVE tree(id, depth) AS (SELECT ?, 0 UNION ALL "
                "SELECT n.id, t.depth + 1 FROM nodes n JOIN tree t ON n.parent_id=t.id) "
                "SELECT n.id, n.parent_id, n.name, n.icon, t.depth FROM tree t JOIN nodes n ON n.id=t.id "
                "WHERE n.id!=? ORDER BY t.depth", (node_id, ROOT)).fetchall()
            return [dict(r) for r in rows]

    def memberships(self):
        """Every (resource, node, position) relation that lives under a user category."""
        with self.connect() as db:
            return [dict(r) for r in db.execute(
                "SELECT c.parent_id AS node_id, c.resource_id, c.position FROM content c "
                "WHERE c.resource_id IS NOT NULL AND c.parent_id!=? ORDER BY c.parent_id, c.position", (ROOT,))]

    @staticmethod
    def _entries(db, parent):
        return [("resource", r[0]) if r[0] else ("node", r[1]) for r in db.execute(
            "SELECT resource_id,node_id FROM content WHERE parent_id=? ORDER BY position", (parent,))]

    @staticmethod
    def _write_order(db, parent, entries):
        db.execute("DELETE FROM content WHERE parent_id=?", (parent,))
        db.executemany("INSERT INTO content VALUES (?,?,?,?)", [(parent,
            item if kind == "resource" else None, item if kind == "node" else None, i)
            for i, (kind, item) in enumerate(entries)])

    @classmethod
    def _insert(cls, db, parent, kind, item, position=None):
        column = 'resource_id' if kind == 'resource' else 'node_id'
        exists = db.execute(f'SELECT 1 FROM content WHERE parent_id=? AND {column}=?',
                            (parent, item)).fetchone()
        if exists:
            # A move's ordinal is in the mixed stream without the moving
            # item. Leave every other membership in place.
            db.execute(f'DELETE FROM content WHERE parent_id=? AND {column}=?', (parent, item))
        if position is None:
            slot = db.execute('SELECT COALESCE(MAX(position)+?,0) FROM content WHERE parent_id=?',
                              (_POSITION_GAP, parent)).fetchone()[0]
        elif position <= 0:
            slot = db.execute('SELECT COALESCE(MIN(position)-?,0) FROM content WHERE parent_id=?',
                              (_POSITION_GAP, parent)).fetchone()[0]
        else:
            neighbors = db.execute('SELECT position FROM content WHERE parent_id=? '
                                   'ORDER BY position LIMIT 2 OFFSET ?', (parent, position-1)).fetchall()
            if len(neighbors) < 2:
                slot = db.execute('SELECT COALESCE(MAX(position)+?,0) FROM content WHERE parent_id=?',
                                  (_POSITION_GAP, parent)).fetchone()[0]
            else:
                previous, following = (row[0] for row in neighbors)
                slot = previous + 1
                if slot >= following:
                    # An old dense catalog can need a one-time shift for an
                    # interior gap. Reserve a batch of slots, not one.
                    tail = db.execute('SELECT COUNT(*) FROM content WHERE parent_id=? AND position>=?',
                                      (parent, following)).fetchone()[0]
                    if position < tail:
                        db.execute('UPDATE content SET position=position-? WHERE parent_id=? AND position<=?',
                                   (_POSITION_GAP, parent, previous))
                        slot -= _POSITION_GAP
                    else:
                        db.execute('UPDATE content SET position=position+? WHERE parent_id=? AND position>=?',
                                   (_POSITION_GAP, parent, following))
        db.execute('INSERT INTO content VALUES (?,?,?,?)',
                   (parent, item if kind == 'resource' else None,
                    item if kind == 'node' else None, slot))

    def register(self, path, display_name=None, *, library_added_seq=None, target=None, checkpoint=None,
                 duplicate=False, kept=False, mark_new=True, reposition_duplicate=False):
        relative = self.relative_path(path)
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            existing = db.execute("SELECT id FROM resources WHERE relative_path=?", (relative,)).fetchone()
            resource_id = existing[0] if existing else uuid.uuid4().hex
            if existing:
                if target is not None and reposition_duplicate:
                    entries = self._entries(db, target.parent_node)
                    slot = min(len(entries), max(0, target.insert_position or 0))
                    entry = ('resource', resource_id)
                    # Import targets describe a gap in the original mixed stream.
                    if entry in entries[:slot]:
                        slot -= 1
                    if entry not in entries or entries[slot] != entry:
                        self._insert(db, target.parent_node, 'resource', resource_id, slot)
                elif target is not None and not db.execute('SELECT 1 FROM content WHERE parent_id=? AND resource_id=?',
                                                         (target.parent_node, resource_id)).fetchone():
                    self._insert(db, target.parent_node, 'resource', resource_id, target.insert_position)
                if checkpoint:
                    from services.task_recovery import write_checkpoint
                    write_checkpoint(db, checkpoint, state='done', resource=resource_id, duplicate=duplicate, kept=kept)
                return resource_id
            filename = Path(path).name
            if db.execute("SELECT 1 FROM resources WHERE filename=?", (filename,)).fetchone():
                filename = resource_id + Path(path).suffix
            next_seq = int(db.execute("SELECT value FROM library_meta WHERE key='next_resource_seq'").fetchone()[0])
            seq = next_seq if library_added_seq is None else library_added_seq
            if not isinstance(seq, int) or isinstance(seq, bool) or seq < 1:
                raise ValueError('library_added_seq must be a positive integer')
            db.execute("INSERT INTO resources(id,filename,relative_path,display_name,library_added_seq) VALUES (?,?,?,?,?)",
                       (resource_id, filename, relative, display_name or Path(path).name, seq))
            if mark_new and getattr(self, 'track_new_resources', lambda: True)():
                db.execute('INSERT INTO resource_unseen VALUES (?)', (resource_id,))
            db.execute("UPDATE library_meta SET value=? WHERE key='next_resource_seq'", (str(max(next_seq, seq + 1)),))
            root_position = (target.insert_position if target is not None
                             and target.parent_node == ROOT and target.insert_position is not None
                             else 0)
            self._insert(db, ROOT, "resource", resource_id, root_position)
            if target is not None and target.parent_node != ROOT:
                self._insert(db, target.parent_node, 'resource', resource_id,
                             0 if target.insert_position is None else target.insert_position)
            if checkpoint:
                from services.task_recovery import write_checkpoint
                write_checkpoint(db, checkpoint, state='done', resource=resource_id, duplicate=duplicate, kept=kept)
            return resource_id

    def nodes(self):
        with self.connect() as db:
            return [dict(r) for r in db.execute("SELECT n.*,c.position FROM nodes n JOIN content c "
                "ON c.node_id=n.id WHERE n.id!=? ORDER BY c.position", (ROOT,))]

    def create_node(self, name, parent_id=ROOT, icon="", position=None, *, checkpoint=None, reuse=False, expected_library=None):
        name = name.strip()
        if not name:
            raise ValueError("Node name is required")
        node_id = uuid.uuid4().hex
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if expected_library is not None and not db.execute(
                    "SELECT 1 FROM library_meta WHERE key='library_id' AND value=?", (expected_library,)).fetchone():
                raise ValueError('目标图库已改变，无法安全继续')
            existing=db.execute('SELECT id FROM nodes WHERE parent_id=? AND name=?',(parent_id or ROOT,name)).fetchone() if reuse else None
            if existing:
                node_id=existing[0]
                if position is not None:self._insert(db,parent_id or ROOT,'node',node_id,position)
                if checkpoint:
                    from services.task_recovery import write_checkpoint
                    write_checkpoint(db,checkpoint,state='done',node=node_id)
                return node_id
            try:
                db.execute("INSERT INTO nodes VALUES (?,?,?,?)", (node_id, parent_id or ROOT, name, icon))
            except sqlite3.IntegrityError as exc:
                raise ValueError(f"Same-level node already exists: {name}") from exc
            self._insert(db, parent_id or ROOT, "node", node_id, position)
            if checkpoint:
                from services.task_recovery import write_checkpoint
                write_checkpoint(db, checkpoint, state='done', node=node_id)
        return node_id

    def update_node(self, node_id, *, name=None, icon=None, only_if_empty=False):
        if node_id == ROOT:
            raise ValueError("Cannot edit the library root")
        with self.connect() as db:
            if name is not None:
                if not name.strip():
                    raise ValueError("Node name is required")
                try:
                    db.execute("UPDATE nodes SET name=? WHERE id=?", (name.strip(), node_id))
                except sqlite3.IntegrityError as exc:
                    raise ValueError(f"Same-level node already exists: {name.strip()}") from exc
            if icon is not None:
                condition=" AND COALESCE(icon,'')=''" if only_if_empty else ""
                return bool(db.execute("UPDATE nodes SET icon=? WHERE id=?"+condition, (icon, node_id)).rowcount)

    def move_node(self, node_id, parent_id=ROOT, position=None, *, report_order=False):
        parent_id = parent_id or ROOT
        if node_id == ROOT:
            raise ValueError("Cannot move the library root")
        with self.connect() as db:
            if report_order:db.execute('BEGIN IMMEDIATE')
            old = db.execute("SELECT parent_id FROM nodes WHERE id=?", (node_id,)).fetchone()
            if old is None:
                raise KeyError(node_id)
            before=self._entries(db,parent_id) if report_order and (old[0] or ROOT)==parent_id else None
            descendants = {r[0] for r in db.execute("WITH RECURSIVE tree(id) AS (SELECT ? UNION ALL "
                "SELECT n.id FROM nodes n JOIN tree t ON n.parent_id=t.id) SELECT id FROM tree", (node_id,))}
            if parent_id in descendants:
                raise ValueError("A node cannot be moved into its own subtree")
            try:
                db.execute("UPDATE nodes SET parent_id=? WHERE id=?", (parent_id, node_id))
            except sqlite3.IntegrityError as exc:
                raise ValueError("Same-level node already exists at the destination") from exc
            db.execute("DELETE FROM content WHERE node_id=?", (node_id,))
            self._insert(db, parent_id, "node", node_id, position)
            if report_order:return before is not None and before!=self._entries(db,parent_id)

    def move_nodes(self, node_ids, parent_id=ROOT, position=None, *, report_parents=False,
                   anchor=None, after=False, cancelled=None):
        """Commit an ordered category block in one transaction and one order write per parent."""
        moving = list(dict.fromkeys(node_ids))
        parent_id = parent_id or ROOT
        if not moving or ROOT in moving:
            return (False, frozenset()) if report_parents else None
        with self.connect() as db:
            from services.index_transaction import begin_interactive
            begin_interactive(db, cancelled)
            parents = {row['id']: row['parent_id'] or ROOT for row in
                       db.execute('SELECT id,parent_id FROM nodes')}
            if any(node_id not in parents for node_id in moving):
                raise KeyError(next(node_id for node_id in moving if node_id not in parents))
            if parent_id not in parents:
                raise KeyError(parent_id)
            for node_id in moving:
                ancestor = parent_id
                while ancestor != ROOT:
                    if ancestor == node_id:
                        raise ValueError('A node cannot be moved into its own subtree')
                    ancestor = parents[ancestor]
            affected = {parents[node_id] for node_id in moving} | {parent_id}
            before = {key: self._entries(db, key) for key in affected}
            streams = dict(before)
            same_parent = all(parents[node_id] == parent_id for node_id in moving)
            selected = set(moving)
            for key in affected:
                streams[key] = [entry for entry in streams[key]
                                if not (entry[0] == 'node' and entry[1] in selected)]
            if anchor is not None:
                remaining = [identity for _, identity in streams[parent_id]]
                if anchor not in remaining:
                    raise SortTargetChanged('Sort destination changed')
                position = remaining.index(anchor) + int(after)
            from services.manual_order import insert_block
            streams[parent_id] = insert_block(streams[parent_id],
                                               [('node', node_id) for node_id in moving], position)
            changed_parents = frozenset(key for key in affected if streams[key] != before[key])
            if not changed_parents:
                return (False, changed_parents) if report_parents else False
            if same_parent:
                self._write_permutation(db, parent_id, self._ordered_positions(db, parent_id), streams[parent_id])
                self._check_sort_cancelled(cancelled)
                return (True, changed_parents) if report_parents else True
            for node_id in moving:
                if parents[node_id] == parent_id:
                    continue
                try:
                    db.execute('UPDATE nodes SET parent_id=? WHERE id=?', (parent_id, node_id))
                except sqlite3.IntegrityError as exc:
                    raise ValueError('Same-level node already exists at the destination') from exc
            # Clear all changed parents before inserting: moved node IDs are
            # globally unique, regardless of iteration order.
            for key in changed_parents:
                db.execute('DELETE FROM content WHERE parent_id=?', (key,))
            for key in changed_parents:
                db.executemany('INSERT INTO content VALUES (?,?,?,?)',
                               [(key, item if kind == 'resource' else None,
                                 item if kind == 'node' else None, index)
                                for index, (kind, item) in enumerate(streams[key])])
            self._check_sort_cancelled(cancelled)
            order_changed = same_parent and parent_id in changed_parents
            return (order_changed, changed_parents) if report_parents else order_changed

    def delete_node(self, node_id, *, report_parent=False):
        """Remove a category and promote its children in one transaction."""
        if node_id == ROOT:
            raise ValueError("Cannot delete the library root")
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT parent_id FROM nodes WHERE id=?", (node_id,)).fetchone()
            if not row:
                return False
            parent = row[0]
            children = db.execute(
                "SELECT n.id,n.name FROM content c JOIN nodes n ON c.node_id=n.id "
                "WHERE c.parent_id=? ORDER BY c.position", (node_id,)).fetchall()
            # A child with the deleted node's own name is valid: free that
            # sibling name inside this transaction before promoting children.
            collision = db.execute(
                "SELECT child.name FROM nodes child JOIN nodes peer ON peer.parent_id=? "
                "AND peer.name=child.name AND peer.id<>? WHERE child.parent_id=? LIMIT 1",
                (parent, node_id, node_id)).fetchone()
            if collision:
                raise CategoryPromotionConflict(collision[0])
            db.execute("UPDATE nodes SET parent_id=NULL WHERE id=?", (node_id,))
            for child in children:
                db.execute("UPDATE nodes SET parent_id=? WHERE id=?", (parent, child[0]))
                db.execute("DELETE FROM content WHERE node_id=?", (child[0],))
                self._insert(db, parent, "node", child[0])
            db.execute("DELETE FROM nodes WHERE id=?", (node_id,))
            return parent if report_parent else True

    def content(self, parent_id=ROOT):
        with self.connect() as db:
            return [{"kind": k, "id": i, "position": p} for p, (k, i) in
                    enumerate(self._entries(db, parent_id or ROOT))]

    def insertion_slot(self, parent, before, fallback=None):
        """Resolve a mixed-stream anchor to its current numeric insertion slot."""
        with self.connect() as db:
            if before is not None:
                column = 'resource_id' if before[0] == 'resource' else 'node_id'
                row = db.execute(f'SELECT position FROM content WHERE parent_id=? AND {column}=?',
                                 (parent, before[1])).fetchone()
                if row is not None:
                    return db.execute('SELECT COUNT(*) FROM content WHERE parent_id=? AND position<?',
                                      (parent, row[0])).fetchone()[0]
            count = db.execute('SELECT COUNT(*) FROM content WHERE parent_id=?', (parent,)).fetchone()[0]
            return count if fallback is None else min(fallback, count)

    @staticmethod
    def _ordered_positions(db, parent):
        return {('resource' if row['resource_id'] else 'node',row['resource_id'] or row['node_id']):row['position']
                for row in db.execute('SELECT resource_id,node_id,position FROM content '
                                      'WHERE parent_id=? ORDER BY position', (parent,))}

    @staticmethod
    def _write_permutation(db, parent, positions, entries):
        # Keep membership rows and write only the positions that changed.
        slots = sorted(positions.values())
        if len(set(slots)) != len(slots):
            slots = [i * _POSITION_GAP for i in range(len(entries))]
        for kind, column in [('resource','resource_id'),('node','node_id')]:
            updates = [(slot,parent,item) for slot,(entry_kind,item) in zip(slots,entries)
                       if entry_kind == kind and positions[(entry_kind,item)] != slot]
            db.executemany('UPDATE content SET position=? WHERE parent_id=? AND '+column+'=?', updates)

    def set_order(self, parent_id, entries):
        parent_id = parent_id or ROOT
        entries = [(e["kind"], e["id"]) if isinstance(e, dict) else tuple(e) for e in entries]
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            positions = self._ordered_positions(db, parent_id)
            if len(entries) != len(positions) or set(entries) != positions.keys():
                raise ValueError("Order must contain each direct content entry exactly once")
            self._write_permutation(db, parent_id, positions, entries)
            return entries != list(positions)

    def move_resource_block(self, parent, resource_ids, *, anchor=None, after=False, fallback=None, cancelled=None):
        """Resolve an existing mixed-stream drop and commit under the same write lock."""
        wanted = {('resource', identity) for identity in resource_ids}
        return bool(self._move_content_blocks(((parent, wanted, anchor, after, fallback),), cancelled))

    def move_content_blocks_to_edge(self, groups, *, front, cancelled=None):
        """Move selected resource and node occurrences in their own parent streams."""
        return self._move_content_blocks(
            ((parent, set(wanted), None, False, 0 if front else None)
             for parent, wanted in groups.items()), cancelled)

    @staticmethod
    def _check_sort_cancelled(cancelled):
        if cancelled is not None and cancelled.is_set():
            from concurrent.futures import CancelledError
            raise CancelledError()

    def _move_content_blocks(self, movements, cancelled=None):
        movements = tuple(move for move in movements if move[1])
        if not movements:
            return frozenset()
        updates = {}
        with self.connect() as db:
            from services.index_transaction import begin_interactive
            begin_interactive(db, cancelled)
            for parent, wanted, anchor, after, fallback in movements:
                positions = self._ordered_positions(db, parent)
                if not wanted <= positions.keys():
                    if cancelled is not None:
                        raise SortTargetChanged('Selected item no longer occurs in this category')
                    return frozenset()  # A selected occurrence disappeared; don't partially move.
                current = list(positions)
                if anchor is not None and not any(key[1] == anchor for key in current):
                    raise SortTargetChanged('Sort destination changed')
                moving = [key for key in current if key in wanted]
                remaining = [key for key in current if key not in wanted]
                ordinal = next((i + int(after) for i, key in enumerate(current) if key[1] == anchor),
                               len(current) if fallback is None else fallback)
                slot = sum(key not in wanted for key in current[:max(0, ordinal)])
                updated = remaining[:slot] + moving + remaining[slot:]
                if updated != current:
                    updates[parent] = positions, updated
            for parent, (positions, updated) in updates.items():
                self._write_permutation(db, parent, positions, updated)
            self._check_sort_cancelled(cancelled)
        return frozenset(updates)

    def reorder_resources(self, parent_id, resource_ids):
        """Reorder only the resource slots, leaving interleaved child nodes in place."""
        parent_id = parent_id or ROOT
        with self.connect() as db:
            entries = self._entries(db, parent_id)
            current = [item for kind, item in entries if kind == "resource"]
            resource_ids = list(resource_ids)
            if len(resource_ids) != len(current) or set(resource_ids) != set(current):
                raise ValueError("Resource order must contain the current resources exactly once")
            sequence = iter(resource_ids)
            self._write_order(db, parent_id,
                              [(kind, next(sequence)) if kind == "resource" else (kind, item)
                               for kind, item in entries])

    def add_membership(self, resource_id, node_id, position=None):
        with self.connect() as db:
            exists = db.execute("SELECT 1 FROM content WHERE parent_id=? AND resource_id=?",
                                (node_id, resource_id)).fetchone()
            if not exists or position is not None:
                self._insert(db, node_id, "resource", resource_id, position)
            return not bool(exists)

    @staticmethod
    def _membership_batches(resource_ids):
        keys = tuple(dict.fromkeys(key for key in resource_ids if key is not None))
        for offset in range(0, len(keys), 500):
            batch = keys[offset:offset + 500]
            yield batch, ",".join("?" for _ in batch)

    def has_memberships(self, resource_ids, node_id):
        if node_id == ROOT:
            return False
        batches = tuple(self._membership_batches(resource_ids))
        if not batches:
            return False
        with self.connect() as db:
            return all(db.execute(
                f"SELECT COUNT(*) FROM content WHERE parent_id=? AND resource_id IN ({slots})",
                (node_id, *batch)).fetchone()[0] == len(batch) for batch, slots in batches)

    def remove_memberships(self, resource_ids, node_id):
        """Return the actual removed stable IDs only after the whole batch commits."""
        if node_id == ROOT:
            raise ValueError("Use forget_resource to remove a library record")
        batches = tuple(self._membership_batches(resource_ids))
        if not batches:
            return frozenset()
        removed = set()
        with self.connect() as db:
            for batch, slots in batches:
                removed.update(row[0] for row in db.execute(
                    f"DELETE FROM content WHERE parent_id=? AND resource_id IN ({slots}) "
                    "RETURNING resource_id", (node_id, *batch)))
        return frozenset(removed)

    def remove_membership(self, resource_id, node_id):
        return bool(self.remove_memberships((resource_id,), node_id))

    def move_membership(self, resource_id, source, target, position=None):
        if source == ROOT or source == target:
            return self.add_membership(resource_id, target, position)
        with self.connect() as db:
            self._insert(db, target, "resource", resource_id, position)
            db.execute("DELETE FROM content WHERE parent_id=? AND resource_id=?", (source, resource_id))

    def assign_memberships(self, resource_ids, target, *, copy=True, source=None,
                           position=None, sources=None, detailed=False):
        """Return new target memberships; optionally report the exact committed streams."""
        resource_ids = tuple(dict.fromkeys(rid for rid in resource_ids if rid is not None))
        added, changed_parents = 0, set()
        if not resource_ids:
            return (0, resource_ids, frozenset()) if detailed else 0
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if position is None:
                # Existing rows and mixed child slots never move for append.
                next_slot = None
                for rid in resource_ids:
                    if db.execute('SELECT 1 FROM content WHERE parent_id=? AND resource_id=?',
                                  (target, rid)).fetchone():
                        continue
                    if next_slot is None:
                        next_slot = db.execute(
                            'SELECT COALESCE(MAX(position)+?,0) FROM content WHERE parent_id=?',
                            (_POSITION_GAP, target)).fetchone()[0]
                    db.execute('INSERT INTO content VALUES (?,?,NULL,?)', (target, rid, next_slot))
                    next_slot += _POSITION_GAP
                    added += 1
                if added:
                    changed_parents.add(target)
            else:
                current = self._entries(db, target)
                block = [('resource', rid) for rid in resource_ids]
                moving = set(block)
                slot = max(0, min(position, len(current)))
                slot -= sum(entry in moving for entry in current[:slot])
                added = len(moving.difference(current))
                order = [entry for entry in current if entry not in moving]
                order[slot:slot] = block
                if order != current:
                    self._write_order(db, target, order)
                    changed_parents.add(target)

            # Dropping a source is independent of adding the target: a Move
            # to an existing membership still removes the original relation.
            if not copy:
                for rid in resource_ids:
                    parent = sources.get(rid) if sources else source
                    if parent not in (None, ROOT, target) and db.execute(
                            'DELETE FROM content WHERE parent_id=? AND resource_id=?',
                            (parent, rid)).rowcount:
                        changed_parents.add(parent)
        return (added, resource_ids, frozenset(changed_parents)) if detailed else added

    def rebind(self, resource_id, path, *, connection=None):
        if connection is None:
            with self.changing_resource_binding(resource_id), self.connect() as db:
                db.execute('BEGIN IMMEDIATE')
                return self.rebind(resource_id, path, connection=db)
        relative = self.relative_path(path)
        if not Path(path).is_file():
            raise FileNotFoundError(path)
        db = connection
        row = db.execute('SELECT * FROM resources WHERE id=?', (resource_id,)).fetchone()
        if row:
            state = self._ocr_state(dict(row))
            state.update(source=None, revision=state.get('revision',0)+1)
            if not state.get('manual'):
                state['status']='unrecognized'
                db.execute("UPDATE resources SET ocr_text='' WHERE id=?", (resource_id,))
            db.execute('UPDATE resources SET ocr_state_json=? WHERE id=?', (json.dumps(state,ensure_ascii=False),resource_id))
        if not db.execute(
            "UPDATE resources SET relative_path=?,status='normal',metadata_json="
            "CASE WHEN json_valid(metadata_json) AND json_type(metadata_json)='object' "
            "THEN json_remove(metadata_json,'$.animation') ELSE metadata_json END WHERE id=?",
            (relative, resource_id),
        ).rowcount:
            raise KeyError(resource_id)

    def forget_resource(self, resource_id, *, connection=None):
        if connection is not None:
            return bool(connection.execute("DELETE FROM resources WHERE id=?", (resource_id,)).rowcount)
        with self.changing_resource_binding(resource_id), self.connect() as db:
            return self.forget_resource(resource_id, connection=db)

    def _representative_metadata(self, resource):
        record = resource if isinstance(resource, dict) else self.resource(resource) if resource is not None else None
        try:
            metadata = json.loads(record.get('metadata_json') or '{}') if record else {}
        except (ValueError, TypeError):
            return {}
        return metadata if isinstance(metadata, dict) else {}

    @staticmethod
    def _representative_frame_number(frame):
        try:
            return max(0, int(frame or 0))
        except (ValueError, TypeError, OverflowError):
            return 0

    def representative(self, resource):
        """The cover's frame and crop from a single catalog record."""
        from services.image_frames import normalized_crop
        metadata = self._representative_metadata(resource)
        return (self._representative_frame_number(metadata.get('thumb_frame')),
                normalized_crop(metadata.get('thumb_crop')))

    def representative_crop(self, resource):
        from services.image_frames import normalized_crop
        return normalized_crop(self._representative_metadata(resource).get('thumb_crop'))

    def representative_frame(self, resource, *, frame=None):
        """Static resource identity: explicit frame, saved choice, then frame zero."""
        if frame is None:
            frame = self._representative_metadata(resource).get('thumb_frame')
        return self._representative_frame_number(frame)

    @staticmethod
    def animation_attribute(record):
        """Unknown is distinct from a verified static resource; never decode here."""
        try:
            value = json.loads(record.get('metadata_json') or '{}').get('animation', {})
            return value['animated'] if value.get('v') == 1 and type(value.get('animated')) is bool else None
        except (ValueError, TypeError, AttributeError):
            return None

    def pending_animation_ids(self):
        with self.connect(search=False) as db:
            return [row[0] for row in db.execute(f'SELECT id FROM resources WHERE {_ANIMATION_UNKNOWN} ORDER BY id')]

    def set_animation_attribute(self, record, animated):
        return record['id'] in self.set_animation_attributes([(record, animated)])

    def set_animation_attributes(self, updates):
        """One bounded enrichment transaction; no search projection invalidation."""
        changed = {}
        with self.connect(search=False) as db:
            for record, animated in updates:
                if type(animated) is not bool:
                    raise TypeError('Animation attribute must be verified')
                # Compare the observed record: never overwrite concurrent edits.
                if db.execute("UPDATE resources SET metadata_json=json_set("
                        "CASE WHEN json_valid(metadata_json) AND json_type(metadata_json)='object' "
                        "THEN metadata_json ELSE '{}' END, '$.animation',json(?)) "
                        "WHERE id=? AND relative_path=? AND metadata_json=?",
                        (json.dumps({'v': 1, 'animated': animated}), record['id'],
                         record['relative_path'], record['metadata_json'])).rowcount:
                    changed[record['id']] = animated
        return changed

    def set_resource_metadata(self, resource_id, metadata):
        # Representative frame/crop are display metadata, not search fields.
        with self.connect(search=False) as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT metadata_json FROM resources WHERE id=?', (resource_id,)).fetchone()
            value = dict(metadata or {})
            # Frame picker snapshots/reset cannot overwrite a later enrichment.
            if row:
                try:
                    intrinsic = json.loads(row[0] or '{}').get('animation')
                except (ValueError, AttributeError):
                    intrinsic = None
                if intrinsic is not None:
                    value['animation'] = intrinsic
                else:
                    value.pop('animation', None)
            db.execute("UPDATE resources SET metadata_json=? WHERE id=?",
                       (json.dumps(value, ensure_ascii=False), resource_id))

    def resource_metadata(self, resource_id):
        with self.connect() as db:
            row = db.execute("SELECT metadata_json FROM resources WHERE id=?", (resource_id,)).fetchone()
        if not row:
            return {}
        try:
            value = json.loads(row[0] or "{}")
        except ValueError:
            return {}
        return value if isinstance(value, dict) else {}

    def set_display_name(self, resource_id, name):
        if not name:
            return
        with self.connect() as db:
            db.execute("UPDATE resources SET display_name=? WHERE id=?", (str(name), str(resource_id)))

    def tag_strings(self, node_id=None, resource_ids=None):
        """Raw tag text for a location's whole subtree, in one query.

        The panel is rebuilt on every refresh, so counting tags must not cost a
        recursive walk plus a full membership scan plus a full resource scan;
        the scope is resolved inside SQLite and only the tag column comes back.
        """
        with self.connect() as db:
            if resource_ids is not None:
                ids = [str(value) for value in resource_ids]
                if not ids:
                    return []
                marks = ','.join('?'*len(ids))
                rows = db.execute(f"SELECT tags FROM resources WHERE id IN ({marks})", ids)
            elif node_id and node_id != ROOT:
                rows = db.execute(
                    "WITH RECURSIVE scope(id) AS (SELECT ? UNION ALL "
                    "SELECT n.id FROM nodes n JOIN scope s ON n.parent_id=s.id) "
                    "SELECT r.tags FROM content c JOIN scope s ON c.parent_id=s.id "
                    "JOIN resources r ON c.resource_id=r.id", (node_id,))
            else:
                rows = db.execute("SELECT tags FROM resources")
            return [row[0] or '' for row in rows]

    def meta(self, key, default=None):
        """Library-scoped value from `library_meta` (tag order lives here)."""
        with self.connect() as db:
            row = db.execute("SELECT value FROM library_meta WHERE key=?", (str(key),)).fetchone()
        return row[0] if row else default

    def set_meta(self, key, value):
        with self.connect(search=False) as db:
            db.execute("INSERT INTO library_meta(key,value) VALUES (?,?) "
                       "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                       (str(key), str(value)))

    def set_tag_order(self,names):
        """Persist and report this transaction's logical tag-order change."""
        ordered=list(dict.fromkeys(str(name) for name in names))
        with self.connect(search=False) as db:
            db.execute('BEGIN IMMEDIATE')
            row=db.execute("SELECT value FROM library_meta WHERE key='tag_order'").fetchone()
            try:before=json.loads(row[0]) if row else []
            except (ValueError,TypeError):before=[]
            before=[str(name) for name in before] if isinstance(before,list) else []
            if before == ordered:
                return False
            self._store_tag_order(db, ordered)
            return True

    @staticmethod
    def _store_tag_order(db, names):
        db.execute("INSERT INTO library_meta(key,value) VALUES ('tag_order',?) "
                   "ON CONFLICT(key) DO UPDATE SET value=excluded.value "
                   "WHERE value!=excluded.value",
                   (json.dumps(names, ensure_ascii=False),))

    @staticmethod
    def subtree_resources(db, node_id):
        return db.execute(
            "WITH RECURSIVE tree(id) AS (SELECT ? UNION ALL "
            "SELECT n.id FROM nodes n JOIN tree t ON n.parent_id=t.id) "
            "SELECT DISTINCT r.* FROM resources r JOIN content c ON c.resource_id=r.id "
            "JOIN tree t ON c.parent_id=t.id", (node_id,)).fetchall()

    def edit_tags(self, transform, *, resources=None, order=None, cancelled=None,
                  known_tags=(), subtree=None):
        """Commit one tag edit; queued drops revalidate the user-approved target."""
        from services.index_transaction import begin_interactive
        changed = []
        with self.connect(search=False) as db:
            begin_interactive(db, cancelled)
            if known_tags:
                row = db.execute("SELECT value FROM library_meta WHERE key='tag_order'").fetchone()
                try:
                    ordered = json.loads(row[0]) if row else []
                except ValueError:
                    ordered = []
                names = {name for name in ordered if isinstance(name, str)} if isinstance(ordered, list) else set()
                unknown = set(known_tags) - names
                if unknown:
                    # A projected/imported tag need not be in the manually
                    # saved order. Verify actual use in the canonical catalog,
                    # inside the same transaction, before applying it.
                    for resource in db.execute("SELECT DISTINCT tags FROM resources WHERE tags!=''"):
                        unknown.difference_update(resource['tags'].split(' '))
                        if not unknown:
                            break
                if unknown:
                    raise StaleTagDrop()
            if subtree is not None:
                current = {row['id'] for row in self.subtree_resources(db, subtree)}
                if current != set(resources):
                    raise StaleTagDrop()
            if resources is None:
                rows = db.execute("SELECT id,tags FROM resources WHERE tags!=''").fetchall()
            else:
                rows = []
                seen = set()
                for value in resources:
                    if known_tags:
                        row = db.execute("SELECT id,tags FROM resources WHERE id=?", (value,)).fetchone()
                        if row is None:
                            raise StaleTagDrop()
                    else:
                        row = self._resource_row(db, value)
                        if row is None:
                            raise KeyError(value)
                    if row['id'] not in seen:
                        seen.add(row['id'])
                        rows.append(row)
            for row in rows:
                current = row['tags'] or ''
                updated = transform(current)
                if updated != current:
                    db.execute("UPDATE resources SET tags=? WHERE id=?", (updated, row['id']))
                    changed.append(row['id'])
            if order is not None:
                self._store_tag_order(db, order)
            if cancelled is not None and cancelled.is_set():
                # Roll back the entire edit, including any rows already updated.
                raise CancelledError()
        if changed:
            self._advance_revisions('catalog')
        return tuple(changed)

    def set_search_fields(self, resource_id, *, tags=None, ocr_text=None):
        with self.connect(change='text' if tags is None else 'catalog') as db:
            if tags is not None:
                db.execute("UPDATE resources SET tags=? WHERE id=? AND tags IS NOT ?",
                           (tags, resource_id, tags))
            if ocr_text is not None:
                db.execute("UPDATE resources SET ocr_text=? WHERE id=?", (ocr_text, resource_id))

    def search_projections(self):
        from services.search_text import search_projection
        revision=self.search_revision
        if self._search_snapshot is not None and self._search_snapshot[0]==revision:
            return self._search_snapshot[1]
        with self.connect() as db:
            db.execute("BEGIN")
            names = {}
            for resource_id, name in db.execute("SELECT c.resource_id,n.name FROM content c "
                    "JOIN nodes n ON c.parent_id=n.id WHERE c.resource_id IS NOT NULL AND n.id!=?", (ROOT,)):
                names.setdefault(resource_id, []).append(name)
            result={}
            previous = self._search_projections
            projections = {}
            for r in db.execute('SELECT id,display_name,filename,tags,ocr_text FROM resources'):
                fields = (r['display_name'], r['filename'], r['tags'], r['ocr_text'], *names.get(r['id'], ()))
                cached=previous.get(r['id'])
                if cached is None or cached[0]!=fields:
                    cached=(fields,search_projection(*fields))
                projections[r['id']]=cached
                result[r['id']]=cached[1]
            if self.search_revision == revision:
                self._search_projections = projections
                self._search_snapshot = (revision, result)
            return result

    @staticmethod
    def _ocr_state(record):
        state = json.loads(record.get('ocr_state_json') or '{}')
        if not state and record.get('ocr_text'):
            # Legacy/package text has no trustworthy automatic provenance.
            state = dict(status='ready',manual=True,revision=0)
        return {'status':'unrecognized','manual':False,'revision':0,**state}

    def ocr_info(self, resource_id):
        record = self.resource_by_id(resource_id)
        return dict(text=record['ocr_text'],**self._ocr_state(record)) if record else None

    def edit_ocr_text(self, resource_id, text):
        with self.connect(change='text') as db:
            db.execute('BEGIN IMMEDIATE')
            row=db.execute('SELECT * FROM resources WHERE id=?',(resource_id,)).fetchone()
            if not row:raise KeyError(resource_id)
            state=self._ocr_state(dict(row))
            state.update(manual=True,status='ready' if text.strip() else 'empty',error='',revision=state['revision']+1)
            db.execute('UPDATE resources SET ocr_text=?,ocr_state_json=? WHERE id=?',
                       (str(text),json.dumps(state,ensure_ascii=False),resource_id))

    def commit_ocr(self, resource_id, result, *, revision, source, version, overwrite=False, error='', checkpoint=None):
        """Compare-and-set protects edits, rebinds and deletions during inference."""
        with self.connect(change='text') as db:
            db.execute('BEGIN IMMEDIATE')
            row=db.execute('SELECT * FROM resources WHERE id=?',(resource_id,)).fetchone()
            if not row:return False
            state=self._ocr_state(dict(row))
            if state['revision'] != revision or (state.get('manual') and not overwrite):return False
            state.update(status='failed' if error else ('ready' if result.get('text','').strip() else 'empty'),
                revision=revision+1,source=source,version=version,error=str(error))
            text=row['ocr_text'] if error else result.get('text','')
            if not error:state.update(manual=False,raw_text=result.get('raw_text',''))
            db.execute('UPDATE resources SET ocr_text=?,ocr_state_json=? WHERE id=?',
                       (text,json.dumps(state,ensure_ascii=False),resource_id))
            if checkpoint:
                from services.task_recovery import write_checkpoint
                write_checkpoint(db,checkpoint,state='done',outcome='failed' if error else 'done')
            return True

    def restore_ocr(self, resource_id, text, incoming):
        """Package text is portable; a local manual edit always wins a merge."""
        from services.ocr_data import source_stamp
        with self.connect(change='text') as db:
            db.execute('BEGIN IMMEDIATE')
            row=db.execute('SELECT * FROM resources WHERE id=?',(resource_id,)).fetchone()
            if not row:return
            record=dict(row)
            current=self._ocr_state(record)
            if current.get('manual'):return
            state=dict(incoming) if isinstance(incoming,dict) else {}
            if not state and text:state=dict(manual=True,status='ready')
            if not state:return
            state['revision']=current['revision']+1
            try:state['source']=source_stamp(self,record)
            except OSError:state['source']=None
            db.execute('UPDATE resources SET ocr_text=?,ocr_state_json=? WHERE id=?',
                       (str(text),json.dumps(state,ensure_ascii=False),resource_id))
