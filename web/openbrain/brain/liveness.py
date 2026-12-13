# ABOUTME: SQL fragments that decide whether an entity, or a claim through its endpoints, is live.
# ABOUTME: Live means unmerged AND unretired (#128); a unit test bans bare `merged_into is null` elsewhere.

# Format with .format(alias=...) on the fragment alone, then splice the result in:
# never .format a whole query, which may hold literal braces ('{}'::jsonb).

# A live entity row: not merged into another, not retired.
LIVE_ENTITY_SQL = "{alias}.merged_into is null and {alias}.retired_at is null"

# Any root, retired or not. Only a caller that means to include retired entities
# uses this (forget: a hard delete covers more than retire does).
ROOT_ENTITY_SQL = "{alias}.merged_into is null"

# The live root of a stored entity id is not retired. merged_into is one level
# deep (init/23), so the root is one pkey lookup away.
LIVE_ROOT_SQL = (
    "not exists (select 1 from brain.entities lr"
    " where lr.id = coalesce({alias}.merged_into, {alias}.id)"
    " and lr.retired_at is not null)"
)

# Neither endpoint of a claim has a retired root. A retired entity hides its claims
# from every listing; nothing is written, so un-retire restores them.
VISIBLE_CLAIM_SQL = (
    "not exists (select 1 from brain.entities ve"
    " join brain.entities vr on vr.id = coalesce(ve.merged_into, ve.id)"
    " where ve.id in ({claim}.subject_id, {claim}.object_entity_id)"
    " and vr.retired_at is not null)"
)
