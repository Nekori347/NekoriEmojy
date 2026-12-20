"""Desktop storage facade over the Nekori catalog and Suzu's mature codecs."""
import os
from itertools import islice
import uuid
import json
import hashlib
import io
import sqlite3
import time
import threading
from datetime import datetime
from functools import wraps
from pathlib import Path
from PIL import Image
from PySide6.QtCore import QObject, Signal
from services.library_index import LibraryIndex, ROOT
from services.resource_identity import DeletionReview, file_stamp, source_path_key
from services.resource_import import ResourceImporter, ImportTarget
from services.exchange_icons import IMAGE_SUFFIXES, resolve_icon_path, portable_icon_path

_REPRESENTATIVE_CROP = object()


def _storage_locked(method):
    @wraps(method)
    def locked(self, *args, **kwargs):
        with self.lock:
            return method(self, *args, **kwargs)
    return locked


class RecentEvents(QObject):
    changed = Signal()
    usage_changed = Signal()

class UnseenEvents(QObject):
    changed = Signal()


class TagEvents(QObject):
    changed = Signal(object)  # distinct changed tag texts, after commit


class StorageService:
    SUPPORTED_FORMATS = ('.png', '.apng', '.jpg', '.jpeg', '.gif', '.webp', '.webm', '.tgs', '.bmp', '.tiff')

    def __init__(self, library_path=None, config=None, *, fill_icons=True):
        from services.app_paths import selected_library
        from services.config import ConfigService
        from services.feature_db import FeatureDB
        self.lock = threading.RLock()
        self.config = config if config is not None else ConfigService()
        from services.send_sound import install_operation_sounds
        install_operation_sounds(self.config)
        root = Path(library_path) if library_path is not None else selected_library(self.config)
        if library_path is None and self.config.get('library_path') and not root.is_dir():
            raise FileNotFoundError(f'已选择的资源库无法连接：{root}。请恢复路径或在应用配置中重新指定 library_path。')
        self.index = LibraryIndex(root)
        self.index.track_new_resources = lambda: self.config.config.get('show_new_resource_markers', True)
        self._unseen_events = UnseenEvents()
        self.unseen_changed = self._unseen_events.changed
        from services.resource_availability import ResourceAvailability
        self.availability = ResourceAvailability(self.index)
        self.library_root = str(self.index.root)
        # base_dir continues to mean program files, never the selected library.
        self.base_dir = str(Path(__file__).resolve().parent.parent)
        self.data_dir = self.library_root
        self.images_dir = str(self.index.root / 'images')
        self.inbox_dir = str(self.index.root / 'inbox')
        self.inbox_failed_dir = str(self.index.root / 'inbox/failed')
        for directory in (self.images_dir, self.inbox_dir, self.inbox_failed_dir):
            Path(directory).mkdir(parents=True, exist_ok=True)
        self.features_db_path = str(self.index.path)
        FeatureDB(self.features_db_path)
        self._hashes_cache = self._load_hashes()
        self._images_dirty = self._categories_dirty = self._metadata_dirty = True
        self._recent_cache = None
        self._recent_events = RecentEvents()
        self.recent_changed = self._recent_events.changed
        self.usage_changed = self._recent_events.usage_changed
        self._tag_events = TagEvents()
        self.tags_changed = self._tag_events.changed
        self._sync_key_index = None
        self._sync_index_lock = threading.RLock()
        self._sync_index_event = threading.Event()
        self._sync_index_event.set()
        self._sync_index_building = False
        self._deleted_during_sync_build = set()
        from weakref import WeakValueDictionary
        self._cover_intents = WeakValueDictionary()
        self.import_listeners = []
        self.import_context = threading.local()
        self.importer = ResourceImporter(self)
        self._adopt_internal_data()
        if fill_icons:
            self.fill_missing_category_icons()

    def _adopt_internal_data(self):
        """One-time adoption of data already inside this selected library.

        Never reads the old Nekori Repo or a separate Suzu installation.
        A transaction marker makes retries idempotent; source data is kept.
        """
        with self.index.connect() as db:
            adopted = db.execute("SELECT 1 FROM library_meta WHERE key='internal_adopted'").fetchone()
        if adopted:
            return
        # A Suzu-shaped directory explicitly selected as the library is a real
        # compatibility object; use its databases first, JSON only if absent.
        def read_records(db_name, sql, json_name, default):
            path = self.index.root / db_name
            if path.exists():
                from contextlib import closing
                with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
                    return db.execute(sql).fetchall()
            path = self.index.root / json_name
            return json.loads(path.read_text(encoding='utf-8')) if path.exists() else default

        order = read_records('order.db', 'SELECT image_path FROM item_orders ORDER BY sort_order', 'order.json', [])
        order = [row[0] if isinstance(row, (tuple, list)) else row for row in order]
        categories = read_records('categories.db', 'SELECT name FROM categories ORDER BY sort_order,id', 'categories.json', {})
        if isinstance(categories, list):
            names = [row[0] for row in categories]
            relations = read_records('categories.db', 'SELECT category_name,image_path FROM category_images', 'categories.json', {})
            categories = {name: [r[1] for r in relations if r[0] == name] for name in names}
        metadata = read_records('metadata.db', 'SELECT image_path,keywords FROM image_metadata', 'metadata.json', {})
        metadata = dict(metadata)
        icons = read_records('categories.db', 'SELECT name,icon_path FROM categories WHERE icon_path IS NOT NULL', 'category_icons.json', {})
        icons = dict(icons)
        referenced = set(order) | set(metadata)
        for paths in categories.values():
            referenced.update(paths)
        referenced.update(p.name for p in Path(self.images_dir).iterdir() if p.is_file() and p.suffix.lower() in self.SUPPORTED_FORMATS)
        # Missing references from source records must also survive adoption.
        for filename in sorted(referenced):
            self.index.register(Path(self.images_dir) / Path(filename).name, mark_new=False)
        if order:
            paths = [self._to_abspath(p) for p in order]
            paths += [p for p in self.get_all_images() if p not in paths]
            self.save_order(paths)
        for name, paths in categories.items():
            if name not in ('全部表情', '未分类', '新建分类'):
                self.add_category(name)
                self.add_images_to_category(paths, name)
        self.save_metadata(metadata)
        self.save_category_icons(icons)
        self.availability.refresh()
        with self.index.connect() as db:
            db.execute("INSERT INTO library_meta VALUES ('internal_adopted','1')")

    def _to_filename(self, filepath):
        resource = self.index.resource(filepath)
        return resource['filename'] if resource else os.path.basename(filepath)

    def _to_abspath(self, filename):
        resource = self.index.resource(filename)
        if resource:
            return self.index.absolute_path(resource)
        return os.path.normcase(os.path.abspath(filename if os.path.isabs(filename) else os.path.join(self.images_dir, filename)))

    def get_all_images(self):
        return [self.index.absolute_path(r) for r in self.index.resources()]

    def category_labels(self):
        """Temporary breadcrumb projection for the existing flat Suzu sidebar."""
        nodes = {n['id']: n for n in self.index.nodes()}
        labels = {}
        def visit(parent, prefix):
            for entry in self.index.content(parent):
                if entry['kind'] == 'node':
                    node = nodes[entry['id']]
                    segment = node['name'].replace('%', '%25').replace('/', '%2F')
                    label = prefix + segment
                    labels[label] = node['id']
                    visit(node['id'], label + ' / ')
        visit(ROOT, '')
        return labels

    def resolve_category(self, category):
        if category is None or category in ('全部表情', '未分类', ROOT):
            return ROOT
        labels = self.category_labels()
        if category in labels:
            return labels[category]
        if category in labels.values():
            return category
        for node in self.index.nodes():
            if node['parent_id'] == ROOT and node['name'] == category:
                return node['id']
        raise KeyError(category)

    def get_all_categories(self):
        resources = {r['id']: self.index.absolute_path(r) for r in self.index.resources()}
        return {label: [resources[e['id']] for e in self.index.content(node) if e['kind'] == 'resource']
                for label, node in self.category_labels().items()}

    def get_exportable_categories(self):
        return list(self.category_labels())

    def get_images_by_category(self, category_name):
        if category_name in (None, '全部表情', ROOT):
            return self.get_all_images()
        if category_name == '未分类':
            reverse = self.get_image_to_categories_map()
            return [p for p in self.get_all_images() if not reverse.get(p)]
        node = self.resolve_category(category_name)
        resources = {r['id']: self.index.absolute_path(r) for r in self.index.resources()}
        return [resources[e['id']] for e in self.index.content(node) if e['kind'] == 'resource']

    def get_categories_by_image(self, filepath):
        """Read one image's memberships without projecting every library image.

        Hover preview calls this on the GUI thread. The old reverse-map path
        traversed the entire category tree and opened connections for every
        category twice, even when this image belonged to no category.
        """
        _, categories = self.index.preview_snapshot(filepath)
        return list(categories)

    def get_image_to_categories_map(self):
        result = {}
        for name, paths in self.get_all_categories().items():
            for path in paths:
                result.setdefault(path, []).append(name)
        return result

    def _resource_id(self, path):
        resource = self.index.resource(path)
        if not resource:
            raise KeyError(path)
        return resource['id']

    def save_order(self, filepaths, category_name=None):
        """Order resources within this view without moving interleaved child nodes."""
        node = self.resolve_category(category_name)
        entries = self.index.content(node)
        resources = [self._resource_id(p) for p in filepaths]
        current = [e['id'] for e in entries if e['kind'] == 'resource']
        if len(resources) != len(current) or set(resources) != set(current):
            raise ValueError('Resource order must contain the current category resources exactly once')
        sequence = iter(resources)
        for entry in entries:
            if entry['kind'] == 'resource':
                entry['id'] = next(sequence)
        self.index.set_order(node, entries)

    def add_category(self, category_name):
        if not category_name or category_name in ('全部表情', '未分类', '新建分类'):
            return False
        try:
            self.resolve_category(category_name)
            return False
        except KeyError:
            pass
        self.index.create_node(category_name)
        return True

    def rename_category(self, old_name, new_name):
        if not new_name or new_name in ('全部表情', '未分类', '新建分类'):
            return False
        try:
            self.index.update_node(self.resolve_category(old_name), name=new_name)
            return True
        except (KeyError, ValueError, sqlite3.IntegrityError):
            return False

    def remove_category(self, category_name):
        return self.index.delete_node(self.resolve_category(category_name))

    @_storage_locked
    def save_categories(self, categories_data, strict=False):
        """Existing sidebar reorder consumer; never reconstruct or flatten nodes."""
        labels = self.category_labels()
        for name in categories_data:
            if name not in labels:
                self.add_category(name)
        labels = self.category_labels()
        with self.index.connect() as db:
            for name, paths in categories_data.items():
                node = labels[name]
                resources = list(dict.fromkeys(self._resource_id(p) for p in paths))
                entries = self.index._entries(db, node)
                # Preserve existing mixed positions; append new relationships.
                kept = [(k, i) for k, i in entries if k == 'node' or i in resources]
                current_resources = iter(resources)
                kept = [(k, next(current_resources)) if k == 'resource' else (k, i) for k, i in kept]
                kept.extend(('resource', i) for i in current_resources)
                self.index._write_order(db, node, kept)
            # Sidebar drag order changes siblings only, with child/resource slots intact.
            rank = {labels[n]: i for i, n in enumerate(categories_data)}
            for parent in [ROOT, *labels.values()]:
                entries = self.index._entries(db, parent)
                ordered = iter(sorted([e for e in entries if e[0] == 'node'], key=lambda e: rank.get(e[1], len(rank))))
                self.index._write_order(db, parent, [next(ordered) if k == 'node' else (k, i) for k, i in entries])

    def add_image_to_category(self, filepath, category_name, strict=False):
        if category_name not in self.category_labels():
            self.add_category(category_name)
        added = self.index.add_membership(self._resource_id(filepath), self.resolve_category(category_name))
        return 'success' if added else 'already_exists'

    def remove_image_from_category(self, filepath, category_name):
        return self.index.remove_membership(self._resource_id(filepath), self.resolve_category(category_name))

    def add_images_to_category(self, filepaths, category_name):
        return sum(self.add_image_to_category(p, category_name) == 'success' for p in filepaths)

    def remove_images_from_category(self, filepaths, category_name):
        return len(self.remove_resource_memberships(
            (self._resource_id(path) for path in filepaths), self.resolve_category(category_name)))

    def remove_resource_memberships(self, resource_ids, node_id):
        return self.index.remove_memberships(resource_ids, node_id)

    # ------------------------------------------------------------------
    # Node-level navigation: the UI works with stable node IDs and the real
    # interleaved content order instead of projecting the tree into labels.
    # ------------------------------------------------------------------

    def node(self, node_id):
        return self.index.node(node_id or ROOT) or {"id": ROOT, "name": "Library", "icon": "", "parent_id": None}

    def node_path(self, node_id, *, nodes=None):
        """Breadcrumb from the root down to this node; the virtual root is included."""
        return self.index.node_path(node_id or ROOT, nodes=nodes)

    def child_nodes(self, node_id):
        return self.index.child_nodes(node_id or ROOT)

    def entries_of(self, node_id):
        """Mixed direct content: resources and child nodes in the user's manual order."""
        node_id = node_id or ROOT
        result = []
        for entry in self.index.entries(node_id):
            record = entry["record"]
            if entry["kind"] == "resource":
                result.append({
                    "kind": "resource", "id": record["id"], "position": entry["position"],
                    "name": record["display_name"], "path": self.index.absolute_path(record),
                    "status": record["status"], "tags": record["tags"],
                    "resource": record,
                })
            else:
                result.append({
                    "kind": "node", "id": record["id"], "position": entry["position"],
                    "name": record["name"], "icon": record["icon"],
                    "children": entry["child_count"], "total": entry["resource_count"],
                    "node": record,
                })
        return result

    def node_choices(self):
        """Every node as (id, indented display path), for target pickers."""
        return [(row["id"], "    " * row["depth"] + row["name"])
                for row in self.node_choice_rows()]

    def node_choice_rows(self, *, nodes=None):
        """Every node with its depth and full path, for searchable target pickers.

        Kept alongside node_choices because a flat indented label is not enough
        once the tree is deep: search and the path line need the actual
        structure rather than padding.
        """
        children = {}
        for node in self.index.nodes() if nodes is None else nodes:
            children.setdefault(node['parent_id'] or ROOT, []).append(node)
        result = []

        def visit(parent, depth, trail):
            for node in children.get(parent, ()):
                path = trail + [node["name"]]
                result.append({"id": node["id"], "name": node["name"], "depth": depth,
                               "path": " / ".join(path)})
                visit(node["id"], depth + 1, path)

        visit(ROOT, 0, [])
        return result

    def node_counts(self, node_ids=None):
        """resource / child totals per node, computed in one pass."""
        stats = {}
        with self.index.connect() as db:
            if node_ids is None:
                rows = db.execute(
                    "SELECT parent_id, SUM(resource_id IS NOT NULL), SUM(node_id IS NOT NULL) "
                    "FROM content GROUP BY parent_id")
            else:
                rows = ((node_id, *db.execute(
                    "SELECT SUM(resource_id IS NOT NULL), SUM(node_id IS NOT NULL) "
                    "FROM content WHERE parent_id=?", (node_id,)).fetchone())
                        for node_id in dict.fromkeys(node_ids))
            for parent_id, resource_count, child_count in rows:
                stats[parent_id] = {"resources": resource_count or 0, "children": child_count or 0}
        return stats

    def create_node(self, name, parent_id=ROOT, icon="", position=None):
        return self.index.create_node(name, parent_id or ROOT, icon, position)

    def rename_node(self, node_id, name):
        self.index.update_node(node_id, name=name)

    def delete_node(self, node_id, *, report_parent=False):
        return self.index.delete_node(node_id, report_parent=report_parent)

    def move_node(self, node_id, parent_id, position=None):
        if self._drag_order_active('node'):
            changed=self.index.move_node(node_id,parent_id,position,report_order=True)
            self._drag_order_completed(changed,'node')
        else:self.index.move_node(node_id,parent_id,position)

    def move_nodes(self, node_ids, parent_id, position=None):
        node_ids=list(node_ids)
        reordered, changed_parents = self.index.move_nodes(
            node_ids, parent_id, position, report_parents=True)
        self._drag_order_completed(reordered, 'node')
        return changed_parents

    def set_content_order(self, node_id, entries):
        """entries: [{'kind': 'resource'|'node', 'id': ...}] in the wanted order."""
        with self.lock:
            changed=self.index.set_order(node_id or ROOT, [(e["kind"], e["id"]) for e in entries])
            self._drag_order_completed(changed,'resource')

    def move_resource_block(self, parent, resource_ids, **placement):
        with self.lock:
            changed = self.index.move_resource_block(parent, resource_ids, **placement)
            self._drag_order_completed(changed, 'resource')
            return changed

    def move_content_blocks_to_edge(self, groups, *, front):
        with self.lock:
            return self.index.move_content_blocks_to_edge(groups, front=front)

    def _drag_order_active(self,kind):
        if not self.config.get('reorder_sound_enabled',False):return False
        from fluent_ui.components.drop_contract import current_drop_operation,RESOURCE_MIME,NODE_MIME,TAG_MIME,MOVE
        operation=current_drop_operation()
        mime={'node':NODE_MIME,'resource':RESOURCE_MIME,'tag':TAG_MIME}[kind]
        return (operation is not None and operation.kind==mime and
                operation.target is not None and operation.target.effect==MOVE)

    def _drag_order_completed(self,changed,kind):
        if not changed or not self._drag_order_active(kind):return
        from services.send_sound import completed_sound
        completed_sound(self.config,'reorder')

    def unseen_resource_ids(self):
        with self.index.connect(search=False) as db:
            return {row[0] for row in db.execute('SELECT resource_id FROM resource_unseen')}

    def mark_resource_seen(self, resource_id, *, index=None, cancel=None, valid=None, notify=True):
        index = self.index if index is None else index
        with index.connect(search=False) as db:
            if cancel is not None:
                from services.index_transaction import begin_interactive
                begin_interactive(db, cancel)
            if valid is not None and not valid():
                return None
            changed = db.execute('DELETE FROM resource_unseen WHERE resource_id=?', (resource_id,)).rowcount
        if changed and notify:
            self.unseen_changed.emit()
        return bool(changed)

    def clear_unseen_resources(self):
        with self.index.connect(search=False) as db:
            changed = db.execute('DELETE FROM resource_unseen').rowcount
        if changed:self.unseen_changed.emit()

    def reorder_resources(self, node_id, resource_ids):
        self.index.reorder_resources(node_id or ROOT, resource_ids)

    def resource_path(self, resource_id):
        record = self.index.resource_by_id(resource_id)
        return self.index.absolute_path(record) if record else None

    def resource_of(self, filepath):
        return self.index.resource(filepath)

    @_storage_locked
    def set_node_icon(self, node_id, value, *, frame=None, crop=_REPRESENTATIVE_CROP, only_if_empty=False):
        """value is either an emoji/text or a local image path (copied into the library)."""
        if only_if_empty:
            node=self.index.node(node_id)
            if not node or node.get("icon"):return False
        if value and Path(value).suffix.lower() in IMAGE_SUFFIXES and Path(value).is_file():
            value = self._store_node_icon_file(value, frame=self.representative_frame(value, frame=frame), crop=self.representative_crop(value) if crop is _REPRESENTATIVE_CROP else crop)
        changed = self.index.update_node(node_id, icon=value or "", only_if_empty=only_if_empty)
        if changed and not only_if_empty:
            self._cover_intents.pop(node_id, None)
        return changed

    def ensure_category_icon(self, node_id, path, *, on_error=None):
        if node_id in (None,ROOT) or not self.config.config.get('auto_category_icons',False):return False
        try:
            if not Path(path).is_file() or Path(path).suffix.lower() not in IMAGE_SUFFIXES:return False
            return self.set_node_icon(node_id,path,only_if_empty=True)
        except Exception as error:
            if on_error is not None:
                on_error(error)
            else:
                import logging
                logging.getLogger('nekori.crash_evidence').warning('automatic_category_icon_failed')
            return False

    def fill_missing_category_icons(self, *, on_error=None):
        if not self.config.config.get('auto_category_icons',False):return 0
        # One direct, canonical member per missing node, never a descendant cover.
        try:
            with self.index.connect(search=False) as db:
                rows=db.execute("""SELECT n.id,r.relative_path FROM nodes n
                    JOIN content c ON c.parent_id=n.id AND c.resource_id IS NOT NULL
                    JOIN resources r ON r.id=c.resource_id
                    WHERE n.id!=? AND COALESCE(n.icon,'')='' AND c.position=(
                        SELECT MIN(first.position) FROM content first
                        WHERE first.parent_id=n.id AND first.resource_id IS NOT NULL)
                    ORDER BY n.id""",(ROOT,)).fetchall()
        except (sqlite3.Error,OSError) as error:
            if on_error is not None:
                on_error(error)
            else:
                import logging
                logging.getLogger('nekori.crash_evidence').warning('automatic_category_icon_fill_failed')
            return 0
        return sum(bool(self.ensure_category_icon(row[0], str(self.index.root/row[1]), on_error=on_error))
                   for row in rows)

    def subtree_resource_counts(self):
        # Batched closure with distinct IDs; direct node_counts stays unchanged.
        with self.index.connect(search=False) as db:
            return {row[0]:row[1] for row in db.execute("""WITH RECURSIVE scope(ancestor,id) AS (
                SELECT id,id FROM nodes UNION ALL
                SELECT scope.ancestor,n.id FROM scope JOIN nodes n ON n.parent_id=scope.id)
                SELECT scope.ancestor,COUNT(DISTINCT c.resource_id) FROM scope
                LEFT JOIN content c ON c.parent_id=scope.id AND c.resource_id IS NOT NULL
                GROUP BY scope.ancestor""")}

    def _store_node_icon_file(self, source, *, frame=0, crop=None, directory=None):
        import shutil
        target_dir = Path(directory) if directory is not None else Path(self.data_dir) / "category_icons"
        target_dir.mkdir(parents=True, exist_ok=True)
        from services.image_frames import is_animated, frame_at
        if is_animated(source) or crop:
            # Category icons are static representations. Freeze the chosen
            # resource frame once, rather than losing it when copying a GIF or
            # decoding animation again on every tree/menu paint.
            from PySide6.QtCore import QByteArray, QBuffer, QIODevice
            from services.image_frames import crop_image
            image = crop_image(frame_at(source, frame),crop)
            if image is None:
                raise ValueError('Cannot decode category icon frame')
            payload = QByteArray();buffer = QBuffer(payload)
            buffer.open(QIODevice.WriteOnly)
            if not image.save(buffer, 'PNG'):
                raise ValueError('Cannot encode category icon frame')
            data = bytes(payload)
            filename = hashlib.md5(data).hexdigest() + '.png'
            target = target_dir / filename
            if not target.exists():
                target.write_bytes(data)
            return 'category_icons/' + filename
        suffix = Path(source).suffix.lower()
        filename = hashlib.md5(Path(source).read_bytes()).hexdigest() + suffix
        target = target_dir / filename
        if not target.exists():
            shutil.copy2(source, target)
        return "category_icons/" + filename

    def node_icon_path(self, node_id):
        """Absolute path of an image node icon, or None when the icon is text/empty."""
        record = self.index.node(node_id)
        if not record:
            return None
        value = record.get("icon") or ""
        if Path(value).suffix.lower() not in IMAGE_SUFFIXES:
            return None
        path = resolve_icon_path(self.data_dir, value)
        return str(path) if Path(path).is_file() else None

    def move_resources_to(self, filepaths, target_node, copy=True, source_node=None,
                          position=None, sources=None, *, detailed=False):
        """Copy adds the target relation; Move also drops the source relation."""
        filepaths = tuple(filepaths)
        with self.lock:
            ids = self.index.resource_ids(filepaths)
            source_ids = dict(zip(ids, (sources.get(path) for path in filepaths))) if sources else None
            added, handled, parents = self.index.assign_memberships(
                ids, target_node or ROOT, copy=copy, source=source_node, position=position,
                sources=source_ids, detailed=True)
        handled_ids = set(handled)
        completed = [path for path, rid in zip(filepaths, ids) if rid in handled_ids]
        icon_changed = bool(completed and self.ensure_category_icon(target_node or ROOT, completed[0]))
        from services.send_sound import completed_sound
        # This API represents an explicit existing-resource Copy/Move. Import
        # uses ResourceImporter/index directly and owns its own batch result.
        completed_sound(self.config,'category',copy and target_node not in (None,ROOT) and added>0)
        return (added, completed, parents, icon_changed) if detailed else added

    def representative_crop(self, resource):
        return self.index.representative_crop(resource)

    def representative_frame(self, resource, *, frame=None):
        """Shared static representative selection; does not generate a snapshot."""
        return self.index.representative_frame(resource, frame=frame)

    def resource_metadata(self, filepath):
        record = self.index.resource(filepath)
        return self.index.resource_metadata(record["id"]) if record else {}

    def set_resource_metadata(self, filepath, values):
        record = self.index.resource(filepath)
        if record:
            self.index.set_resource_metadata(record["id"], values)

    def edit_resource_representative(self, index, cancel, resource_id, relative_path, binding, version, frame, crop):
        from concurrent.futures import CancelledError
        from services.index_transaction import begin_interactive
        with index.connect(search=False) as db:
            begin_interactive(db, cancel)
            row = db.execute("SELECT relative_path,metadata_json FROM resources WHERE id=?", (resource_id,)).fetchone()
            if (index is not self.index or not row or row[0] != relative_path
                    or not binding.unchanged(version)):
                return None
            try:
                prior = json.loads(row[1] or "{}")
            except ValueError:
                prior = {}
            if not isinstance(prior, dict):
                prior = {}
            updated = dict(prior)
            if frame is None:
                updated.pop("thumb_frame", None)
            else:
                updated["thumb_frame"] = frame
            if crop is None:
                updated.pop("thumb_crop", None)
            else:
                updated["thumb_crop"] = list(crop)
            if updated == prior:
                return False
            if cancel.is_set():
                raise CancelledError()
            db.execute("UPDATE resources SET metadata_json=? WHERE id=?",
                       (json.dumps(updated, ensure_ascii=False), resource_id))
            if cancel.is_set():
                raise CancelledError()
        return True

    def all_tags(self):
        """Tag to usage count, used by the quick filter strip."""
        counts = {}
        for record in self.index.resources():
            for tag in self.parse_tags(record["tags"]):
                counts[tag] = counts.get(tag, 0) + 1
        return dict(sorted(counts.items(), key=lambda item: (-item[1], item[0].casefold())))

    # -- Tag as a global library metadatum -----------------------------
    # A tag is not owned by a category: resources carry tags, and the single
    # manual tag order belongs to the library. These four methods are the only
    # place tag *identity* changes; the panel only projects them.
    TAG_ORDER_KEY = 'tag_order'

    def tag_order(self):
        """The one global manual tag order for this library."""
        raw = self.index.meta(self.TAG_ORDER_KEY, '[]')
        try:
            names = json.loads(raw or '[]')
        except ValueError:
            return []
        return [str(name) for name in names] if isinstance(names, list) else []

    def set_tag_order(self, names):
        changed=self.index.set_tag_order(names)
        self._drag_order_completed(changed,'tag')

    def tag_usage(self, node_id=None, resource_ids=None):
        """Tag → resource count for the effective scope of one location.

        `resource_ids` is the explicit set a search or filter is actually
        showing; `node_id` is a category and counts its whole subtree, so a
        collapsed child still contributes its tags. Without either, the whole
        library is counted -- that is the library-wide view, not a location.
        """
        return self.count_tags(self.index.tag_strings(node_id=node_id,
                                                      resource_ids=resource_ids))

    def resources_in_subtree(self, node_id):
        """Unique resources for a committed category operation, one query."""
        with self.index.connect() as db:
            rows = self.index.subtree_resources(db, node_id)
        return [dict(row) for row in rows]

    def count_tags(self, tag_texts):
        counts = {}
        for text in tag_texts:
            for tag in self.parse_tags(text):
                counts[tag] = counts.get(tag, 0) + 1
        return counts

    def _write_tag_edit(self, index, transform, **kwargs):
        changed_names = set()

        def record_delta(old):
            new = transform(old)
            if new != old:
                changed_names.update(set(self.parse_tags(old)) ^ set(self.parse_tags(new)))
            return new

        changed_ids = index.edit_tags(record_delta, **kwargs)
        return changed_ids, frozenset(changed_names)

    def publish_tag_edit(self, changed_ids, changed_names):
        if changed_ids and changed_names:
            self.tags_changed.emit(changed_names)

    def _commit_tags(self, transform, **kwargs):
        changed_ids, changed_names = self._write_tag_edit(self.index, transform, **kwargs)
        self.publish_tag_edit(changed_ids, changed_names)
        return changed_ids

    def rename_tag(self, old, new, *, order=None):
        """Rename one tag on every resource that carries it; files untouched."""
        new = (new or '').strip()
        if not old or not new or old == new or any(ch.isspace() for ch in new):
            return ()

        def rename(current):
            tags = self.parse_tags(current)
            if old not in tags:
                return current
            return self.serialize_tags(dict.fromkeys(new if tag == old else tag for tag in tags))

        return self._commit_tags(rename, order=order)

    def delete_tags(self, names, *, order=None):
        """Drop the tag relation everywhere; no resource is removed."""
        wanted = {str(name) for name in names}
        if not wanted:
            return ()

        def remove(current):
            tags = self.parse_tags(current)
            if not wanted.intersection(tags):
                return current
            return self.serialize_tags(tag for tag in tags if tag not in wanted)

        return self._commit_tags(remove, order=order)

    def _tag_edit_transform(self, add=(), remove=(), replace=None):
        additions = self.parse_tags(self.serialize_tags(add))
        removals = set(self.parse_tags(self.serialize_tags(remove)))
        if not additions and not removals and replace is None:
            return None
        replacement = self.serialize_tags(replace) if replace is not None else None

        def apply(current):
            if replacement is not None:
                return replacement
            before = self.parse_tags(current)
            after = [tag for tag in before if tag not in removals]
            after.extend(tag for tag in additions if tag not in before and tag not in removals)
            return current if after == before else self.serialize_tags(after)

        return apply

    def edit_resource_tags(self, resources, *, add=(), remove=(), replace=None):
        """One commit for the whole selection, including mixed dialog edits."""
        resources = tuple(dict.fromkeys(resources))
        apply = self._tag_edit_transform(add, remove, replace)
        if not resources or apply is None:
            return ()
        return self._commit_tags(apply, resources=resources)

    def write_queued_tag_drop(self, index, cancelled, resource_ids, tags, *, subtree=None):
        """Worker side only. The GUI publishes the committed delta afterward."""
        apply = self._tag_edit_transform(add=tags)
        return self._write_tag_edit(index, apply, resources=resource_ids,
                                    cancelled=cancelled, known_tags=tags, subtree=subtree)

    def apply_tags(self, filepaths, tags, mode="add"):
        """Accept resource IDs or legacy paths; return only changed resource IDs."""
        if mode == "add":
            return self.edit_resource_tags(filepaths, add=tags)
        if mode == "remove":
            return self.edit_resource_tags(filepaths, remove=tags)
        return self.edit_resource_tags(filepaths, replace=tags)

    def get_all_category_icons(self):
        nodes = {n['id']: n for n in self.index.nodes()}
        return {label: str(resolve_icon_path(self.data_dir, nodes[node]['icon']))
                if Path(nodes[node]['icon']).suffix.lower() in IMAGE_SUFFIXES else nodes[node]['icon']
                for label, node in self.category_labels().items() if nodes[node]['icon']}

    def save_category_icons(self, icons_data):
        for label, node in self.category_labels().items():
            value = icons_data.get(label, '') or ''
            if Path(value).suffix.lower() in IMAGE_SUFFIXES:
                value = portable_icon_path(self.data_dir, value)
            self.index.update_node(node, icon=value)

    def set_category_icon(self, category_name, filepath):
        """Accepts a library image, an external file, or an emoji string."""
        self.set_node_icon(self.resolve_category(category_name), filepath)

    def get_category_icon(self, category_name):
        return self.get_all_category_icons().get(category_name)

    def get_all_metadata(self):
        return {self.index.absolute_path(r): r['tags'] for r in self.index.resources()}

    def save_metadata(self, metadata):
        with self.index.connect() as db:
            for path, tags in metadata.items():
                resource = self.index.resource(path)
                if resource:
                    db.execute('UPDATE resources SET tags=? WHERE id=?', (str(tags or ''), resource['id']))

    def get_image_keywords(self, filepath):
        resource = self.index.resource(filepath)
        return resource['tags'] if resource else ''

    def set_image_keywords(self, filepath, keywords_str):
        self.index.set_search_fields(self._resource_id(filepath), tags=keywords_str)

    def search_records(self, keyword, limit=None):
        """Filter the root once; preserve manual order within each match tier."""
        from services.search_text import search_query
        query = search_query(keyword)
        projections = self.index.search_projections() if query.text else {}
        with self.index.connect() as db:
            rows = db.execute(
                'SELECT r.id,r.relative_path,r.status,r.metadata_json FROM content c '
                'JOIN resources r ON r.id=c.resource_id WHERE c.parent_id=? ORDER BY c.position', (ROOT,))
            if not query.text:
                return [dict(row) for row in islice(rows, limit)]
            tiers = ([], [], [])
            for row in rows:
                rank = query.rank(projections.get(row['id']))
                if rank is not None and (limit is None or len(tiers[rank]) < limit):
                    tiers[rank].append(dict(row))
            return list(islice((entry for tier in tiers for entry in tier), limit))

    def search_images(self, keyword, category_name='全部表情'):
        if category_name in (None, '全部表情', ROOT):
            return [self.index.absolute_path(row) for row in self.search_records(keyword)]
        images = self.get_images_by_category(category_name)
        if not keyword.strip():
            return images
        from services.search_text import search_query
        query = search_query(keyword)
        projections = self.index.search_projections()
        allowed = set(images)
        ranks = {}
        for row in self.index.resources():
            path = self.index.absolute_path(row)
            if path in allowed and (rank := query.rank(projections.get(row['id']))) is not None:
                ranks[path] = rank
        return sorted((path for path in images if path in ranks), key=ranks.__getitem__)

    def _get_recent_limit(self):
        return int(self.config.get('recent_limit', 30))

    def recent_records(self, limit=None):
        with self.index.connect() as db:
            rows = db.execute('SELECT r.* FROM recent h JOIN resources r ON h.resource_id=r.id ORDER BY h.used_at DESC LIMIT ?',
                              (limit if limit is not None else self._get_recent_limit(),)).fetchall()
            return [dict(row) for row in rows if Path(self.index.absolute_path(row)).is_file()]

    def get_recent_images(self, limit=None):
        return [self.index.absolute_path(row) for row in self.recent_records(limit)]

    def frequent_records(self, limit=30, *, now=None):
        """Counted, catalog-available resources; now is Unix seconds for callers/tests."""
        now_ns = time.time_ns() if now is None else round(now * 1_000_000_000)
        return self.index.frequent_records(limit, now_ns)

    def get_frequent_images(self, limit=30, *, now=None):
        return [self.index.absolute_path(row) for row in self.frequent_records(limit, now=now)]

    def add_recent_image(self, filepath, limit=None, *, resource_id=None, used_at=None):
        # Existing Recent-only callers are supported without creating usage.
        count_use = resource_id is not None and used_at is not None
        if resource_id is None:
            resource_id = self._resource_id(filepath)
        self._record_recent_activity((resource_id,), limit,
                                     used_at=used_at if count_use else time.time_ns(),
                                     count_use=count_use)

    def record_resource_usage(self, resource_ids, limit=None, *, used_at):
        """Persist one accepted gesture against stable IDs and signal only after commit."""
        self._record_recent_activity(tuple(dict.fromkeys(resource_ids)), limit,
                                     used_at=used_at, count_use=True)

    def _record_recent_activity(self, resource_ids, limit, *, used_at, count_use):
        changed = False
        with self.index.connect(change='history') as db:
            for resource_id in resource_ids:
                # Never resolve again by path: deletion/replacement while the
                # usage worker waits must not add usage for a new path owner.
                written = db.execute(
                    'INSERT INTO recent SELECT id,? FROM resources WHERE id=? '
                    'ON CONFLICT(resource_id) DO UPDATE SET used_at=MAX(recent.used_at,excluded.used_at)',
                    (used_at, resource_id)).rowcount
                if written:
                    changed = True
                    if count_use:
                        self.index.increment_usage(db, resource_id, used_at)
            if not changed:
                return
            db.execute('DELETE FROM recent WHERE resource_id NOT IN (SELECT resource_id FROM recent ORDER BY used_at DESC LIMIT ?)',
                       (limit if limit is not None else self._get_recent_limit(),))
        self.recent_changed.emit()
        if count_use:
            self.usage_changed.emit()

    def _load_hashes(self):
        with self.index.connect() as db:
            return {r[0]: r[1] for r in db.execute('SELECT md5,image_path FROM image_features WHERE md5 IS NOT NULL')}

    def _save_hashes(self, strict=False):
        with self.index.connect(search=False) as db:
            db.executemany('INSERT INTO image_features(image_path,md5) VALUES (?,?) ON CONFLICT(image_path) DO UPDATE SET md5=excluded.md5',
                           [(filename, md5) for md5, filename in self._hashes_cache.items()])

    def save_file(self, source_path, strict=False, target=None, *, library_added_seq=None):
        return self.importer.file(source_path, target or ImportTarget(), strict, library_added_seq=library_added_seq)

    def replace_normalized(self,existing,normalized):
        """Keep catalog identity. Stage bytes before atomic replacement and roll back on failure."""
        data,ext,digest=normalized
        with self.lock:
            record=self.index.resource(existing)
            if not record:raise FileNotFoundError(existing)
            old=Path(self.index.absolute_path(record))
            if old.read_bytes()==data:return str(old)
            target=old.with_suffix(ext)
            if target!=old and target.exists():target=old.with_name(uuid.uuid4().hex+ext)
            stage=old.with_name('.'+uuid.uuid4().hex+'.new')
            backup=old.with_name('.'+uuid.uuid4().hex+'.old')
            with self.index.changing_resource_binding(record['id']):
                return self._publish_replacement(record, old, target, stage, backup, data, digest)

    def _publish_replacement(self, record, old, target, stage, backup, data, digest):
        import shutil
        replaced = restored = False
        try:
            with stage.open('wb') as f:f.write(data);f.flush();os.fsync(f.fileno())
            if target==old:shutil.copy2(old,backup)
            os.replace(stage,target);replaced=True
            state=self.index._ocr_state(record)
            state.update(source=None,revision=state.get('revision',0)+1)
            if not state.get('manual'):state.update(status='unrecognized',error='')
            metadata=json.loads(record.get('metadata_json') or '{}');metadata.pop('thumb_frame',None);metadata.pop('thumb_crop',None);metadata.pop('animation',None)
            with self.index.connect() as db:
                db.execute('BEGIN IMMEDIATE')
                db.execute('UPDATE resources SET relative_path=?,status=\'normal\',ocr_text=?,ocr_state_json=?,metadata_json=? WHERE id=?',
                    (self.index.relative_path(target),record['ocr_text'] if state.get('manual') else '',json.dumps(state,ensure_ascii=False),json.dumps(metadata,ensure_ascii=False),record['id']))
                db.execute('DELETE FROM image_features WHERE image_path=?',(self._to_filename(str(old)),))
                db.execute('INSERT INTO image_features(image_path,md5) VALUES (?,?) ON CONFLICT(image_path) DO UPDATE SET md5=excluded.md5',
                    (self._to_filename(str(target)),digest))
            restored=True
            if target!=old:old.unlink()
            old_name=self._to_filename(str(old))
            self._hashes_cache={k:v for k,v in self._hashes_cache.items() if v!=old_name}
            self._hashes_cache[digest]=self._to_filename(str(target))
            self._sync_key_index=None;self._images_dirty=True
            return str(target)
        except Exception:
            if replaced and not restored:
                if target==old:os.replace(backup,old)
                else:target.unlink(missing_ok=True)
            raise
        finally:
            stage.unlink(missing_ok=True)
            if restored or not replaced:backup.unlink(missing_ok=True)

    def save_image(self, qimage, target=None):
        return self.importer.image(qimage, target or ImportTarget())

    def import_paths(self, paths, target=None, progress=None):
        return self.importer.paths(paths, target or ImportTarget(), progress)

    def force_reload(self):
        self._hashes_cache = self._load_hashes()
        self._sync_key_index = None
        self.availability.refresh()

    def cleanup_dead_links(self):
        """Missing is an indexed state, never a reason to erase user metadata."""
        self.availability.refresh()

    def rebind_resource(self, resource_id, path):
        # Restore the existing identity, never import a second catalog row.
        target = Path(path).resolve(strict=True)
        copied = False
        with self.lock:
            record = self.index.resource_by_id(resource_id)
            if not record:
                raise KeyError(resource_id)
            try:
                self.index.relative_path(target)
            except ValueError:
                target = self._stage_external_rebind(target)
                copied = True
            committed = False
            try:
                with self.index.changing_resource_binding(resource_id), self._sync_index_lock:
                    filename = record['filename']
                    with self.index.connect() as db:
                        db.execute('BEGIN IMMEDIATE')
                        self.index.rebind(resource_id, target, connection=db)
                        old = db.execute('SELECT md5 FROM image_features WHERE image_path=?', (filename,)).fetchone()
                        db.execute('DELETE FROM image_features WHERE image_path=?', (filename,))
                        old_hash = old[0] if old else None
                        alternate = (self._feature_replacement(db, 'md5', old_hash)
                                     if old_hash and self._hashes_cache.get(old_hash) == filename else None)
                    committed = True
                    # Transient hash aliases can point to the same filename even
                    # when only one key was persisted in image_features.
                    for key in [key for key, name in self._hashes_cache.items() if name == filename]:
                        self._hashes_cache.pop(key, None)
                    if alternate is not None:
                        self._hashes_cache[old_hash] = alternate
                    self._sync_key_index = None
                    if self._sync_index_building:
                        self._deleted_during_sync_build.add(filename)
            except Exception:
                if copied and not committed:
                    target.unlink(missing_ok=True)
                raise
        backfill = getattr(self, 'animation_backfill', None)
        if backfill is not None:
            backfill.requested.emit(resource_id)
            backfill.changed.emit({resource_id: None})
        return self.index.absolute_path({'relative_path': self.index.relative_path(target)})

    def _stage_external_rebind(self, source):
        # Publish complete bytes before the transaction without overwriting another file.
        from tempfile import NamedTemporaryFile
        data, ext, _, _ = self._normalized_media(source.read_bytes(), source_path=source)
        committed_path = Path(self.images_dir) / ('rebind-' + uuid.uuid4().hex + ext)
        with NamedTemporaryFile(dir=self.images_dir, suffix='.new', delete=False) as stream:
            stage = Path(stream.name)
            try:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            except Exception:
                stream.close()
                stage.unlink(missing_ok=True)
                raise
        try:
            # Reserve an exclusive name before replacing our own empty file.
            with committed_path.open('xb'):
                pass
            try:
                stage.replace(committed_path)
            except Exception:
                committed_path.unlink(missing_ok=True)
                raise
            return committed_path
        finally:
            stage.unlink(missing_ok=True)

    def forget_resource(self, resource_id):
        with self.lock:
            resource = self.index.resource(resource_id)
            if not resource:
                return False
            self._forget_resource(resource)
            self._prune_deleted_cache_entries({resource['filename']})
            return True

    def _forget_resource(self, resource, *, require_missing=False):
        filename = resource['filename']
        with self.index.changing_resource_binding(resource['id']), self._sync_index_lock:
            replacements = []
            with self.index.connect() as db:
                db.execute('BEGIN IMMEDIATE')
                parents = {row[0] for row in db.execute('SELECT parent_id FROM content WHERE resource_id=?',
                                                        (resource['id'],))}
                keys = db.execute('SELECT md5,sync_key FROM image_features WHERE image_path=?', (filename,)).fetchone()
                if require_missing:
                    # Acquiring the SQLite writer may have waited behind an
                    # import. Recheck after admission, immediately before DELETE.
                    from services.i18n import t
                    from services.resource_availability import resource_file_present
                    if resource_file_present(self.index.absolute_path(resource)):
                        raise ValueError(t('文件已恢复，本次未删除。请重新确认。'))
                if not self.index.forget_resource(resource['id'], connection=db):
                    raise KeyError(resource['id'])
                db.execute('DELETE FROM image_features WHERE image_path=?', (filename,))
                if keys:
                    for field, cache, key in zip(('md5', 'sync_key'), (self._hashes_cache, self._sync_key_index), keys):
                        if cache is not None and key and cache.get(key) == filename:
                            replacements.append((cache, key, self._feature_replacement(db, field, key)))
            for cache, key, replacement in replacements:
                if replacement is None:
                    cache.pop(key, None)
                else:
                    cache[key] = replacement
            if self._sync_index_building:
                self._deleted_during_sync_build.add(filename)
        return parents

    def _feature_replacement(self, db, field, key):
        rows = db.execute(f'SELECT image_path FROM image_features WHERE {field}=?', (key,))
        return next((name for name, in rows if (Path(self.images_dir) / name).is_file()), None)

    def _prune_deleted_cache_entries(self, filenames):
        # Normal keys were updated transactionally. Sweep transient aliases once
        # per batch, including entries whose feature row was never persisted.
        for key in [key for key, name in self._hashes_cache.items() if name in filenames]:
            self._hashes_cache.pop(key)
        with self._sync_index_lock:
            if self._sync_key_index is not None:
                for key in [key for key, name in self._sync_key_index.items() if name in filenames]:
                    self._sync_key_index.pop(key)

    def review_resource_deletion(self, resource_ids):
        """Capture the exact row and medium to be described in the prompt."""
        from services.resource_availability import resource_file_present
        from services.i18n import t
        with self.lock:
            index = self.index
            reviews = []
            for record in index.resource_records(resource_ids):
                path = index.absolute_path(record)
                existing = resource_file_present(path)
                stamp = file_stamp(path) if existing else None
                if existing and stamp is None:
                    raise OSError(t('准备删除时资源已变更，请重新选择。'))
                reviews.append(DeletionReview(index, record['id'], path, stamp))
            return tuple(reviews)

    def delete_images_batch(self, filepaths, progress_callback=None, cancel_check=None, *,
                            expected_ids=None, reviews=None):
        from services.recycle_bin import recycle_file
        from services.resource_availability import resource_file_present
        from services.i18n import t
        paths = list(dict.fromkeys(filepaths))
        expected_ids = set(expected_ids) if expected_ids is not None else None
        reviewed = ({source_path_key(review.path): review for review in reviews}
                    if reviews is not None else None)
        result = dict(requested=len(paths), deleted=0, missing_cleaned=0, failed=0,
                      cancelled=0, unprocessed=0, failure_details={}, removed_paths=[], affected_parents=set())
        removed_names=set()
        for i, path in enumerate(paths):
            if cancel_check and cancel_check():
                result['cancelled'] = result['unprocessed'] = len(paths) - i
                break
            try:
                with self.lock:
                    review = reviewed.get(source_path_key(path)) if reviewed is not None else None
                    if reviewed is not None and (review is None or review.catalog is not self.index):
                        raise ValueError(t('所选表情或图库已变更，请重新核对。'))
                    resource = (self.index.resource_by_id(review.resource_id) if review is not None
                                else self.index.resource(path))
                    if not resource:
                        raise ValueError('Resource is not owned by this library')
                    if expected_ids is not None and resource['id'] not in expected_ids:
                        raise ValueError('Resource identity changed after deletion confirmation')
                    absolute = self.index.absolute_path(resource)
                    with self.index.changing_resource_binding(resource['id']):
                        existed=resource_file_present(absolute)
                        if review is not None:
                            if source_path_key(absolute) != source_path_key(review.path):
                                raise ValueError(t('已核对的表情路径发生变化，请重新核对。'))
                            if review.stamp is None and existed:
                                raise ValueError(t('文件已恢复，本次未删除。请重新确认。'))
                            if review.stamp is not None and (not existed or file_stamp(absolute) != review.stamp):
                                raise ValueError(t('已核对的表情文件发生变化，本次未删除。'))
                        if existed:
                            recycle_file(absolute, self.library_root)
                            if resource_file_present(absolute):
                                raise OSError('The original file is still present after recycling')
                        try:
                            parents = self._forget_resource(resource, require_missing=True) if (
                                review is not None and review.stamp is None) else self._forget_resource(resource)
                        except Exception:
                            # Recycling can succeed before a catalog write fails.
                            # Revalidate the surviving record as missing in that case.
                            try:self.availability.exists(resource['id'], revalidate=True)
                            except (OSError, sqlite3.Error):pass
                            raise
                    removed_names.add(resource['filename'])
                    result['removed_paths'].append(absolute)
                    result['affected_parents'].update(parents)
                    result['deleted' if existed else 'missing_cleaned'] += 1
            except Exception as exc:
                result['failed'] += 1
                result['failure_details'][path] = str(exc)
            if progress_callback:
                progress_callback(i + 1, len(paths))
        if removed_names:
            with self.lock:
                self._prune_deleted_cache_entries(removed_names)
        from services.send_sound import completed_sound
        completed_sound(self.config,'delete',result['deleted']>0 and not result['failed'] and not result['cancelled'])
        return result

    def delete_image(self, filepath):
        result = self.delete_images_batch([filepath])
        return result['failed'] == 0 and result['deleted'] + result['missing_cleaned'] == 1


    def _persist_sync_key(self, filename, sync_key, file_size, mtime_ns, md5_val=None, strict=False):
        """持久化 sync_key 及其文件状态校验字段到 SQLite features.db"""
        try:
            with self.index.connect(search=False) as conn:
                cursor = conn.cursor()
                cursor.execute("""
                    INSERT INTO image_features (image_path, sync_key, file_size, mtime_ns, md5)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(image_path) DO UPDATE SET
                        sync_key = excluded.sync_key,
                        file_size = excluded.file_size,
                        mtime_ns = excluded.mtime_ns,
                        md5 = COALESCE(excluded.md5, image_features.md5)
                """, (os.path.basename(filename), sync_key, file_size, mtime_ns, md5_val))
                conn.commit()
        except Exception as e:
            print(f"[WARNING] 持久化 sync_key 失败: {e}")
            if strict:
                raise

    def _remove_feature_record(self, filename):
        """从 features.db 移除失效文件的特征记录"""
        try:
            with self.index.connect(search=False) as conn:
                conn.execute("DELETE FROM image_features WHERE image_path = ?", (os.path.basename(filename),))
                conn.commit()
        except Exception as e:
            print(f"[WARNING] 从 features.db 移除记录失败: {e}")

    def _get_sync_key_index(self):
        """
        线程安全、Single-Flight、持久化与增量维护的 sync_key 索引获取函数
        - 仅允许单任务构建，并发线程等待同一结果
        - 全程使用局部字典构建完成后原子发布，禁止暴露半成品
        - 优先从 features.db 批量读取持久化数据，校验 size+mtime_ns，避免全库重复解码
        """
        # 1. 快速检查内存缓存 / 状态同步
        with self._sync_index_lock:
            if self._sync_key_index is not None:
                return self._sync_key_index

            if self._sync_index_building:
                event_to_wait = self._sync_index_event
            else:
                self._sync_index_building = True
                self._sync_index_event.clear()
                event_to_wait = None

        # 并发线程等待构建完成
        if event_to_wait is not None:
            event_to_wait.wait()
            with self._sync_index_lock:
                return self._sync_key_index if self._sync_key_index is not None else {}

        # 2. 当前构建者在局部字典中装配
        local_index = {}
        try:
            if not os.path.exists(self.images_dir):
                with self._sync_index_lock:
                    self._sync_key_index = local_index
                return self._sync_key_index

            from services.hasher import compute_sync_key

            # A. 批量从 features.db 读取持久化数据
            db_records = {}
            try:
                with self.index.connect() as conn:
                    cursor = conn.cursor()
                    cursor.execute("SELECT image_path, sync_key, file_size, mtime_ns FROM image_features WHERE sync_key IS NOT NULL")
                    for row in cursor.fetchall():
                        db_records[row[0]] = (row[1], row[2], row[3])
            except Exception as e:
                print(f"[WARNING] 从 features.db 批量读取 sync_key 失败: {e}")

            # Files already written by an interrupted import are not registered
            # yet; scanning them too lets a retry recognise the orphan as a
            # duplicate instead of writing the same picture a second time.
            known = {r['filename'] for r in self.index.resources()}
            try:
                on_disk = {p.name for p in Path(self.images_dir).iterdir()
                           if p.is_file() and p.suffix.lower().endswith(self.SUPPORTED_FORMATS)}
            except OSError:
                on_disk = set()
            filenames = sorted(known | on_disk)
            missing_or_dirty = []

            for filename in filenames:
                if not filename.lower().endswith(self.SUPPORTED_FORMATS):
                    continue
                # These names come from the selected library's images/ folder.
                # _to_abspath() queries the catalog for each name; rebuilding
                # this index must not issue one SQLite lookup per resource.
                abspath = os.path.join(self.images_dir, filename)
                try:
                    stat_res = os.stat(abspath)
                    cur_size = stat_res.st_size
                    cur_mtime_ns = getattr(stat_res, 'st_mtime_ns', int(stat_res.st_mtime * 1e9))
                except Exception:
                    continue

                cached = db_records.get(filename)
                # 状态校验: size 与 mtime_ns 均一致时安全命中持久化数据
                if cached and cached[0] and cached[1] == cur_size and cached[2] == cur_mtime_ns:
                    local_index.setdefault(cached[0], filename)
                else:
                    missing_or_dirty.append((filename, abspath, cur_size, cur_mtime_ns))

            # B. 对缺失或外部修改的文件增量计算并回填数据库
            if missing_or_dirty:
                records_to_update = []
                for filename, abspath, cur_size, cur_mtime_ns in missing_or_dirty:
                    skey = compute_sync_key(abspath)
                    if skey:
                        local_index.setdefault(skey, filename)
                        records_to_update.append((filename, skey, cur_size, cur_mtime_ns))

                if records_to_update:
                    try:
                        with self._sync_index_lock, self.index.connect(search=False) as conn:
                            cursor = conn.cursor()
                            cursor.executemany("""
                                INSERT INTO image_features (image_path, sync_key, file_size, mtime_ns)
                                VALUES (?, ?, ?, ?)
                                ON CONFLICT(image_path) DO UPDATE SET
                                    sync_key = excluded.sync_key,
                                    file_size = excluded.file_size,
                                    mtime_ns = excluded.mtime_ns
                            """, (row for row in records_to_update if row[0] not in self._deleted_during_sync_build))
                            conn.commit()
                    except Exception as e:
                        print(f"[WARNING] 批量回填 sync_key 到 DB 失败: {e}")

        except Exception as e:
            print(f"[ERROR] 构建 sync_key 索引失败: {e}")
        finally:
            with self._sync_index_lock:
                if self._deleted_during_sync_build:
                    removed_keys = [key for key, name in local_index.items() if name in self._deleted_during_sync_build]
                    for key in removed_keys:
                        del local_index[key]
                    try:
                        with self.index.connect() as db:
                            for key in removed_keys:
                                replacement = self._feature_replacement(db, 'sync_key', key)
                                if replacement is not None:
                                    local_index[key] = replacement
                    except (sqlite3.Error, OSError):
                        pass  # A later import can backfill a missed alternate file.
                    self._deleted_during_sync_build.clear()
                self._sync_key_index = local_index
                self._sync_index_building = False
                self._sync_index_event.set()

        return self._sync_key_index

    def _calculate_pixel_hash(self, img):
        """计算图片纯像素数据的 MD5 哈希值，用于精准去重"""
        try:
            if img.mode != 'RGBA':
                img = img.convert('RGBA')
            return hashlib.md5(img.tobytes()).hexdigest()
        except Exception as e:
            print(f"[WARNING] 计算像素哈希失败: {e}")
            return None

    def _calculate_bytes_hash(self, data_bytes):
        """计算二进制数据的 MD5 哈希值"""
        return hashlib.md5(data_bytes).hexdigest()

    def is_animated(self, filepath):
        """判断图片是否为动图格式"""
        ext = os.path.splitext(filepath)[1].lower()
        return ext in ['.gif', '.webp']

    @staticmethod
    def parse_tags(tags_str):
        if not tags_str: return []
        tags = []
        for t in tags_str.split(' '):
            if t and t not in tags:
                tags.append(t)
        return tags

    @staticmethod
    def serialize_tags(tags_list):
        return " ".join(tags_list)

    @staticmethod
    def merge_tags(existing_tags_str, new_tags_str):
        existing_list = StorageService.parse_tags(existing_tags_str)
        new_list = StorageService.parse_tags(new_tags_str)
        for tag in new_list:
            if tag not in existing_list:
                existing_list.append(tag)
        return StorageService.serialize_tags(existing_list)

    @staticmethod
    def remove_tags(existing_tags_str, remove_tags_str):
        existing_list = StorageService.parse_tags(existing_tags_str)
        remove_list = StorageService.parse_tags(remove_tags_str)
        final_list = [tag for tag in existing_list if tag not in remove_list]
        return StorageService.serialize_tags(final_list)

    def generate_new_filename(self, extension=".png"):
        timestamp = datetime.now().strftime("%Y%m%d%H%M%S%f")
        return f"{timestamp}{extension}"

    @staticmethod
    def detect_format_magic(data_bytes: bytes) -> str:
        """
        根据文件魔数识别真实格式
        返回值: 'tgs', 'webm', 'webp', 'gif', 'png', 'jpeg', 'apng', 'bmp', 'tiff', 或 'unknown'
        """
        if not data_bytes or len(data_bytes) < 4:
            return "unknown"

        # TGS 是 gzip 压缩的 Lottie JSON，不能把所有 gzip 都当成贴纸。
        if data_bytes[:2] == b"\x1f\x8b":
            try:
                from services.tgs_converter import read_tgs_json
                read_tgs_json(data_bytes)
                return "tgs"
            except ValueError:
                pass

        # WebM / Matroska 魔数: 1A 45 DF A3
        if data_bytes.startswith(b"\x1a\x45\xdf\xa3"):
            return "webm"

        # RIFF 容器 (WebP): RIFF....WEBP
        if data_bytes.startswith(b"RIFF") and len(data_bytes) >= 12 and data_bytes[8:12] == b"WEBP":
            return "webp"

        # GIF 魔数: GIF87a / GIF89a
        if data_bytes.startswith(b"GIF87a") or data_bytes.startswith(b"GIF89a"):
            return "gif"

        # PNG 魔数: 89 50 4E 47 0D 0A 1A 0A
        if data_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
            # 检查是否为 APNG
            if b"acTL" in data_bytes[:1024]:
                return "apng"
            return "png"

        # JPEG 魔数: FF D8 FF
        if data_bytes.startswith(b"\xff\xd8\xff"):
            return "jpeg"

        # BMP 魔数: BM
        if data_bytes.startswith(b"BM"):
            return "bmp"

        # TIFF 魔数: II*\x00 或 MM\x00*
        if data_bytes.startswith(b"II*\x00") or data_bytes.startswith(b"MM\x00*"):
            return "tiff"

        return "unknown"

    def _convert_source_to_standard_bytes(self, data_bytes: bytes, source_path=None) -> tuple[bytes, str, bool]:
        """
        魔数识别并对动态格式进行归一化转码
        返回: (standard_bytes, format_type, is_animated)
        若转码失败则抛出异常或返回 None
        """
        fmt = self.detect_format_magic(data_bytes)

        # 矢量动画先渲染为 GIF，再复用 GIF 的单帧归一化和去重流程。
        if fmt == "tgs":
            from services.tgs_converter import convert_tgs
            return self._convert_source_to_standard_bytes(convert_tgs(data_bytes, "gif"))

        # 1. 动态 WebM 视频 -> 转为 GIF
        if fmt == "webm":
            from services.webm_converter import (
                is_ffmpeg_available, convert_video_to_gif, webm_single_frame_png,
            )
            if not is_ffmpeg_available():
                raise RuntimeError("FFmpeg 缺失或不可用，无法转换 WebM 动态贴纸")

            import tempfile
            temp_in = None
            temp_out = None
            need_clean_in = False
            try:
                # 写入临时文件供 FFmpeg 读取（若已有 source_path 且格式相符则直接使用，否则写入临时文件）
                if source_path and os.path.exists(source_path):
                    temp_in = source_path
                    need_clean_in = False
                else:
                    fd_in, temp_in = tempfile.mkstemp(suffix=".webm")
                    with os.fdopen(fd_in, "wb") as f:
                        f.write(data_bytes)
                    need_clean_in = True

                # 单帧不经过 fps/调色板，保留原尺寸和完整 alpha。
                single_png = webm_single_frame_png(temp_in)
                if single_png is not None:
                    return single_png, "png", False

                fd_out, temp_out = tempfile.mkstemp(suffix=".gif")
                os.close(fd_out)

                convert_video_to_gif(temp_in, temp_out)

                if not os.path.exists(temp_out) or os.path.getsize(temp_out) == 0:
                    raise RuntimeError("FFmpeg 转换输出文件无效或为空")

                with open(temp_out, "rb") as f:
                    gif_bytes = f.read()

                # 校验转换后的 GIF
                with Image.open(io.BytesIO(gif_bytes)) as test_img:
                    n_frames = getattr(test_img, "n_frames", 1)
                    if n_frames < 1:
                        raise RuntimeError("转换后的 GIF 图像帧数无效")

                return gif_bytes, "gif", True
            finally:
                if temp_in and need_clean_in and os.path.exists(temp_in):
                    try:
                        os.remove(temp_in)
                    except Exception:
                        pass
                if temp_out and os.path.exists(temp_out):
                    try:
                        os.remove(temp_out)
                    except Exception:
                        pass

        # 2. WebP 格式：判断是动态还是静态
        if fmt == "webp":
            try:
                with Image.open(io.BytesIO(data_bytes)) as img:
                    is_animated = getattr(img, "is_animated", False) and getattr(img, "n_frames", 1) > 1
            except Exception as e:
                raise RuntimeError(f"解析 WebP 图像失败: {e}")

            if is_animated:
                from services.webm_converter import convert_animated_webp_to_gif
                try:
                    gif_bytes = convert_animated_webp_to_gif(data_bytes)
                    with Image.open(io.BytesIO(gif_bytes)) as test_img:
                        if getattr(test_img, "n_frames", 1) < 1:
                            raise RuntimeError("转换后的 GIF 帧数无效")
                    return gif_bytes, "gif", True
                except Exception as e:
                    raise RuntimeError(f"动态 WebP 转 GIF 失败: {e}")
            else:
                # 静态 WebP 不转为 GIF，保持现有静态处理方式
                return data_bytes, "webp", False

        # 3. APNG 格式 -> 转换为 GIF
        if fmt == "apng":
            try:
                from services.qq_extractor import QQExtractor
                import tempfile
                fd_in, temp_in = tempfile.mkstemp(suffix=".png")
                with os.fdopen(fd_in, "wb") as f:
                    f.write(data_bytes)
                temp_gif = None
                try:
                    temp_gif = QQExtractor.convert_apng_to_gif(temp_in)
                    if temp_gif and os.path.exists(temp_gif):
                        with open(temp_gif, "rb") as f:
                            gif_bytes = f.read()
                        return gif_bytes, "gif", True
                    else:
                        raise RuntimeError("APNG 转换 GIF 失败")
                finally:
                    if os.path.exists(temp_in):
                        try:
                            os.remove(temp_in)
                        except Exception:
                            pass
                    if temp_gif and os.path.exists(temp_gif):
                        try:
                            os.remove(temp_gif)
                        except Exception:
                            pass
            except Exception as e:
                raise RuntimeError(f"APNG 转 GIF 异常: {e}")

        # 4. 普通 GIF / PNG / JPEG / BMP / TIFF
        # GIF 不能仅依据文件格式判定为动图：剪贴板发送静态图片时，
        # services.clipboard 会将 PNG 转换为单帧 GIF。单帧 GIF 应先还原为
        # 静态 PNG，使其进入现有的 RGBA 清理与像素哈希去重流程。
        if fmt == "gif":
            try:
                with Image.open(io.BytesIO(data_bytes)) as img:
                    n_frames = getattr(img, "n_frames", 1)
                    if n_frames <= 1:
                        img.seek(0)
                        rgba_img = img.convert("RGBA").copy()
                        output_io = io.BytesIO()
                        rgba_img.save(output_io, format="PNG", optimize=True)
                        return output_io.getvalue(), "png", False
            except Exception as e:
                raise RuntimeError(f"解析单帧 GIF 失败: {e}")

            # 多帧 GIF 保留原始数据，继续走动态资源流程。
            return data_bytes, "gif", True

        return data_bytes, fmt, False

    @_storage_locked
    def _normalized_media(self, data_bytes, *, source_path=None, pil_source=None, on_decoded=None):
        clean_img = None
        if pil_source is not None:
            img = pil_source
            is_animated = False
            final_ext = '.png'
        else:
            norm_bytes, norm_fmt, is_norm_animated = self._convert_source_to_standard_bytes(data_bytes, source_path)
            img = Image.open(io.BytesIO(norm_bytes))
            decoded_animated = bool(getattr(img, "is_animated", False))
            is_animated = decoded_animated or is_norm_animated
            final_ext = '.gif' if is_animated else '.png'

        if on_decoded is not None:
            on_decoded(decoded_animated if pil_source is None else False)

        # 步骤 2：清洗与编码
        if is_animated:
            # 动态资源（GIF）保留原始帧与透明通道，对转换后的最终 GIF 执行哈希
            final_bytes = norm_bytes
            file_hash = self._calculate_bytes_hash(final_bytes)
        else:
            # 静态资源（静态 WebP/PNG/JPG/BMP 等）
            if img.mode != 'RGBA':
                img = img.convert('RGBA')

            clean_img = Image.new('RGBA', img.size)
            clean_img.paste(img, (0, 0))

            output_io = io.BytesIO()
            clean_img.save(output_io, format="PNG", optimize=True)
            final_bytes = output_io.getvalue()
            final_ext = '.png'

            # 语义钉死：写入 image_features.md5 的值一律是 file_md5
            file_hash = self._calculate_bytes_hash(final_bytes)

        return final_bytes, final_ext, file_hash, clean_img

    def _standardize_and_save(self, data_bytes, original_ext, source_path=None, pil_source=None, strict=False, force_new=False, on_decoded=None):
        from services.crash_evidence import import_stage
        import_stage(self.import_context,'decode')
        stage = "清洗失败"
        try:
            final_bytes, final_ext, file_hash, clean_img = self._normalized_media(
                data_bytes, source_path=source_path, pil_source=pil_source, on_decoded=on_decoded)
            is_animated = clean_img is None

            import_stage(self.import_context,'store')
            stage = "索引保存失败"
            # L1 快路径：用最终入库文件的 file_md5 在 _hashes_cache 中查找
            self.import_context.normalized=(final_bytes,final_ext,file_hash)
            if not force_new and file_hash and file_hash in self._hashes_cache:
                existing_filename = self._hashes_cache[file_hash]
                existing_path = self._to_abspath(existing_filename)
                if os.path.exists(existing_path):
                    self._repair_saved_index(existing_path, file_hash, strict=strict)
                    return existing_path, True
                else:
                    del self._hashes_cache[file_hash]

            # L2 也扫描已落盘但缺少哈希记录的资源，支持重启后的恢复。
            pixel_hash = self._calculate_pixel_hash(clean_img) if not is_animated else None
            skey = f"f:{file_hash}" if is_animated else (f"p:{pixel_hash}" if pixel_hash else None)
            if skey and not force_new:
                sync_index = self._get_sync_key_index()
                existing_filename = sync_index.get(skey)
                if existing_filename:
                    existing_path = self._to_abspath(existing_filename)
                    if os.path.exists(existing_path):
                        self._repair_saved_index(existing_path, file_hash, strict=strict)
                        return existing_path, True
                    with self._sync_index_lock:
                        sync_index.pop(skey, None)
                    self._remove_feature_record(existing_filename)

            # 步骤 4：正式写入磁盘
            stage = "图片写入失败"
            filename = self.generate_new_filename(final_ext)
            filepath = os.path.join(self.images_dir, filename)

            with open(filepath, 'wb') as f:
                f.write(final_bytes)

            if file_hash:
                stage = "索引保存失败"
                self._hashes_cache[file_hash] = filename
                self._save_hashes(strict=strict)

            # 获取落盘后的准确文件状态
            try:
                stat_res = os.stat(filepath)
                cur_size = stat_res.st_size
                cur_mtime_ns = getattr(stat_res, 'st_mtime_ns', int(stat_res.st_mtime * 1e9))
            except Exception:
                cur_size = len(final_bytes)
                cur_mtime_ns = 0

            # 同步维护内存中的 sync_key 索引并持久化（强制覆盖，防止被失效旧键阻挡）
            if not is_animated:
                pixel_hash = self._calculate_pixel_hash(clean_img)
                if pixel_hash:
                    skey = f"p:{pixel_hash}"
                    with self._sync_index_lock:
                        self._get_sync_key_index()[skey] = filename
                    self._persist_sync_key(filename, skey, cur_size, cur_mtime_ns, md5_val=file_hash, strict=strict)
            else:
                skey = f"f:{file_hash}"
                with self._sync_index_lock:
                    self._get_sync_key_index()[skey] = filename
                self._persist_sync_key(filename, skey, cur_size, cur_mtime_ns, md5_val=file_hash, strict=strict)

            self._images_dirty = True
            return self._to_abspath(filename), False

        except Exception as e:
            trace=getattr(self.import_context,'import_trace',None)
            if trace:trace.failure(e)
            print(f"[ERROR] {stage}: {e}")
            if strict:
                raise RuntimeError(f"{stage}: {e}") from e
            return None, False

    def _repair_saved_index(self, filepath, file_hash, strict=False):
        """重复文件也补齐持久化索引，恢复此前落盘后中断的入库。"""
        filename = self._to_filename(filepath)
        # 像素相同的文件编码可能不同；数据库记录必须使用实际落盘字节的哈希。
        with open(filepath, "rb") as source:
            actual_hash = self._calculate_bytes_hash(source.read())
        self._hashes_cache[file_hash] = filename
        self._hashes_cache[actual_hash] = filename
        self._save_hashes(strict=strict)
        file_hash = actual_hash
        with Image.open(filepath) as image:
            animated = getattr(image, "is_animated", False)
            skey = f"f:{file_hash}" if animated else f"p:{self._calculate_pixel_hash(image)}"
        stat = os.stat(filepath)
        self._persist_sync_key(filename, skey, stat.st_size, stat.st_mtime_ns, file_hash, strict=strict)
        index = self._get_sync_key_index()
        with self._sync_index_lock:
            index[skey] = filename
        self._images_dirty = True

    def _save_qimage_source(self, qimage, *, on_decoded=None):
        """
        保存剪贴板或传入的 QImage 对象
        针对静态位图在内存中直接转换为 RGBA PIL Image，消除多余的 Qt PNG 压缩与 PIL 二进制解码
        """
        from PySide6.QtGui import QImage
        if not isinstance(qimage, QImage) or qimage.isNull():
            return None, False

        try:
            qimg_rgba = qimage.convertToFormat(QImage.Format.Format_RGBA8888)
            w, h = qimg_rgba.width(), qimg_rgba.height()
            ptr = qimg_rgba.constBits()
            pil_img = Image.frombuffer("RGBA", (w, h), bytes(ptr), "raw", "RGBA", 0, 1)
            return self._standardize_and_save(None, ".png", pil_source=pil_img, on_decoded=on_decoded)
        except Exception as e:
            print(f"[WARNING] QImage 快速转 PIL 失败，回退至兼容模式: {e}")
            from PySide6.QtCore import QByteArray, QBuffer, QIODevice
            byte_array = QByteArray()
            buffer = QBuffer(byte_array)
            buffer.open(QIODevice.WriteOnly)
            qimage.save(buffer, "PNG")
            return self._standardize_and_save(byte_array.data(), ".png", on_decoded=on_decoded)

    def _save_file_source(self, source_path, strict=False, *, on_decoded=None):
        from services.crash_evidence import import_stage
        import_stage(self.import_context,'resolve')
        if not os.path.exists(source_path):
            if strict:
                raise FileNotFoundError(source_path)
            return None, False

        try:
            with open(source_path, 'rb') as f:
                data_bytes = f.read()

            _, ext = os.path.splitext(source_path)
            ext = ext.lower()
            if not ext:
                ext = ".png"

            return self._standardize_and_save(data_bytes, ext, source_path=source_path, strict=strict, on_decoded=on_decoded)
        except Exception as e:
            if strict:
                raise
            print(f"[ERROR] 文件入库失败: {e}")
            return None, False
