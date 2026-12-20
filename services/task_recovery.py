"""Import source manifests and commit receipts in the existing library database."""
import json
from pathlib import Path
from services.library_index import ROOT


class RecoveryWait(Exception):
    """Keep the manifest and require a later explicit user action."""


def write_checkpoint(db, key, **changes):
    row = db.execute('SELECT payload FROM task_checkpoints WHERE task_id=? AND unit_id=?', key).fetchone()
    if not row:
        return
    value = json.loads(row[0]); value.update(changes)
    db.execute('UPDATE task_checkpoints SET payload=? WHERE task_id=? AND unit_id=?',
               (json.dumps(value, ensure_ascii=False), *key))


def source_identity(path):
    stat = Path(path).stat()
    return [stat.st_size, stat.st_mtime_ns, stat.st_dev, stat.st_ino]


class ImportCheckpoint:
    def __init__(self, storage, job_id):
        self.storage, self.index, self.id = storage, storage.index, job_id
        self.units = {}

    @staticmethod
    def discover(index):
        with index.connect(search=False) as db:
            # Use a single read snapshot for both owners. A worker might commit
            # the handoff between reading the job metadata and the import rows.
            db.execute('BEGIN')
            headers=ImportCheckpoint._headers(db)
            retired=ImportCheckpoint._legacy_handoffs(db,headers)
            return [(key,header) for key,header in headers if key not in retired]

    @staticmethod
    def _headers(db):
        return [(r[0],json.loads(r[1])) for r in db.execute(
            "SELECT task_id,payload FROM task_checkpoints WHERE unit_id='' AND kind='import'")]

    @staticmethod
    def _legacy_handoffs(db,headers):
        """Earlier builds might have durably established OCR without retiring import."""
        if not headers:return set()
        records=dict(db.execute("SELECT key,value FROM library_meta WHERE key IN ('ocr_task_jobs','ocr_task_summary')"))
        jobs={job['id']:job for job in json.loads(records.get('ocr_task_jobs','[]'))}
        summary=json.loads(records.get('ocr_task_summary','{}'))
        if summary.get('id'):jobs.setdefault(summary['id'],summary)
        handed_off=set()
        for key,header in headers:
            job=jobs.get(key,{})
            if job.get('origin')!='import' or not job.get('total'):continue
            units=ImportCheckpoint._read_units(db,key)
            # Do not infer upload completion from a same-ID OCR row or a
            # partially recoverable source manifest.
            if not header.get('unsupported') and not header.get('planned'):continue
            if any(unit.get('state') not in {'done','skipped','failed'} for unit in units):continue
            if job.get('state') not in {'completed','cancelled'}:
                expected={unit['resource'] for unit in units
                          if unit.get('state')=='done' and unit.get('resource')}
                receipts={row[0] for row in db.execute(
                    "SELECT unit_id FROM task_checkpoints WHERE task_id=? AND kind='ocr' AND unit_id!=''",(key,))}
                # A deleted resource is no longer part of the OCR handoff.
                if not receipts or any(db.execute('SELECT 1 FROM resources WHERE id=?',(rid,)).fetchone()
                                       for rid in expected-receipts):continue
            handed_off.add(key)
        return handed_off

    @staticmethod
    def retire_legacy_handoffs(db):
        keys=ImportCheckpoint._legacy_handoffs(db,ImportCheckpoint._headers(db))
        if keys:
            db.executemany("DELETE FROM task_checkpoints WHERE task_id=? AND kind='import'",[(key,) for key in keys])

    @staticmethod
    def dismissed_notifications(index):
        return {task_id for task_id, value in ImportCheckpoint.discover(index)
                if value.get('notification_dismissed')}

    def dismiss_notification(self, dismissed=True):
        # A UI acknowledgement is not abandonment; keep the manifest and units.
        with self.index.connect(search=False) as db:
            write_checkpoint(db, (self.id, ''), notification_dismissed=dismissed)

    def create(self, sources, target, before, delete_after, *, resolve_before=False, unsupported=False):
        value = dict(sources=[str(Path(s).absolute()) for s in sources], parent=target.parent_node, before=before,
                     position=0 if target.insert_position is None else target.insert_position,
                     delete_after=delete_after, planned=False)
        with self.index.connect(search=False) as db:
            if resolve_before and target.insert_position is not None and target.insert_position >= 0:
                row = db.execute(
                    "SELECT resource_id,node_id FROM content WHERE parent_id=? ORDER BY position LIMIT 1 OFFSET ?",
                    (target.parent_node or ROOT, target.insert_position)).fetchone()
                if row:
                    before = ('resource',row[0]) if row[0] else ('node',row[1])
                    value['before'] = before
            if unsupported:
                value['unsupported'] = True
            db.execute('INSERT INTO task_checkpoints VALUES (?,?,?,?)',
                       (self.id, '', 'import', json.dumps(value, ensure_ascii=False)))
        return before

    @staticmethod
    def resume_block_reason(header, units):
        if not header:
            return '此任务没有可靠的恢复清单'
        if header.get('unsupported'):
            return '此任务需要重新提供来源，不能安全重放'
        if header.get('delete_after'):
            return '删除来源任务需人工核对，不能自动重放'
        if any(unit.get('state')=='uncertain' for unit in units):
            return '保留两者、替换或删除来源的执行结果需人工核对，不能自动重放'
        return ''

    def launch(self, target, before, *, resuming=False):
        """Check the previously committed manifest and resolve its anchor off the GUI."""
        with self.index.connect(search=False) as db:
            db.execute('BEGIN')
            row=db.execute("SELECT payload FROM task_checkpoints WHERE task_id=? AND unit_id='' AND kind='import'",
                           (self.id,)).fetchone()
            if not row:
                raise RecoveryWait('此任务没有可靠的恢复清单')
            header=json.loads(row[0])
            if resuming:
                reason=self.resume_block_reason(header,self._read_units(db,self.id))
                if reason:
                    raise RecoveryWait(reason)
            position=target.insert_position
            if before is not None:
                column='resource_id' if before[0]=='resource' else 'node_id'
                row=db.execute(f'SELECT position FROM content WHERE parent_id=? AND {column}=?',
                               (target.parent_node,before[1])).fetchone()
                position=(db.execute('SELECT COUNT(*) FROM content WHERE parent_id=? AND position<?',
                                     (target.parent_node,row[0])).fetchone()[0] if row else None)
        if resuming and header.get('notification_dismissed'):
            self.dismiss_notification(False)
        return header,position

    @staticmethod
    def _read_units(db,job_id):
        return [json.loads(row[0]) for row in db.execute(
            "SELECT payload FROM task_checkpoints WHERE task_id=? AND kind='import' AND unit_id!='' ORDER BY rowid",
            (job_id,))]

    def prepare(self):
        with self.index.connect(search=False) as db:
            row=db.execute("SELECT payload FROM task_checkpoints WHERE task_id=? AND kind='import' AND unit_id=''",
                           (self.id,)).fetchone()
            if not row:raise RecoveryWait('导入已结束，未找到恢复清单')
            header=json.loads(row[0])
            rows=self._read_units(db,self.id)
        if getattr(self,'resuming',False) and header.get('delete_after'):
            raise RecoveryWait('删除来源任务需人工核对，不能自动重放')
        if not header['planned']:
            rows = []
            def visit(path, parent):
                path = Path(path)
                if path.is_symlink() or (hasattr(path, 'is_junction') and path.is_junction()):
                    raise RecoveryWait('来源已改变，无法安全继续')
                try:
                    stamp = source_identity(path)
                except OSError as exc:
                    raise RecoveryWait('来源不可用，请连接原设备后继续') from exc
                directory = path.is_dir()
                if directory and (self.index.root == path.resolve() or self.index.root.is_relative_to(path.resolve())):
                    raise RecoveryWait('不能导入资源库或其上级目录')
                key = str(len(rows))
                rows.append(dict(id=key, source=str(path.absolute()), stamp=stamp, parent=parent,
                                 directory=directory, state='pending'))
                if directory:
                    for child in sorted(path.iterdir(), key=lambda p:p.name.casefold()):
                        if child.is_dir() or child.suffix.lower() in self.storage.SUPPORTED_FORMATS:
                            visit(child, key)
            for source in header['sources']:
                visit(source, None)
            with self.index.connect(search=False) as db:
                # Enumeration is outside the transaction. A stop may have
                # retired this manifest while the filesystem was being walked.
                db.execute('BEGIN IMMEDIATE')
                if not db.execute("SELECT 1 FROM task_checkpoints WHERE task_id=? AND unit_id='' AND kind='import'",(self.id,)).fetchone():
                    raise RecoveryWait('导入已结束，未找到恢复清单')
                db.executemany('INSERT INTO task_checkpoints VALUES (?,?,?,?)',
                               [(self.id, u['id'], 'import', json.dumps(u, ensure_ascii=False)) for u in rows])
                write_checkpoint(db, (self.id, ''), planned=True)
        self.header = header
        self.units = {u['id']:u for u in rows}
        self.nodes={ROOT,*[n['id'] for n in self.index.nodes()]}
        if any(u['state']=='uncertain' for u in rows):
            raise RecoveryWait('保留两者、替换或删除来源的执行结果需人工核对，不能自动重放')
        return rows

    def target(self, unit):
        from services.resource_import import ImportTarget
        parent = self.units[unit['parent']].get('node') if unit['parent'] is not None else self.header['parent']
        if not parent or parent not in self.nodes:
            raise RecoveryWait('目标分类已改变，无法安全继续')
        before = self.header.get('before') if unit['parent'] is None else None
        position = (self.header.get('position',0) if unit['parent'] is None else 0) + sum(
            u['state']=='done' for u in self.units.values() if u['parent']==unit['parent'] and u is not unit)
        if before:
            entries=self.index.content(parent)
            position = next((i for i,e in enumerate(entries) if [e['kind'],e['id']]==list(before)), len(entries))
        return ImportTarget(parent, position)

    def validate(self, unit):
        try:
            stamp = source_identity(unit['source'])
        except OSError as exc:
            raise RecoveryWait('来源不可用，请连接原设备后继续') from exc
        # Directory contents may change; replay only the frozen manifest, never new files.
        expected = unit['stamp']
        if (stamp[2:] != expected[2:] if unit['directory'] else stamp != expected):
            raise RecoveryWait('来源已改变，无法安全继续')

    def directory(self, unit, target):
        if unit['state']=='done':
            return
        self.validate(unit)
        name = Path(unit['source']).name
        node = self.index.create_node(name, target.parent_node, position=target.insert_position,
                                     checkpoint=(self.id, unit['id']),reuse=True)
        unit.update(state='done', node=node)
        self.nodes.add(node)

    def mark(self, unit, **changes):
        with self.index.connect(search=False) as db:
            write_checkpoint(db, (self.id, unit['id']), **changes)
        unit.update(changes)

    def accepted_resource_ids(self):
        # Portable jobs already hold the exact accepted resource identities.
        # A filename seen later can represent an entirely different resource.
        with self.index.connect(search=False) as db:
            return list(dict.fromkeys(row[0] for row in db.execute(
                "SELECT r.id FROM task_checkpoints AS c JOIN resources AS r ON r.id=json_extract(c.payload,'$.resource') "
                "WHERE c.task_id=? AND c.kind='import' AND c.unit_id!='' "
                "AND json_extract(c.payload,'$.state')='done' ORDER BY c.rowid",(self.id,))))

    def forget(self):
        with self.index.connect(search=False) as db:
            self.forget_in(db)

    def forget_in(self,db):
        """Retire just import state in the caller's existing transaction."""
        return db.execute("DELETE FROM task_checkpoints WHERE task_id=? AND kind='import'", (self.id,)).rowcount

    def handoff(self,db):
        if not db.execute("SELECT 1 FROM task_checkpoints WHERE task_id=? AND kind='import' AND unit_id=''",
                          (self.id,)).fetchone():
            raise RecoveryWait('导入任务已结束，不能继续提交文字识别')
        self.forget_in(db)
