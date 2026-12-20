"""Public import/index tests on synthetic data, plus a SQLite row-write budget."""
from pathlib import Path
from time import monotonic, sleep
from collections import Counter

import pytest

from services.library_index import LibraryIndex, ROOT
from services.resource_import import ImportTarget


def seed_dense_catalog(index, row_count):
    """Exercise a real upgrade: old catalogs may use dense integer keys."""
    with index.connect() as db:
        db.executemany('INSERT INTO resources (id,filename,relative_path,display_name,library_added_seq) VALUES (?,?,?,?,?)',
                       [(f'old-{i}', f'{i}.png', f'{i}.png', f'{i}.png', i+1) for i in range(row_count)])
        db.executemany('INSERT INTO content VALUES (?,?,NULL,?)',
                       [(ROOT, f'old-{i}', i) for i in range(row_count)])
        db.execute("UPDATE library_meta SET value=? WHERE key='next_resource_seq'", (str(row_count+1),))
    node = index.create_node('Existing category', position=200)
    with index.connect() as db:
        # Keep root dense even with the interleaved user node.
        for entry in index.content():
            field = 'resource_id' if entry['kind']=='resource' else 'node_id'
            db.execute(f'UPDATE content SET position=? WHERE parent_id=? AND {field}=?',
                       (entry['position'],ROOT,entry['id']))
        db.executescript("""
            CREATE TABLE writes(op TEXT NOT NULL, parent TEXT NOT NULL);
            CREATE TRIGGER track_insert AFTER INSERT ON content BEGIN INSERT INTO writes VALUES ('insert',NEW.parent_id); END;
            CREATE TRIGGER track_update AFTER UPDATE ON content BEGIN INSERT INTO writes VALUES ('update',NEW.parent_id); END;
            CREATE TRIGGER track_delete AFTER DELETE ON content BEGIN INSERT INTO writes VALUES ('delete',OLD.parent_id); END;
        """)
    return node


def ordered_ids(index, parent=ROOT):
    return [(entry['kind'],entry['id']) for entry in index.content(parent)]


def row_writes(index, parent=ROOT):
    with index.connect(search=False) as db:
        return dict(db.execute('SELECT op, count(*) FROM writes WHERE parent=? GROUP BY op',(parent,)))


def test_add_root_batch_before_existing_mixed_stream_does_not_rewrite_it(tmp_path):
    index=LibraryIndex(tmp_path/'l')
    old_node=seed_dense_catalog(index,6500)
    before=ordered_ids(index)
    inserted=[]
    for i in range(12):
        rid=index.register(index.root/f'new-{i}.png',target=ImportTarget(ROOT,i))
        inserted.append(('resource',rid))
    assert ordered_ids(index)==inserted+before
    assert ('node',old_node) in before
    writes=row_writes(index)
    print('dense 6501 + 12 front batch:',writes)
    assert writes=={'insert':12}


@pytest.fixture
def queue_lab(tmp_path, monkeypatch):
    from PySide6.QtWidgets import QApplication
    from services.config import ConfigService
    from services.storage import StorageService
    from fluent_ui.components.import_queue import ImportQueue
    app=QApplication.instance() or QApplication([])
    monkeypatch.setenv('NEKORI_APP_DATA',str(tmp_path/'app'))
    monkeypatch.setenv('NEKORI_LIBRARY',str(tmp_path/'l'))
    config=ConfigService()
    config.config['ocr_auto']=False
    storage=StorageService(config=config)
    queue=ImportQueue(storage,app)
    monkeypatch.setattr('services.send_sound.completed_sound',lambda *_:None)
    monkeypatch.setattr('services.crash_evidence.record_import',lambda *_a,**_kw:None)
    def wait(predicate,limit=20):
        deadline=monotonic()+limit
        while not predicate() and monotonic()<deadline:
            app.processEvents()
            sleep(.005)
        assert predicate()
    yield app, storage, queue, wait
    if queue.worker is not None:
        queue.worker.cancel()
        wait(lambda:queue.worker is None)
    queue.deleteLater()
    app.processEvents()


def test_moderate_stream_commits_batched_before_terminal_without_duplicate_paths(queue_lab, tmp_path, monkeypatch):
    from PIL import Image
    app,storage,queue,wait=queue_lab
    sources=[]
    for i in range(12):
        path=tmp_path/f's-{i}.png'
        Image.new('RGB',(19+i,21),(21+i,92,115)).save(path)
        sources.append(str(path))
    from services.resource_import import ResourceImporter
    original=ResourceImporter._notify
    # Slow each source enough to ensure baseline's 0-turn timer cannot merge it.
    # Still faster than the deliberate cadence under test, not a timing benchmark.
    def streamed(self,*args,**kwargs):
        result=original(self,*args,**kwargs)
        sleep(.025)
        return result
    monkeypatch.setattr(ResourceImporter,'_notify',streamed)
    order=[]
    queue.resources_committed.connect(lambda paths,parents:order.append(('delta',set(paths),parents)))
    queue.files_finished.connect(lambda request:order.append(('done',list(request.paths),request.state)))
    rid=queue.submit(sources,ImportTarget(ROOT),object())
    wait(lambda:queue.worker is None and queue.requests[rid].state=='completed')
    request=queue.requests[rid]
    assert request.saved==12 and request.failed==0
    assert order[-1]==('done',request.paths,'finalizing')
    deltas=order[:-1]
    assert all(parents=={ROOT} for _,_,parents in deltas)
    assert Counter(path for _,paths,_ in deltas for path in paths)==Counter(request.paths)
    print('12 actual imports, projected batches:',[len(paths) for _,paths,_ in deltas])
    # Timing/volume here is evidence, not a hard time budget on a loaded
    # machine. A separate controlled-clock test asserts the actual policy.
    assert deltas

def test_dense_interior_gap_is_reserved_once_and_preserves_child_anchor(tmp_path):
    index=LibraryIndex(tmp_path/'l')
    node=seed_dense_catalog(index,600)
    before=ordered_ids(index)
    anchor=before.index(('node',node))
    fresh=[]
    for _ in range(12):
        slot=index.insertion_slot(ROOT,('node',node))
        rid=index.register(index.root/f'interior-{slot}.png',target=ImportTarget(ROOT,slot))
        fresh.append(('resource',rid))
    assert ordered_ids(index)==before[:anchor]+fresh+before[anchor:]
    assert row_writes(index)=={'insert':12,'update':anchor}


def test_existing_duplicate_moves_only_once_and_other_group_relation_keeps_id(tmp_path):
    index=LibraryIndex(tmp_path/'l')
    a=index.create_node('Other')
    first=index.register(index.root/'first.png',target=ImportTarget(a))
    b=index.create_node('Manual')
    other=index.register(index.root/'other.png',target=ImportTarget(b))
    before=ordered_ids(index)
    wanted=('resource',first)
    index.register(index.root/'first.png',target=ImportTarget(ROOT,0),reposition_duplicate=True)
    assert ordered_ids(index)==[wanted]+[entry for entry in before if entry!=wanted]
    assert ordered_ids(index,a)==[wanted]
    assert ordered_ids(index,b)==[('resource',other)]
    before=ordered_ids(index)
    with index.connect() as db:
        db.executescript('''
            CREATE TABLE moves(id TEXT NOT NULL);
            CREATE TRIGGER track_position AFTER UPDATE OF position ON content BEGIN INSERT INTO moves VALUES (NEW.parent_id); END;
        ''')
    # Manual drag of adjacent root entries changes those two keys, not every
    # unchanged sparse resource/node relation.
    perm=before.copy()
    perm[1],perm[2]=perm[2],perm[1]
    assert index.set_order(ROOT,perm)
    assert ordered_ids(index)==perm
    with index.connect(search=False) as db:
        assert [r[0] for r in db.execute('SELECT id FROM moves')]==[ROOT,ROOT]


def test_custom_task_has_one_full_delta_before_its_unchanged_terminal_signal(queue_lab,tmp_path):
    from PIL import Image
    _,storage,queue,wait=queue_lab
    folder=storage.create_node('Operation target')
    file=tmp_path/'operation.png'
    Image.new('RGB',(23,20),'blue').save(file)
    event=[]
    queue.resources_committed.connect(lambda paths,parents:event.append(('delta',paths,parents)))
    queue.files_finished.connect(lambda req:event.append(('done',req.state)))
    def operation(progress):
        progress(1,1,'Saving')
        saved,_=storage.save_file(str(file), target=ImportTarget(folder))
        return {'saved_path':saved}
    job=queue.submit([],ImportTarget(ROOT),object(),operation=operation)
    wait(lambda:queue.worker is None and queue.requests[job].state=='completed')
    req=queue.requests[job]
    record=storage.index.resource(req.paths[0])
    assert req.saved==1 and req.failed==0 and ordered_ids(storage.index,folder)==[('resource',record['id'])]
    assert event==[('delta',set(req.paths),None),('done','finalizing')]


def test_recovery_flushes_previously_accepted_path_and_nested_parents(queue_lab,tmp_path):
    from PIL import Image
    from services.task_recovery import ImportCheckpoint

    _,storage,queue,wait=queue_lab
    folder=tmp_path/'from-disk'
    nested=folder/'Nested'
    nested.mkdir(parents=True)
    file=nested/'accepted.png'
    Image.new('RGB',(24,23),'teal').save(file)
    checkpoint=ImportCheckpoint(storage,'restart')
    checkpoint.create([str(folder)],ImportTarget(ROOT,0),None,False)
    units=checkpoint.prepare()
    for unit in units[:-1]:
        checkpoint.directory(unit,checkpoint.target(unit))
    unit=units[-1]
    target=checkpoint.target(unit)
    # This resource was committed before interruption; no worker will accept
    # it again or re-emit a normal per-file commit this time.
    saved,_=storage.save_file(str(file),target=target)
    rid=storage.index.resource(saved)['id']
    checkpoint.mark(unit,state='done',resource=rid,duplicate=False,kept=False)
    event=[]
    queue.resources_committed.connect(lambda paths,parents:event.append(('delta',paths,parents)))
    queue.files_finished.connect(lambda req:event.append(('done',req.state)))
    queue.restore(object())
    assert queue.requests['restart'].state=='interrupted'
    queue.resume('restart')
    wait(lambda:queue.worker is None and queue.requests['restart'].state=='completed')
    req=queue.requests['restart']
    assert [rid]==[entry[1] for entry in ordered_ids(storage.index,target.parent_node)]
    assert event[-1]==('done','finalizing')
    arrived=[(item[1],item[2]) for item in event if item[0]=='delta' and item[1]]
    assert len(arrived)==1 and arrived[0][0]==set(req.paths) and target.parent_node in arrived[0][1]
    assert req.saved==1 and req.failed==0 and req.skipped==0
    assert ImportCheckpoint.discover(storage.index)==[]


def test_predecision_accepted_items_are_projected_before_duplicate_dialog(queue_lab,tmp_path,monkeypatch):
    from PIL import Image
    from PySide6.QtWidgets import QWidget
    from fluent_ui.components.duplicate_dialog import DuplicateBatchDialog
    _,storage,queue,wait=queue_lab
    old,new=tmp_path/'old.png',tmp_path/'new.png'
    Image.new('RGB',(19,21),'green').save(old)
    Image.new('RGB',(19,21),'orange').save(new)
    storage.save_file(str(old))
    # Arrange first accepted file and duplicate prompt in one cadence window
    # independent of native disk/Qt scheduling.
    monkeypatch.setattr('fluent_ui.components.import_queue._COMMIT_REFRESH_MS', 3000)
    received,decision=[],[]
    queue.resources_committed.connect(lambda paths,parents:received.extend(paths))
    queue.files_finished.connect(lambda req:decision.append((req.state,req.paths.copy(),received.copy())))
    seen_at_dialog=[]
    def auto_reuse(dialog):
        seen_at_dialog.append(received.copy())
        dialog.select('reuse')
    monkeypatch.setattr(DuplicateBatchDialog,'show',auto_reuse)
    owner=QWidget()
    try:
        job=queue.submit([str(new),str(old)],ImportTarget(ROOT),owner)
        wait(lambda:queue.worker is None and queue.requests[job].state=='completed')
        req=queue.requests[job]
        assert req.saved==1 and req.duplicates==1
        assert [state for state,_,_ in decision]==['decision','finalizing']
        assert len(decision[0][1])==1 and decision[0][1]==decision[0][2]
        assert seen_at_dialog==[decision[0][1]]
        assert Counter(received)==Counter(req.paths)
    finally:
        owner.deleteLater()


def test_first_resource_immediate_then_timer_batches_and_final_flush(queue_lab,tmp_path,monkeypatch):
    from threading import Event
    from PIL import Image
    from services.resource_import import ResourceImporter

    app,_,queue,wait=queue_lab
    files=[]
    for i in range(3):
        source=tmp_path/f'turn-{i}.png'
        Image.new('RGB',(25+i,26),(26,35+i,155)).save(source)
        files.append(str(source))
    # The real timer must schedule a non-zero cadence. Drive its timeout
    # explicitly so unrelated Windows/SQL/CI latency cannot split this batch.
    monkeypatch.setattr('fluent_ui.components.import_queue._COMMIT_REFRESH_MS', 60_000)
    original=ResourceImporter._notify
    ready=[Event() for _ in files]
    released=[Event() for _ in files]
    slot_counter=iter(range(len(files)))
    accepted=[]
    def gate(self,saved,*args,**kwargs):
        value=original(self,saved,*args,**kwargs)
        slot=next(slot_counter)
        accepted.append(saved)
        ready[slot].set()
        assert released[slot].wait(20)
        return value
    monkeypatch.setattr(ResourceImporter,'_notify',gate)
    received=[]
    order=[]
    queue.resources_committed.connect(
        lambda paths,parents:(received.append((set(paths),parents)),order.append('delta')))
    queue.files_finished.connect(lambda request:order.append('done'))
    rid=queue.submit(files,ImportTarget(ROOT),object())
    try:
        wait(ready[0].is_set)
        app.processEvents()
        assert not queue._refresh_timer.isActive() and received==[({accepted[0]},{ROOT})]
        released[0].set()

        wait(ready[1].is_set)
        app.processEvents()
        assert queue._refresh_timer.isActive() and order==['delta']
        assert queue.requests[rid].state=='running'
        queue._refresh_timer.timeout.emit()
        assert received==[({p},{ROOT}) for p in accepted[:2]] and order==['delta','delta']
        released[1].set()

        wait(ready[2].is_set)
        app.processEvents()
        assert order==['delta','delta'] and queue._refresh_timer.isActive()
        released[2].set()
        wait(lambda:queue.worker is None and queue.requests[rid].state=='completed')
        assert order==['delta','delta','delta','done']
        assert received[-1]==({accepted[2]},{ROOT})
    finally:
        for event in released:
            event.set()
