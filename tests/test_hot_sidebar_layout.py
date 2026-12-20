"""Warm re-selection must not force a second sidebar geometry pass."""
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest

from test_send_ingress_gestures import make_gallery, session, wait


def test_tree_click_keeps_warm_scroll_without_forcing_sidebar_layout(session, monkeypatch):
    s = session
    storage = s.storage
    folder = storage.create_node('Second group')
    other = storage.create_node('Other nested', folder)
    storage.move_resources_to(s.paths, other, copy=True)
    for i in range(22):
        storage.create_node(f'Between {i:02d}')
    g = make_gallery(s)
    g.focus_timer.stop()
    tree = g.sidebar.tree

    def ready(node):
        return (g.current_node == node and g._view_signature_at_build == g._view_signature()
                and g.scroll_area.isEnabled() and g._location_future is None
                and g._loaded_count == g._target_load_count)

    wait(lambda: ready(s.node))
    gallery_scroll = g.scroll_area.verticalScrollBar()
    gallery_scroll.setValue(318)
    original_anchor = g.renderer.anchor()
    assert gallery_scroll.value() == 318 and original_anchor is not None

    parent = tree._find_item(folder)
    child = tree._find_item(other)
    bar = tree.verticalScrollBar()
    bar.setValue(bar.maximum() // 3)
    old_position = bar.value()
    assert not parent.isExpanded()
    # An explicit, different non-revealing selection still preserves collapse
    # and the sidebar's old scroll location.
    tree.select_node(other)
    assert not parent.isExpanded()
    assert tree.currentItem() is child and bar.value() == old_position
    # An explicit reveal must work even if the already-selected item is hidden.
    tree.select_node(other, reveal=True)
    assert parent.isExpanded() and tree.visualItemRect(child).isValid()

    def click(node):
        item = tree._find_item(node)
        tree.scrollToItem(item)
        wait(lambda: tree.itemAt(tree.visualItemRect(item).center()) == item
             and tree.viewport().rect().contains(tree.visualItemRect(item).center()))
        QTest.mouseClick(tree.viewport(), Qt.LeftButton, pos=tree.visualItemRect(item).center())
        wait(lambda: ready(node))

    click(other)
    click(s.node)
    assert g.renderer.anchor() == original_anchor
    assert gallery_scroll.value() == 318

    forced = []
    original = tree.doItemsLayout

    def layout():
        forced.append(tree.currentItem())
        return original()

    monkeypatch.setattr(tree, 'doItemsLayout', layout)
    click(other)
    click(s.node)
    assert not forced, 'Qt already selected this row; gallery must not force tree layout again'
    assert tree.currentItem() is tree._find_item(s.node)
    assert g.renderer.anchor() == original_anchor
    assert gallery_scroll.value() == 318
    assert tree._find_item(folder).isExpanded()

