"""Availability is a commit boundary, not an import-progress percentage."""
from pathlib import Path
from threading import Event
from types import SimpleNamespace

from PIL import Image
import pytest
from services.library_index import ROOT
from services.resource_import import ImportTarget
from test_import_write_batching import queue_lab


def sources(root, n):
    out = []
    for i in range(n):
        p = root / f'{i}.png'
        Image.new('RGB', (23+i, 25), (91, 12+i, 58)).save(p)
        out.append(str(p))
    return out


def test_availability_survives_slow_cover_and_manual_override(queue_lab,tmp_path,monkeypatch):
    app, storage, queue, wait = queue_lab
    storage.config.config['auto_category_icons'] = True
    node = storage.create_node('Covers')
    gate, release = Event(), Event()
    real = storage._store_node_icon_file
    def slow(*args, **kwargs):
        gate.set()
        assert release.wait(10)
        return real(*args, **kwargs)
    monkeypatch.setattr(storage, '_store_node_icon_file', slow)
    deltas=[]
    queue.resources_committed.connect(lambda paths,parents: deltas.extend(paths))
    job = queue.submit(sources(tmp_path,2), ImportTarget(node), object())
    try:
        wait(gate.is_set)
        wait(lambda:len(deltas)==2)
        assert queue.worker is not None and not queue.worker.isFinished()
        for p in deltas:
            assert Path(p).is_file()
            assert storage.index.resource(p)['id'] in {e['id'] for e in storage.index.content(node)}
        storage.set_node_icon(node, 'manual')
    finally:
        release.set()
    wait(lambda: queue.worker is None)
    assert queue.requests[job].state == 'completed' and storage.index.node(node)['icon']=='manual'
    assert not list((storage.index.root/'category_icons').iterdir())


@pytest.mark.parametrize('mutation',['cancel','delete-node','remove-member','replace-source','switch','manual-clear','library-id'])
def test_staged_cover_is_discarded_on_identity_change(queue_lab,tmp_path,monkeypatch,mutation):
    _,st,_,_=queue_lab
    from services.import_covers import ImportCovers
    node=st.create_node('Group')
    saved,_=st.save_file(sources(tmp_path,1)[0], target=ImportTarget(node))
    st.config.config['auto_category_icons']=True
    rid=st.index.resource(saved)['id']
    covers=ImportCovers(st)
    covers.offer(node,rid,saved)
    real=st._store_node_icon_file
    cancelled=Event()
    def during(*args, **kwargs):
        value=real(*args, **kwargs)
        if mutation=='cancel':cancelled.set()
        if mutation=='delete-node':st.delete_node(node)
        if mutation=='remove-member':st.index.remove_membership(rid,node)
        if mutation=='replace-source':Path(saved).write_bytes(b'different')
        if mutation=='switch':st._library_switching=True
        if mutation=='manual-clear':st.set_node_icon(node,'manual');st.set_node_icon(node,'')
        if mutation=='library-id':
            with st.index.connect(search=False) as db:
                db.execute("UPDATE library_meta SET value='another-library' WHERE key='library_id'")
        return value
    monkeypatch.setattr(st,'_store_node_icon_file',during)
    changes=[]
    covers.finish(cancelled.is_set,changes.append)
    assert not changes
    assert not list((st.index.root/'category_icons').iterdir())


def test_folder_deltas_do_not_consume_first_resource(queue_lab):
    _,_,q,_=queue_lab
    seen=[]
    q.resources_committed.connect(lambda p,n:seen.append((p,n)))
    q._committed([],{'directory'})
    q._committed(['real'],{'directory',ROOT})
    assert seen==[({'real'},{'directory',ROOT})]
    assert not q._refresh_timer.isActive()


@pytest.mark.parametrize('change',['renamed','replaced','cancel-after-root','binding-error','target-lost-with-ocr'])
def test_real_qq_queue_first_available_target_identity_and_partial_outcome(queue_lab,tmp_path,monkeypatch,change):
    _,st,queue,wait=queue_lab
    from fluent_ui.views.qq_scan_view import QQScanInterface
    files=sources(tmp_path,3)
    original=st.index.create_node('QQ_123_album')
    st.desktop_imports=queue
    fake=SimpleNamespace(_current_worker=None, window=lambda:SimpleNamespace(storage=st),
        get_selected_qq=lambda:'123',getSelectedFolder=lambda:'album',_is_marketface=lambda:False)
    deltas=[]
    queue.resources_committed.connect(lambda p,n:deltas.append((p,n)))
    gate, release=Event(),Event()
    real=st.save_file
    def pause(src,*a,**kw):
        result=real(src,*a,**kw)
        if src==files[1]:
            gate.set()
            assert release.wait(12)
        return result
    monkeypatch.setattr(st,'save_file',pause)
    if change=='binding-error':
        add=st.index.add_membership
        def fail_second(rid,node):
            if len(st.index.content(node))==1: raise OSError('binding unavailable')
            return add(rid,node)
        monkeypatch.setattr(st.index,'add_membership',fail_second)
    ocr_ids=[]
    if change=='target-lost-with-ocr':
        st.config.config['ocr_auto']=True
        monkeypatch.setattr(type(queue.ocr),'available',property(lambda _:True))
        def enqueue(ids,**kw):
            ocr_ids.extend(ids)
            queue.ocr.jobs[kw['job_id']]={'state':'running'}
            return kw['job_id']
        monkeypatch.setattr(queue.ocr,'enqueue',enqueue)
    job=QQScanInterface.import_files_with_progress(fake, files)
    try:
        wait(gate.is_set)
        wait(lambda:bool(deltas))
        first=deltas[0]
        assert len(first[0])==1 and first[1]=={ROOT,original}
        assert st.index.resource(next(iter(first[0])))['id']==st.index.content(original)[0]['id']
        assert queue.requests[job].state=='running'
        if change=='renamed': st.rename_node(original,'renamed')
        elif change in ('replaced','target-lost-with-ocr'):
            st.delete_node(original)
            replacement=st.index.create_node('QQ_123_album')
        elif change=='cancel-after-root': queue.cancel(job)
    finally:release.set()
    wait(lambda:queue.worker is None and queue.requests[job].state!='stopping')
    req=queue.requests[job]
    assert all(n is not None for p,n in deltas)
    assert len(req.paths)==len({path for paths,_ in deltas for path in paths})
    if change=='renamed':
        assert req.state=='completed' and req.saved==3 and not req.failed
        assert len(st.index.content(original))==3
        assert not any(n['name']=='QQ_123_album' for n in st.index.nodes())
    elif change in ('replaced','target-lost-with-ocr'):
        if change=='target-lost-with-ocr':
            assert set(ocr_ids)=={st.index.resource(p)['id'] for p in req.paths}
            assert req.state=='failed'
            queue.ocr.jobs[job]={'state':'completed'}
            queue._ocr_changed()
        assert req.state=='failed' and req.saved==2 and req.failed and req.errors
        assert not st.index.content(replacement)
        assert len(st.index.resources())==2
        assert all(replacement not in n for _,n in deltas)
    elif change=='binding-error':
        assert req.failed==2 and req.saved==3 and len(st.index.content(original))==1
        assert all(n=={ROOT} for p,n in deltas if set(req.paths[1:]) & p)
    else:
        assert req.state=='cancelled' and req.saved==2
        assert len(st.index.content(original))==1

from test_management_mode import management


def test_new_card_accepts_click_before_another_file_or_cover_finishes(management,tmp_path,monkeypatch):
    from test_phase2_interaction import wait_until
    from test_management_mode import click_resource
    from test_send_ingress_gestures import ReceiptSender
    from services.send_intent import SendIntent
    view,st,parent,_,_,_=management
    # 0.3.2 single-click delivery is controlled by the migrated delivery mode,
    # not the legacy fixture's post-construction gallery_click_action value.
    view.config.config.update(delivery_mode='quick_send', send_mode_needs_choice=False)
    receipt = ReceiptSender()
    monkeypatch.setattr(view,'send_target_service',receipt)
    # Observe the real GalleryInterface -> send-service admission boundary,
    # rather than the old fixture interception before intent/identity routing.
    monkeypatch.setattr(view,'_send_to_clipboard',type(view)._send_to_clipboard.__get__(view))
    files=sources(tmp_path,2)
    entered, release=Event(),Event()
    real=st.importer.file
    def gate(path,*args,**kwargs):
        if path==files[1]:
            entered.set()
            assert release.wait(12)
        return real(path,*args,**kwargs)
    monkeypatch.setattr(st.importer,'file',gate)
    job=view.import_paths_to(files,parent)
    try:
        def ready():
            nonlocal first
            if not entered.is_set() or not view.scroll_area.isEnabled():
                return False
            first=next((c.image_path for c in view._all_card_widgets if getattr(c,'image_path',None)
                        and c.content_entry.get('name')=='0.png' and c.isVisible()),None)
            return first is not None
        first=None
        assert wait_until(ready,10)
        click_resource(view,first)
        rid = st.index.resource(first)['id']
        assert receipt.calls == [(first,dict(expected_resource_id=rid,expected_library=st.index))]
        assert receipt.intents == [SendIntent.QUICK_SEND]
        binding, generation = receipt.bindings[0]
        assert binding is st.index.watch_resource_binding(rid) and binding.unchanged(generation)
        assert view.imports.requests[job].state=='running'
    finally:
        release.set()
        assert wait_until(lambda:view.imports.worker is None,10)



def test_finished_cover_uses_actual_member_and_failed_install_keeps_library_clean(queue_lab,tmp_path):
    _,st,_,_=queue_lab
    from services.import_covers import ImportCovers
    first,second=st.create_node('First'),st.create_node('Second')
    a,b=sources(tmp_path,2)
    a,_=st.save_file(a,target=ImportTarget(first))
    b,_=st.save_file(b,target=ImportTarget(second))
    st.config.config['auto_category_icons']=True
    covers=ImportCovers(st)
    covers.offer(first,st.index.resource(a)['id'],a)
    covers.offer(second,st.index.resource(b)['id'],b)
    with st.index.connect(search=False) as db:
        db.execute(f"""CREATE TRIGGER reject_icon BEFORE UPDATE OF icon ON nodes
                      WHEN OLD.id='{second}' BEGIN SELECT RAISE(ABORT,'fixture'); END""")
    changed=[]
    covers.finish(lambda:False,changed.append)
    assert changed==[first] and not st.index.node(second)['icon']
    accepted=Path(st.node_icon_path(first))
    assert accepted.is_file() and accepted.read_bytes()==Path(a).read_bytes()
    assert list(accepted.parent.iterdir())==[accepted]



@pytest.mark.parametrize('kind',['ordinary','qq'])
def test_slow_known_animation_write_cannot_gate_an_available_resource(queue_lab,tmp_path,monkeypatch,kind):
    _,st,queue,wait=queue_lab
    from fluent_ui.views.qq_scan_view import QQScanInterface
    file=sources(tmp_path,1)[0]
    gate,release=Event(),Event()
    real=st.index.set_animation_attribute
    def held(record,value):
        gate.set()
        assert release.wait(12)
        return real(record,value)
    monkeypatch.setattr(st.index,'set_animation_attribute',held)
    receipts=[]
    queue.resources_committed.connect(lambda p,n:receipts.append((set(p),n)))
    if kind=='qq':
        st.desktop_imports=queue
        dest=st.index.create_node('QQ_123_album')
        view=SimpleNamespace(_current_worker=None,window=lambda:SimpleNamespace(storage=st),
            get_selected_qq=lambda:'123',getSelectedFolder=lambda:'album',_is_marketface=lambda:False)
        job=QQScanInterface.import_files_with_progress(view,[file])
    else:
        dest=st.create_node('destination')
        job=queue.submit([file],ImportTarget(dest),object())
    try:
        wait(gate.is_set)
        wait(lambda:len(receipts)>0)
        paths,parents=receipts[0]
        assert parents=={ROOT,dest} and len(paths)==1
        path=next(iter(paths))
        record=st.index.resource(path)
        assert Path(path).is_file() and st.index.content(dest)[0]['id']==record['id']
        assert st.index.animation_attribute(record) is None
        assert queue.requests[job].state=='running'
    finally:release.set()
    wait(lambda:queue.worker is None)
    assert st.index.animation_attribute(st.index.resource(path)) is False
    assert queue.requests[job].state=='completed'



@pytest.mark.parametrize('change',['rename','same-name-replacement','appeared','initially-absent','switch-before-start'])
def test_qq_destination_bound_to_submit_while_another_job_owns_queue(queue_lab,tmp_path,monkeypatch,change):
    _,st,queue,wait=queue_lab
    from fluent_ui.views.qq_scan_view import QQScanInterface
    name='QQ_123_album'
    files=sources(tmp_path,1)
    original=None if change in ('appeared','initially-absent') else st.index.create_node(name)
    gate,release=Event(),Event()
    def predecessor(progress):
        gate.set()
        assert release.wait(12)
    queue.submit([],ImportTarget(ROOT),object(),operation=predecessor)
    st.desktop_imports=queue
    view=SimpleNamespace(_current_worker=None,window=lambda:SimpleNamespace(storage=st),
          get_selected_qq=lambda:'123',getSelectedFolder=lambda:'album',_is_marketface=lambda:False)
    try:
        wait(gate.is_set)
        job=QQScanInterface.import_files_with_progress(view,files)
        assert queue.requests[job].state=='waiting'
        if change=='rename':
            st.rename_node(original,'later name')
        elif change=='same-name-replacement':
            st.delete_node(original);replacement=st.create_node(name)
        elif change=='appeared':
            replacement=st.create_node(name)
        elif change=='switch-before-start':
            with st.index.connect(search=False) as db:
                db.execute("UPDATE library_meta SET value='new-stand-in' WHERE key='library_id'")
        elif change=='initially-absent':
            assert not st.index.nodes()
    finally:release.set()
    wait(lambda:queue.worker is None and queue.requests[job].state in {'completed','failed'})
    req=queue.requests[job]
    if change in ('rename','initially-absent'):
        target=original or st.index.nodes()[0]['id']
        assert req.state=='completed' and req.saved==1 and not req.failed
        assert len(st.index.content(target))==1
    else:
        assert req.state=='failed' and not req.saved and req.failed==1 and req.errors
        assert not st.index.resources()
        if change in ('appeared','same-name-replacement'):
            assert not st.index.content(replacement)
