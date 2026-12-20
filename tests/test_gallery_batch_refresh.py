"""An import-end delta preserves resource records without re-querying new IDs."""
from pathlib import Path

from PIL import Image
from PySide6.QtWidgets import QFileDialog
from test_management_mode import click_resource, management
from test_phase2_interaction import wait_until
from services.resource_import import ImportTarget


def membership_keys(storage, parent):
    # Position is the current ordinal; the stable identity is kind and ID.
    return [(entry['kind'], entry['id']) for entry in storage.index.content(parent)]


def test_changed_batch_refresh_preserves_metadata_and_memberships(management,tmp_path,monkeypatch):
    view,storage,parent,dest,paths,sent=management
    before=membership_keys(storage,parent)
    new=[]
    for i in range(5):
        p=tmp_path/f'new-{i}.png';Image.new('RGB',(80+i,50),(200,20+i,90)).save(p)
        new.append(storage.save_file(str(p),target=ImportTarget(parent))[0])
    storage.apply_tags(new,['imported'],'add')
    storage.move_resources_to(new,dest,copy=True)
    view.entry_model.entries_of(dest)
    def redundant(*args):raise AssertionError('changed import record queried a second time by ID')
    monkeypatch.setattr(storage.index,'resource_by_id',redundant)
    view.refresh_content_incremental(reason='queued_import',paths=new,parents={parent,dest})
    shown={e['path']:e for e in view._entries if e['kind']=='resource'}
    assert all(p in shown and 'imported' in shown[p]['tags'] for p in new)
    assert all(p in shown for p in paths)
    after=membership_keys(storage,parent)
    prior=set(before)
    assert [entry for entry in after if entry in prior]==before
    assert len(after)==len(before)+len(new)
    assert {e['path'] for e in view.entry_model.entries_of(dest) if e['kind']=='resource'}==set(new)

def test_toolbar_import_prepends_batch_without_reordering_existing_members(management,tmp_path,monkeypatch):
    view,storage,parent,dest,paths,sent=management
    original=membership_keys(storage,parent)
    # An explicitly arranged list must survive; this is not simply testing
    # that another chronological order happens to match.
    before=original[2:]+original[:2]
    storage.index.set_order(parent,before)
    storage.move_resources_to([paths[1],paths[4]],dest,copy=True)
    other_members=membership_keys(storage,dest)
    source_files=[]
    for i in range(3):
        path=tmp_path/f'toolbar-import-{i}.png'
        Image.new('RGB',(79+i,50),(50,200,28+i)).save(path)
        source_files.append(path)
    # Only replace the file picker; keep the real toolbar handler, queue,
    # SQLite manifest, refresh notifications and rendered gallery.
    monkeypatch.setattr(QFileDialog,'getOpenFileNames',lambda *args:([str(p) for p in source_files],''))
    old_jobs=set(view.imports.requests)
    view._pick_import_files()
    [job_id]=set(view.imports.requests)-old_jobs
    request=view.imports.requests[job_id]
    assert wait_until(lambda:not view.imports.busy and request.state=='completed',12)
    assert request.saved==len(source_files)
    assert len(request.paths)==len(source_files)
    records=[storage.index.resource(path) for path in request.paths]
    by_name={record['display_name']:record['id'] for record in records}
    new_prefix=[('resource',by_name[path.name]) for path in source_files]
    assert membership_keys(storage,parent)==new_prefix+before
    assert membership_keys(storage,dest)==other_members

    first_id=new_prefix[0][1]
    def projection_ready():
        current=[(entry['kind'],entry['id']) for entry in view._entries if entry['_parent']==parent]
        return (current==new_prefix+before and view.scroll_area.isEnabled()
                and any(card.isVisible() and getattr(card,'content_entry',{}).get('id')==first_id
                        for card in view._all_card_widgets))
    assert wait_until(projection_ready,12)
    first_path=next(path for path,record in zip(request.paths,records) if record['id']==first_id)
    click_resource(view,first_path)
    assert sent==[first_path]  # Fixture intercepts the send before clipboard/window access.
