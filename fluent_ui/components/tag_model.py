"""Tag semantics: a global library metadatum projected onto one location.

A tag is not a category. Resources carry tags, no node owns a tag, and the
panel only ever shows a projection of the tags that the resources of the
*effective* location actually use -- so a tag used only inside Folder2 does not
appear while the user is standing in Folder1.

The manual tag order is global and has exactly one copy. Filtering the
projection therefore never reorders anything: the panel always reads the same
single order, and a block move writes back into it while every tag the
projection left out keeps its relative position.

OCR text is deliberately absent. `ocr_text` and any future user-corrected OCR
text are search metadata only: they never become a tag, never appear here and
never take part in tag ordering.
"""
from fluent_ui.components.drop_contract import INSERT_AFTER, INSERT_BEFORE

# Why a rename / create was refused; the panel turns these into messages.
EMPTY = 'empty'
SPACE = 'space'
EXISTS = 'exists'


class TagItem:
    """One tag as the panel needs it: identity and current usage count."""

    __slots__ = ('name', 'count')

    def __init__(self, name, count=0):
        self.name = name
        self.count = count

    def __eq__(self, other):
        return isinstance(other, TagItem) and (self.name, self.count) == (other.name, other.count)

    def __repr__(self):
        return f"TagItem({self.name!r}, {self.count})"


class TagModel:
    """Data and rules for tags; nothing here knows how a panel looks."""

    def __init__(self, storage):
        self.storage = storage
        self._order = list(storage.tag_order())
        self._discovered = []
        self._visible = []

    # -- the single global order ---------------------------------------
    def order(self):
        return [*self._order, *self._discovered]

    def visible(self):
        return list(self._visible)

    def reload(self):
        self._order = list(self.storage.tag_order())
        self._discovered = []

    def _set_order(self, order):
        self._order = order
        self._discovered = []

    @staticmethod
    def validate(name):
        name = (name or '').strip()
        if not name:
            return EMPTY
        # Tags are stored space-separated on the resource, so a name that
        # contains a space could not survive a round trip.
        if any(ch.isspace() for ch in name):
            return SPACE
        return None

    # -- projection ----------------------------------------------------
    def project(self, node_id=None, resource_ids=None, tag_texts=None, *, usage=None):
        """The ordered tags the effective location uses, plus idle tags.

        `tag_texts` is tag text already in hand (a search result set carries
        it), otherwise `node_id` is counted as a whole subtree. A tag that no
        resource anywhere uses carries no location, so it stays visible in
        every location -- that is what makes a freshly created tag usable
        instead of vanishing the moment it is created.
        """
        if usage is not None:
            counts, library = usage
        elif tag_texts is not None:
            counts = self.storage.count_tags(tag_texts)
            library = self.storage.tag_usage()
        else:
            counts = self.storage.tag_usage(node_id=node_id, resource_ids=resource_ids)
            library = counts if node_id is None and resource_ids is None else self.storage.tag_usage()

        # Legacy/imported resource tags may not have a manual order. Use the
        # already-read catalog statistics for a deterministic tail, not a GUI
        # write. A later user edit can persist the displayed order explicitly.
        discovered = (set(counts) | set(library)) - set(self._order) - {''}
        self._discovered = sorted(discovered, key=lambda name: (name.casefold(), name))
        idle = {name for name in self._order if not library.get(name) and name not in counts}
        items = [TagItem(name, counts.get(name, 0)) for name in self.order()
                 if name in counts or name in idle]
        self._visible = [item.name for item in items]
        return items

    def names(self):
        return self.order()

    # -- mutations -----------------------------------------------------
    def create(self, name):
        """Create a global tag. Never a child of the current category."""
        reason = self.validate(name)
        if reason:
            return reason
        name = name.strip()
        order = self.order()
        if name in order:
            return EXISTS
        order.append(name)
        self.storage.set_tag_order(order)
        self._set_order(order)
        return None

    def rename(self, old, new):
        reason = self.validate(new)
        if reason:
            return reason, ()
        new = new.strip()
        if new == old:
            return None, ()
        current = self.order()
        if new in current:
            return EXISTS, ()
        renamed = [new if name == old else name for name in current]
        if new not in renamed:
            renamed.append(new)
        order = list(dict.fromkeys(renamed))
        changed = self.storage.rename_tag(old, new, order=order)
        self._set_order(order)
        return None, changed

    def delete(self, names):
        """Remove the tag relation from every resource; files stay untouched."""
        names = {name for name in names if name}
        order = [name for name in self.order() if name not in names]
        changed = self.storage.delete_tags(names, order=order)
        self._set_order(order)
        return changed

    def reorder(self, moving, target=None, placement=INSERT_BEFORE):
        """Move a whole block inside the single global order.

        Only the block moves. Tags the projection filtered out keep their
        relative order, and a block dropped at the end of the visible list
        lands right after the last visible tag instead of jumping past every
        hidden one. The block itself keeps its internal order.
        """
        from services.manual_order import selection_block, insertion_position, insert_block
        current = self.order()
        moving = selection_block(current, moving)
        if not moving:
            return False
        if target in moving:
            return False
        rest = [name for name in current if name not in set(moving)]
        index = insertion_position(current, moving, target, placement == INSERT_AFTER, self._visible)
        order = insert_block(rest, moving, index)
        if order == current:
            return False
        self.storage.set_tag_order(order)
        self._set_order(order)
        return True
