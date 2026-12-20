"""All desktop inputs share this small importer and the upstream codecs."""
from dataclasses import dataclass, field
from pathlib import Path
from services.crash_evidence import import_stage
from services.library_index import ROOT

MAX_IMPORT_BYTES=256*1024**2


@dataclass(repr=False)
class ImportBytes:
    """Owned virtual-file bytes, never a retained QMimeData/IDataObject."""
    data: bytes
    fallback_url: str = ''

    def take(self):
        data,self.data=self.data,b''
        return data


@dataclass(frozen=True)
class ImportTarget:
    parent_node: str = ROOT
    insert_position: int | None = None


@dataclass
class ImportResult:
    paths: list[str] = field(default_factory=list)
    imported: int = 0
    duplicates: int = 0
    errors: dict[str, str] = field(default_factory=dict)
    cancelled: int = 0


@dataclass(frozen=True)
class StableImportDestination:
    """Snapshot a named root destination at submission, then mutate by ID only."""
    name: str
    library_id: str
    node_id: str | None

    @classmethod
    def capture(cls,index,name):
        with index.connect(search=False) as db:
            row=db.execute("""SELECT value,(SELECT id FROM nodes WHERE parent_id=? AND name=?)
                              FROM library_meta WHERE key='library_id'""",(ROOT,name)).fetchone()
        if not row:
            from services.i18n import t
            raise ValueError(t('目标图库已改变，无法安全继续'))
        return cls(name,row[0],row[1])

    def still_present(self,index,node_id):
        with index.connect(search=False) as db:
            return bool(db.execute("""SELECT 1 FROM nodes,library_meta
                                    WHERE id=? AND key='library_id' AND value=?""",
                                    (node_id,self.library_id)).fetchone())

    def bind(self,index):
        if self.node_id is not None:
            if not self.still_present(index,self.node_id):
                from services.i18n import t
                raise ValueError(t('目标分类已改变，无法安全继续'))
            return self.node_id
        # Absent when the user submitted: create at execution, never adopt a
        # same-name category which appeared while this import was waiting.
        return index.create_node(self.name,expected_library=self.library_id)


@dataclass(frozen=True)
class ProgressiveImport:
    """A custom operation which publishes its own *committed* category relationships.
    Package import/migration callables retain their existing final reconciliation.
    """
    run: object


class ImportSkipped(Exception):
    """The user skipped only this item; not an import failure."""


@dataclass
class DuplicateCandidate:
    existing: str
    source: object
    target: ImportTarget
    before: tuple | None = None
    checkpoint: tuple | None = None
    already_placed: bool = False


class DeferredDuplicates:
    """Keep insertion anchors in each parent's mixed stream while scanning a batch."""

    def __init__(self):
        self.candidates = []
        self.unanchored = {}
        self.placed = {}

    def append(self, candidate, resource_id):
        parent = candidate.target.parent_node
        candidate.already_placed = ('resource', resource_id) in self.placed.get(parent, ())
        self.candidates.append(candidate)
        self.unanchored.setdefault(parent, []).append(candidate)

    def accept(self, parent, entry):
        self.placed.setdefault(parent, set()).add(entry)
        for candidate in self.unanchored.pop(parent, ()):
            candidate.before = entry

    def destinations(self, index, decisions):
        """Use the next surviving entry when an anchor will itself be moved."""
        moving = {}
        plans = []
        for candidate, decision in zip(self.candidates, decisions):
            parent = candidate.target.parent_node
            eligible = decision == 'reuse' and not candidate.already_placed
            if eligible:
                record = index.resource(candidate.existing)
                if record:
                    entries = moving.setdefault(parent, set())
                    entry = ('resource', record['id'])
                    eligible = entry not in entries
                    entries.add(entry)
            plans.append((candidate, decision, eligible))
        anchors = {}
        for parent, entries in moving.items():
            next_entry = None
            anchors[parent] = {}
            for entry in reversed(index.content(parent)):
                key = (entry['kind'], entry['id'])
                if key in entries:
                    anchors[parent][key] = next_entry
                else:
                    next_entry = key
        for candidate, decision, eligible in plans:
            parent = candidate.target.parent_node
            before = anchors.get(parent, {}).get(candidate.before, candidate.before)
            position = index.insertion_slot(parent, before, candidate.target.insert_position if before else None)
            yield candidate, decision, eligible, ImportTarget(parent, position)


class ImportDeferred(Exception):
    """Collected for this desktop batch; no relation has been accepted yet."""


class ResourceImporter:
    def __init__(self, storage):
        self.storage = storage

    def _accept(self, saved, duplicate, source_name, target, library_added_seq=None, *, reposition_duplicate=False):
        if not saved:
            raise RuntimeError("Resource could not be saved")
        import_stage(self.storage.import_context,'store')
        index = self.storage.index
        checkpoint = getattr(self.storage.import_context, 'checkpoint', None)
        resource_id = index.register(saved, source_name, library_added_seq=library_added_seq, target=target,
                       checkpoint=checkpoint, duplicate=duplicate,
                       kept=getattr(self.storage.import_context,'duplicate_choice','')=='keep' and not duplicate,
                       reposition_duplicate=reposition_duplicate)
        self.storage.import_context.registered_id = resource_id
        return saved, duplicate

    def file(self, source, target=ImportTarget(), strict=False, *, library_added_seq=None):
        decoded = []
        # The first deduplication index build scans the existing library. It
        # owns its own single-flight lock and need not block gallery ordering.
        self.storage._get_sync_key_index()
        with self.storage.lock:
            self._validate_target(target)
            saved, duplicate = self.storage._save_file_source(source, strict=strict, on_decoded=decoded.append)
            if not saved:
                return None, False
            normalized=getattr(self.storage.import_context,'normalized',None)
        if duplicate and getattr(self.storage.import_context,'checkpoint',None) and not self.storage.index.resource(saved):
            # A crash may leave validated bytes/features but no accepted catalog
            # resource. Reuse those bytes as a new acceptance, not a user conflict.
            duplicate=False
        animated = decoded[-1] if decoded and not duplicate else None
        if duplicate:
            self._defer_duplicate(saved,source,target)
            saved,duplicate,animated=self._resolve_duplicate(saved,source,normalized,decoded[-1] if decoded else None)
        with self.storage.lock:
            result = self._accept(saved, duplicate, Path(source).name, target, library_added_seq)
        self._notify(saved,duplicate,target,animated=animated)
        return result

    def image(self, image, target=ImportTarget()):
        decoded = []
        self.storage._get_sync_key_index()
        with self.storage.lock:
            self._validate_target(target)
            saved, duplicate = self.storage._save_qimage_source(image, on_decoded=decoded.append)
            if not saved:
                return None, False
            normalized=getattr(self.storage.import_context,'normalized',None)
        animated = decoded[-1] if decoded and not duplicate else None
        if duplicate:
            self._defer_duplicate(saved,image,target)
            saved,duplicate,animated=self._resolve_duplicate(saved,image,normalized,decoded[-1] if decoded else None)
        with self.storage.lock:
            result = self._accept(saved, duplicate, Path(saved).name, target)
        self._notify(saved,duplicate,target,animated=animated)
        return result

    def _resolve_duplicate(self,saved,source,normalized,animated):
        resolver=getattr(self.storage.import_context,'duplicate_resolver',None)
        if not resolver:return saved,True,None
        # No storage/database lock is held while the GUI waits for a choice.
        decision=resolver(saved,source)
        if decision=='reuse':return saved,True,None
        if decision=='skip':
            context=self.storage.import_context
            context.skipped=getattr(context,'skipped',0)+1
            raise ImportSkipped()
        if decision=='keep':
            with self.storage.lock:
                kept,duplicate=self.storage._standardize_and_save(normalized[0],normalized[1],strict=True,force_new=True)
                return kept,duplicate,animated
        if decision=='replace':
            result=self.storage.replace_normalized(saved,normalized)
            return result,True,animated
        raise ValueError('Unknown duplicate decision')

    def _defer_duplicate(self,saved,source,target):
        pending=getattr(self.storage.import_context,'deferred_duplicates',None)
        if pending is None:return
        before=None
        entries=self.storage.index.content(target.parent_node)
        position=max(0,target.insert_position or 0)
        if position<len(entries):
            entry=entries[position];before=(entry['kind'],entry['id'])
        record = self.storage.index.resource(saved)
        pending.append(DuplicateCandidate(saved,source,target,before,getattr(self.storage.import_context,'checkpoint',None)),
                       record['id'] if record else None)
        raise ImportDeferred()

    def _notify(self,saved,duplicate=False,target=ImportTarget(),*,animated=None):
        context = self.storage.import_context
        committed = getattr(context, 'committed', None)
        accepted = getattr(context, 'accepted', None)
        if accepted is not None:
            accepted.append((saved, duplicate))
        pending = getattr(context, 'deferred_duplicates', None)
        if pending is not None:
            pending.accept(target.parent_node, ('resource', context.registered_id))
        if committed:
            committed([saved], {ROOT, target.parent_node})
        # QQ has committed the root, but must bind its real destination before
        # any optional metadata I/O. It releases this *item* after that boundary.
        held = getattr(context, 'held_animations', None)
        if held is not None:
            held.append((saved, context.registered_id, animated))
        else:
            self._store_animation(saved, context.registered_id, animated)
        covers = getattr(context, 'category_covers', None)
        if covers is not None:
            covers.offer(target.parent_node, context.registered_id, saved)
        else:
            self.storage.ensure_category_icon(target.parent_node, saved)
        if getattr(self.storage.import_context,'job_id',None):return
        if not self.storage.import_listeners:return
        record=self.storage.index.resource(saved)
        if record:
            for listener in tuple(self.storage.import_listeners):
                try:listener(record['id'])
                except Exception as exc:print('[OCR] Import remains successful:',exc)

    def _store_animation(self, saved, resource_id, animated):
        import sqlite3
        from services.animation_attributes import store_import_animation
        changed = getattr(self.storage.import_context, 'animation_updates', None)
        try:
            missing = store_import_animation(self.storage, saved, animated, expected_id=resource_id, changed=changed)
        except (OSError, ValueError, sqlite3.Error):
            missing = resource_id
        backfill = getattr(self.storage, 'animation_backfill', None)
        if missing and backfill is not None:
            backfill.requested.emit(missing)
        if changed is not None and len(changed) >= 32:
            self.publish_animation_updates()

    def finish_held_animations(self):
        held = getattr(self.storage.import_context, 'held_animations', None)
        if held:
            for args in held:
                self._store_animation(*args)
            held.clear()

    def publish_animation_updates(self):
        changed = getattr(self.storage.import_context, 'animation_updates', None)
        if changed:
            backfill = getattr(self.storage, 'animation_backfill', None)
            if backfill is not None:
                backfill.changed.emit(changed.copy())
            changed.clear()

    def _validate_target(self, target):
        cancelled=getattr(self.storage.import_context,'cancelled',None)
        if cancelled and cancelled():raise InterruptedError()
        with self.storage.index.connect() as db:
            if not db.execute("SELECT 1 FROM nodes WHERE id=?", (target.parent_node,)).fetchone():
                raise KeyError(target.parent_node)

    def paths(self, sources, target=ImportTarget(), progress=None):
        result = ImportResult()
        self._validate_target(target)

        def visit(source, destination):
            cancelled=getattr(self.storage.import_context,'cancelled',None)
            if cancelled and cancelled():raise InterruptedError()
            path = Path(source)
            try:
                if path.is_symlink() or (hasattr(path, 'is_junction') and path.is_junction()):
                    raise ValueError("Folder import does not follow links or junctions")
                if path.is_dir():
                    # Never recursively import the active library into itself.
                    if self.storage.index.root == path.resolve() or self.storage.index.root.is_relative_to(path.resolve()):
                        raise ValueError("Cannot import the library or an ancestor into itself")
                    siblings = [n for n in self.storage.index.nodes() if n['parent_id'] == destination.parent_node and n['name'] == path.name]
                    node = siblings[0]['id'] if siblings else self.storage.index.create_node(path.name, destination.parent_node,
                        position=destination.insert_position)
                    if siblings and destination.insert_position is not None:
                        self.storage.index.move_node(node, destination.parent_node, destination.insert_position)
                    pending = getattr(self.storage.import_context, 'deferred_duplicates', None)
                    if pending is not None:
                        pending.accept(destination.parent_node, ('node', node))
                    committed=getattr(self.storage.import_context,'committed',None)
                    if committed:committed([],{destination.parent_node,node})
                    for offset,child in enumerate(sorted(path.iterdir(), key=lambda p: p.name.casefold())):
                        if child.is_dir() or child.suffix.lower() in self.storage.SUPPORTED_FORMATS:
                            visit(child, ImportTarget(node,offset))
                    return
                saved, duplicate = self.file(str(path), destination, strict=True)
                result.paths.append(saved)
                if duplicate:
                    result.duplicates += 1
                else:
                    result.imported += 1
                if progress:
                    progress(result.imported + result.duplicates + len(result.errors), str(path))
            except ImportDeferred:
                pass
            except ImportSkipped:
                result.cancelled+=1
            except InterruptedError:
                raise
            except KeyError:
                if getattr(self.storage.import_context,'checkpoint',None):
                    from services.task_recovery import RecoveryWait
                    raise RecoveryWait('目标分类已改变，无法安全继续')
                raise
            except Exception as exc:
                trace=getattr(self.storage.import_context,'import_trace',None)
                if trace:trace.failure(exc)
                result.errors[str(path)] = str(exc)

        for offset, source in enumerate(sources):
            position = (0 if target.insert_position is None else target.insert_position) + offset
            try:visit(source, ImportTarget(target.parent_node, position))
            except InterruptedError:break
        return result
