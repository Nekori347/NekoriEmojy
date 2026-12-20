from time import time_ns
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from test_phase2_interaction import surface, wait_until


def counted(s, path, times=1):
    identity = s.storage._resource_id(path)
    for _ in range(times):
        s.storage.add_recent_image(path, 30, resource_id=identity, used_at=time_ns())


def paths(g):
    return [e['path'] for e in g._entries if e['kind']=='resource']


def test_frequent_and_recent_share_lane_but_not_sort_or_search(surface):
    s=surface;g=s.g
    outside=s.paths[1]
    s.storage.index.remove_membership(s.storage._resource_id(outside),s.parent)
    s.storage.index.add_membership(s.storage._resource_id(outside),s.other)
    g.refresh_content(invalidate=True)
    counted(s,outside,4)
    counted(s,s.paths[0])
    # Button clicked through actual Qt event; current category doesn't limit the base lens.
    QTest.mouseClick(g.btn_frequent,Qt.LeftButton)
    assert wait_until(lambda:g._frequent_future is None and paths(g)==[outside,s.paths[0]])
    assert g.btn_frequent.isChecked() and not g.btn_recent.isChecked()
    assert g.btn_frequent.geometry().right()+1 == g.btn_recent.geometry().left()
    assert g.size_slider.geometry().left() == g.btn_recent.geometry().right()+4
    assert g.size_slider.width()==88 and (g.size_slider.minimum(),g.size_slider.maximum(),g.size_slider.singleStep())==(60,300,10)
    QTest.mouseClick(g.btn_recent,Qt.LeftButton)
    assert not g.btn_frequent.isChecked() and g._recent_view
    assert wait_until(lambda: g._recent_future is None and paths(g)==[s.paths[0],outside])
    QTest.mouseClick(g.btn_frequent,Qt.LeftButton)
    assert wait_until(lambda:g._frequent_future is None)
    if g.search_scope != 'here': g.toggle_search_scope()
    g.search_box.setText('beta'); g._execute_search()
    assert wait_until(lambda: g._location_future is None)
    assert outside not in paths(g)
    if g.search_scope != 'all': g.toggle_search_scope()
    g._execute_search()
    assert wait_until(lambda: g._location_future is None)
    assert paths(g)==[outside]
    # Commit another effective use while keyword search owns the projection.
    counted(s,s.paths[0],8)
    g.search_box.clear();g._execute_search()
    assert wait_until(lambda: g._location_future is None)
    assert wait_until(lambda:g._frequent_future is None and paths(g)==[s.paths[0],outside])
    QTest.mouseClick(g.btn_frequent,Qt.LeftButton)
    assert not g.btn_frequent.isChecked() and g.current_node==s.parent and g._resource_lens is None
    assert g.search_scope=='all' and outside not in paths(g)
    QTest.mouseClick(g.btn_frequent,Qt.LeftButton)
    assert wait_until(lambda:g._frequent_future is None)
    g.set_node(s.other)
    assert g.current_node==s.other and g._resource_lens is None and not g.btn_frequent.isChecked()
