"""An accepted resource gesture, independent of clipboard/native delivery work."""
from dataclasses import dataclass, replace
import time


@dataclass(frozen=True)
class UsageEvent:
    library: object
    resource_ids: tuple[str, ...]
    limit: int
    used_at: int
    kind: str
    bindings: tuple

    @classmethod
    def capture(cls, storage, resource_ids, limit, *, used_at=None,
                expected_library=None, kind='send', bindings=None):
        # UI binds to a specific index object, not a path that can be reused.
        library = getattr(storage, 'index', None)
        if (library is None or (expected_library is not None and library is not expected_library)
                or getattr(storage, '_library_switching', False)):
            return None
        ids = tuple(dict.fromkeys(resource_ids))
        if not ids or any(not key for key in ids):
            return None
        if bindings is None:
            watched = [library.watch_resource_binding(key) for key in ids]
            bindings = tuple((binding, binding.state) for binding in watched)
        event = cls(library, ids, limit, time.time_ns() if used_at is None else used_at, kind, tuple(bindings))
        return event if event.still_valid(storage) else None

    def still_valid(self, storage):
        return (getattr(storage, 'index', None) is self.library
                and not getattr(storage, '_library_switching', False)
                and all(binding.unchanged(version) for binding, version in self.bindings))

    def delivered(self, storage):
        # A drag can outlive its source projection; count actual drop time.
        return replace(self, used_at=time.time_ns()) if self.still_valid(storage) else None

    def persist(self, storage):
        # Validate the origin, not the current view. An already accepted event
        # belongs to its original library even if the user later navigates away.
        if getattr(storage, 'index', None) is self.library:
            storage.record_resource_usage(self.resource_ids, self.limit, used_at=self.used_at)


@dataclass(frozen=True)
class DragUsage:
    storage: object
    send_service: object
    event: UsageEvent

    def is_current(self):
        return self.event.still_valid(self.storage)

    def __call__(self):
        accepted = self.event.delivered(self.storage)
        if accepted is not None:
            self.send_service.submit_usage(self.storage, accepted)


def capture_drag_completion(storage, send_service, resource_ids, limit, library, *, paths=None):
    """Bind drag payload/version before entering Qt's/OLE's nested event loop."""
    if library is None:
        return None
    event = UsageEvent.capture(storage, resource_ids, limit, expected_library=library, kind='external_drag')
    if event is None:
        return None
    if paths is not None:
        # A card may outlive its catalog row, even before the drag starts.
        # Validate paths against the already-watched IDs, not the converse.
        current = tuple(dict.fromkeys(library.resource_ids(paths)))
        if current != event.resource_ids or not event.still_valid(storage):
            return None
    return DragUsage(storage, send_service, event)
