-- ABOUTME: Adds retired_at/retired_reason to brain.entities and brain.entity_is_live (#128).
-- ABOUTME: Re-declares every live definition that meant "not merged" so it also means "not retired".
--
-- Issue #128: a junk entity (a task phrase minted as a person, an empty bare
-- first name) needs a reversible "retire" that hides it without deleting it and
-- without merging it into a real entity. Retire sets retired_at; un-retire clears
-- it. Both are audited through brain.correction_events by the service layer.
--
-- One question now decides "is this entity live": merged_into is null AND
-- retired_at is null. brain.entity_is_live(e) answers it in SQL; the app spells it
-- through openbrain/brain/liveness.py, and a unit test fails CI on any new bare
-- `merged_into is null` filter.
--
-- entity_is_live must NOT be strict: Postgres only inlines a strict SQL function
-- when its body is strict too, and `is null` is not. Inlined, the planner sees the
-- plain columns and can still use the partial index below (measured on dev,
-- 2026-12-13; an EXPLAIN integration test keeps checking it).
--
-- While every retired_at is null, every definition here returns exactly what the
-- one it replaces returned.
--
-- Ordering: sorts after init/24-capture-idempotency.sql. Idempotent: add column
-- if not exists, create or replace, drop/create if (not) exists, on-conflict
-- schema_version insert. Safe to re-run via `manage.py brain_ledger migrate`.

alter table brain.entities
  add column if not exists retired_at timestamptz,
  add column if not exists retired_reason text;

create or replace function brain.entity_is_live(e brain.entities) returns boolean
language sql immutable parallel safe
as $$ select e.merged_into is null and e.retired_at is null $$;

drop index if exists brain.entities_kind_idx;
create index if not exists entities_kind_live_idx
  on brain.entities (kind) where merged_into is null and retired_at is null;

-- ---------------------------------------------------------------------------
-- resolve_entity: init/21's body with the three "not merged" filters swapped for
-- brain.entity_is_live(e). Signature, ranking and return shape are unchanged.
-- ---------------------------------------------------------------------------

create or replace function brain.resolve_entity(
  p_name              text,
  p_context_embedding vector(1536),
  p_kind              brain.entity_kind,
  p_top_k             int default 5
) returns table(
  entity_id   uuid,
  trgm_score  real,
  phon_match  boolean,
  vec_score   real,
  fused_score real
)
language sql stable as $$
  with
  trgm as (
    select id, score, row_number() over (order by score desc) as rnk
      from (
        select e.id,
               greatest(
                 similarity(e.canonical_name, p_name),
                 coalesce((select max(similarity(a, p_name)) from unnest(e.aliases) a), 0),
                 similarity(brain.aliases_haystack(e.aliases), p_name)
               )::real as score
          from brain.entities e
         where e.kind = p_kind
           and brain.entity_is_live(e)
           and (e.canonical_name % p_name
                or brain.aliases_haystack(e.aliases) % p_name
                or exists (select 1 from unnest(e.aliases) a where a % p_name))
         order by score desc
         -- ponytail: the unnest branch can't use an index, so this seq-scans whatever the
         -- other two branches could have used their GIN indexes for. 4,208 entities as of
         -- 2026-07-15; revisit if that passes ~100k.
         limit 50
      ) s
  ),
  phon as (
    select e.id,
           true as is_match
      from brain.entities e
     where e.kind = p_kind
       and brain.entity_is_live(e)
       and (dmetaphone(e.canonical_name) = dmetaphone(p_name)
            -- alias-aware like the trgm channel (#171): an alias may phon-match even when
            -- the canonical name does not — e.g. 'Ada Lovelace' via its alias 'Ada'.
            -- dmetaphone is unindexed, so this filters the kind-scoped set row by row
            -- before the limit — same seq-scan class as the trgm unnest; revisit ~100k.
            or exists (select 1 from unnest(e.aliases) a
                        where dmetaphone(a) = dmetaphone(p_name)))
     limit 50
  ),
  vec as (
    select e.id,
           (1 - (e.embedding <=> p_context_embedding))::real as score,
           row_number() over (order by e.embedding <=> p_context_embedding) as rnk
      from brain.entities e
     where e.kind = p_kind
       and brain.entity_is_live(e)
       and e.embedding is not null
       and p_context_embedding is not null
     -- Nearest 50, not an arbitrary 50: without this the limit cut the set before the
     -- rnk window ever saw it (#73).
     order by e.embedding <=> p_context_embedding
     limit 50
  ),
  fused as (
    select coalesce(t.id, p.id, v.id) as id,
           coalesce(t.score, 0)        as trgm_score,
           coalesce(p.is_match, false) as phon_match,
           coalesce(v.score, 0)        as vec_score,
           (
             coalesce(1.0 / (60 + t.rnk), 0)
             -- Tiebreak only: the top-rank RRF step at k=60 is 1/61 - 1/62 ≈ 0.000264,
             -- so this bonus must stay below 0.000264 or a phon-only match could
             -- displace a top-ranked trgm match (#17). Steps shrink with rank and dip
             -- under 0.0001 past rank ~40, so deep ranks can still reorder — harmless
             -- while callers take top_k <= 5; shrink the bonus if that changes.
             + case when p.is_match then 0.0001 else 0 end
             + coalesce(1.0 / (60 + v.rnk), 0)
           )::real as fused_score
      from trgm t
      full outer join phon p on p.id = t.id
      full outer join vec  v on v.id = coalesce(t.id, p.id)
  )
  select id, trgm_score, phon_match, vec_score, fused_score
    from fused
   where id is not null
   -- An exact name/alias match outranks fusion (#73). Ties among exact matches, and every
   -- inexact candidate, fall through to the fused ordering unchanged.
   order by (trgm_score >= 1.0) desc, fused_score desc, trgm_score desc
   limit p_top_k;
$$;

-- ---------------------------------------------------------------------------
-- relationships_to: init/22's body plus two root checks. A retired seed returns
-- nothing; an edge whose counter-party's root is retired is dropped. The member
-- expansion that keeps the walk indexable (init/22) is unchanged.
-- ---------------------------------------------------------------------------

create or replace function brain.relationships_to(
  p_entity_id       uuid,
  p_max_hops        int default 2,
  p_min_confidence  real default 0
) returns table (
  entity_id   uuid,
  hops        int,
  confidence  real
)
language sql stable as $$
  with recursive
  seed as (
    select r.id
      from brain.entities e
      join brain.entities r on r.id = coalesce(e.merged_into, e.id)
     where e.id = p_entity_id
       and r.retired_at is null
  ),
  walk(node, hops, conf, visited) as (
    select s.id, 0, 1.0::real, array[s.id]
      from seed s
    union all
    select coalesce(other.merged_into, other.id) as node,
           w.hops + 1,
           (w.conf * c.confidence)::real,
           w.visited || coalesce(other.merged_into, other.id)
      from walk w
      -- The survivor's merge members: itself, plus every entity merged into it.
      -- Claims still store the pre-merge ids, so this is what the lookup anchors on.
      join lateral (
        select w.node as id
         union all
        select m.id from brain.entities m where m.merged_into = w.node
      ) mem on true
      join brain.claims c
        on (c.subject_id = mem.id or c.object_entity_id = mem.id)
       and c.polarity <> 'retracted'
       and c.object_entity_id is not null
      join brain.entities other
        on other.id = case
             when c.subject_id = mem.id then c.object_entity_id
             else c.subject_id
           end
      -- The counter-party's root must not be retired (#128): a pkey lookup per edge.
      join brain.entities oroot
        on oroot.id = coalesce(other.merged_into, other.id)
       and oroot.retired_at is null
     where w.hops < p_max_hops
       and not (coalesce(other.merged_into, other.id) = any(w.visited))
       and (w.conf * c.confidence) >= p_min_confidence
  )
  select node as entity_id, min(hops) as hops, max(conf)::real as confidence
    from walk
   where hops > 0
   group by node
   order by min(hops), node;
$$;

-- ---------------------------------------------------------------------------
-- summary_cache: init/11's matview with live entities and visible claims only.
-- Nothing depends on the view; the refresh procedure and cron job reference it
-- by name, so they survive the drop.
-- ---------------------------------------------------------------------------

drop materialized view if exists brain.summary_cache cascade;

create materialized view brain.summary_cache as
with
  singleton as (select 1::int as id),
  live as (
    select * from brain.experiences
     where superseded_by is null
       and deleted_at is null
  ),
  exp_counts as (
    select count(*)::bigint as c,
           min(captured_at) as earliest,
           max(captured_at) as latest
      from live
  ),
  ent_count as (
    select count(*)::bigint as c
      from brain.entities e
     where brain.entity_is_live(e)
  ),
  claim_count as (
    select count(*)::bigint as c
      from brain.claims c
     where c.polarity <> 'retracted'
       -- A claim with a retired endpoint root is hidden everywhere it is listed (#128).
       and not exists (select 1 from brain.entities ve
                         join brain.entities vr on vr.id = coalesce(ve.merged_into, ve.id)
                        where ve.id in (c.subject_id, c.object_entity_id)
                          and vr.retired_at is not null)
  ),
  top_entities as (
    select coalesce(jsonb_agg(row_to_json(t)::jsonb order by t.mention_count desc), '[]'::jsonb) as arr
      from (
        select e.id::text     as id,
               e.canonical_name,
               e.kind::text   as kind,
               count(m.*)::int as mention_count
          from brain.entities e
          join brain.mentions m on m.entity_id = e.id
          join live           on live.id = m.experience_id
         where brain.entity_is_live(e)
         group by e.id, e.canonical_name, e.kind
         order by count(m.*) desc, e.canonical_name
         limit 10
      ) t
  ),
  top_topics as (
    select coalesce(jsonb_agg(row_to_json(t)::jsonb order by t.count desc), '[]'::jsonb) as arr
      from (
        select topic, count(*)::int as count
          from live,
               lateral jsonb_array_elements_text(coalesce(metadata->'topics', '[]'::jsonb)) as topic
         group by topic
         order by count(*) desc, topic
         limit 10
      ) t
  )
select
  singleton.id              as singleton,
  exp_counts.c              as experience_count,
  ent_count.c               as entity_count,
  claim_count.c             as claim_count,
  exp_counts.earliest       as time_range_earliest,
  exp_counts.latest         as time_range_latest,
  top_entities.arr          as top_entities,
  top_topics.arr            as top_topics,
  now()                     as refreshed_at
from singleton, exp_counts, ent_count, claim_count, top_entities, top_topics;

create unique index summary_cache_singleton_idx
  on brain.summary_cache (singleton);

refresh materialized view brain.summary_cache;

insert into brain.schema_version (version, description)
  values (20, 'retire-entity: retired_at + brain.entity_is_live; live = unmerged and unretired (#128)')
  on conflict (version) do nothing;
