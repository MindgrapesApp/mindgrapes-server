"""Domain exceptions for the brain write services.

Views translate these to HTTP: ExperienceNotFound → 404 (indistinguishable from
a genuinely missing row — the soft-privacy rule), NotOwner → 403. Keeping them
free of any Django/HTTP import lets the service layer stay transport-agnostic and
unit-testable without a request.
"""


class ExperienceNotFound(Exception):
    """No such experience, or the viewer may not read it (private-not-mine 404)."""


class NotOwner(Exception):
    """The viewer may see the row but does not own it; writes are forbidden."""


class Superseded(Exception):
    """The experience was superseded by a newer version; it cannot be retracted."""


class ReviewActionRefused(ValueError):
    """A review decision could not be applied; the item stays pending.

    Distinct from a plain ValueError ('already <status>'), which the review UI
    reads as "someone already handled this". A ValueError subclass so the MCP
    error text and existing callers are unchanged.

    code is an optional stable key set where the refusal is raised (for example
    unknown_action, entity_merged, note_not_found) and fields carry its values,
    so the review UI picks its sentence from them, never from the message text.
    """

    def __init__(self, message: str = "", *, code: str | None = None, **fields):
        super().__init__(message)
        self.code = code
        self.fields = fields


class EntityMerged(ValueError):
    """The entity a write names was merged into another (merged_into is set).

    A ValueError subclass carrying the same message as before, so MCP callers
    see no change; reviews map it to the entity_merged refusal code.
    """

    def __init__(self, message: str, *, entity_id: str, merged_into: str):
        super().__init__(message)
        self.entity_id = entity_id
        self.merged_into = merged_into


class EntityRetired(ValueError):
    """The entity a write names is retired (retired_at is set, #128).

    Merge and split refuse a retired side or target; reviews map it to the
    entity_retired refusal code. Un-retire it first.
    """

    def __init__(self, message: str, *, entity_id: str):
        super().__init__(message)
        self.entity_id = entity_id
