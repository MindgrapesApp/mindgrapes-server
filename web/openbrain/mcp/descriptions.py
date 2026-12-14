# ABOUTME: Canonical MCP tool descriptions shipped to clients.
# ABOUTME: The five-section template is the shipped MCP contract; keep it identical.

SERVER_INSTRUCTIONS = """Mind Grapes is a durable, cross-AI memory store: episodic experiences plus a semantic entity/claim graph. Any MCP client can read from it and contribute to it — treat it as a persistent knowledge layer, not session scratch space.

Reading — pick the tool by intent:
- search_thoughts: evergreen lookups by topic, person, or idea ("what do we know about X").
- recall_recent: time-anchored queries ("last night", "yesterday", "this week") — the window is applied before semantic ranking.
- list_thoughts: deterministic metadata scans (type / topic / person / last-N-days).
Before reporting "nothing found", broaden the query or try another read.

Writing — capture only what another project, with another AI, would want back: decisions with their reasons, measurements, people and relationship facts, durable outcomes. One idea per capture, two to four plain sentences. Every proper noun becomes an entity, so name products, people, orgs and techniques, but never file names, paths, functions, env vars, line numbers or ticket ids. Describe those instead. Session logs and debugging notes belong in the repo, not here. For named people, just pass structured participants — capture_thought resolves each name server-side (reuse / provisional-bind / create) and only asks you to disambiguate when it returns a needs_disambiguation block. A pre-call to resolve_entity is optional, for when you want the recommendation before capturing.

Maintenance — periodically drain review_queue so merges, low-confidence claims, and disambiguations don't accumulate.

See the brain://workflows resource for canonical multi-tool recipes."""

SEARCH_THOUGHTS = """Hybrid search over the brain (vector + lexical fused via reciprocal rank fusion). person/topic filters dereference through entity aliases — searching by canonical name surfaces experiences captured under any alias and follows soft-merge pointers. Set with_provenance=true to attach the claim provenance block (support_kind, confidence, sources) to each hit so the caller can surface uncertainty rather than propagate it as fact. A provenance claim with valid_until set held until that date: a later claim (superseded_by) ended it, for example a used_to_work_at ending a works_at. Answer "current" questions only from claims whose valid_until is null; ended claims stay listed as history. Results are scoped to the calling member — your own experiences plus anything marked shared; the legacy operator key sees everything.

Use when: the caller wants evergreen lookups by topic, person, or idea ("what do we know about Fernworks", "captures mentioning Grace").
Don't use when: the query is time-anchored ("last night", "yesterday", "this week") — call recall_recent instead so the time window is applied before semantic ranking.
On empty result: broaden the query, drop person/topic filters, or fall back to recall_recent with a wider days window. Reporting "nothing found" without one of those fallbacks is a bug.

Note: this server intentionally does not expose `search` / `fetch` aliases for ChatGPT compatibility. Callers must use search_thoughts directly.

Cost: low (one embedding call + one SQL hybrid query, <300ms typical).
Idempotent: yes.
Reversible: N/A (read-only).
Side effects: writes a brain.recall_events row per call so salience can be recomputed."""

LIST_THOUGHTS = """Recency-ordered listing of captured thoughts with optional metadata filters (type, topic, person, last-N-days). Uses jsonb metadata containment, not embeddings — fast and exact, but only matches what was extracted at capture time. Results are scoped to the calling member — your own experiences plus anything marked shared; the legacy operator key sees everything.

Use when: the caller wants a chronological scan ("what did I capture last week?", "all observations about Acme") or needs deterministic filtering by an extracted tag.
Don't use when: the query is semantic or fuzzy — search_thoughts will rank by meaning instead of relying on metadata that may not have been extracted. For time-anchored semantic queries use recall_recent.
On empty result: relax the filter (drop topic or person), widen days, or call search_thoughts with the same intent phrased as a query.

Cost: low (single indexed SQL query).
Idempotent: yes.
Reversible: N/A (read-only).
Side effects: none."""

THOUGHT_STATS = """Aggregate counts for the brain: total experiences, type histogram, top topics, top mentioned people, and date range. Computed from brain.experiences metadata, so reflects what extraction has captured rather than the brain.entities canonical view.

Use when: priming a fresh session ("what's in this brain?"), spot-checking corpus growth, or surfacing top-of-mind topics.
Don't use when: the caller wants entity-aware counts (canonical names with merged aliases collapsed) — that belongs to a future brain://summary resource (issue #16), not this tool.
On empty result: an empty brain is a real signal; don't paper over it. Suggest capture_thought to populate.

Cost: low (one count + one full metadata scan; acceptable while the brain is small).
Idempotent: yes.
Reversible: N/A (read-only).
Side effects: none."""

GET_EXPERIENCE = """Fetch one experience by id in full: its content, the entities mentioned in it (surface forms + merge pointers), and the claims sourced from it (each with predicate, polarity, confidence, support_kind, and subject/object entities). A claim with valid_until set held until that date, and superseded_by is the later claim that ended it; treat it as past, not current. This is the fetch half of the search/fetch pair — search_thoughts / list_thoughts / recall_recent return ids and excerpts; get_experience re-reads a single capture completely.

Use when: you already hold an experience_id — returned by capture_thought, surfaced as a search_thoughts / list_thoughts / recall_recent hit, or referenced by who_was_at — and want the full record (complete content + mentions + claim provenance) rather than the excerpt.
Don't use when: you're searching by topic, person, or time (use search_thoughts / recall_recent / list_thoughts), or you want an entity's profile rather than one capture (that's a different shape).
On empty result: found=false means the id does not exist OR it is private and not yours — these are deliberately indistinguishable, so do not infer existence from a miss. Re-check the id; one taken from a search hit will resolve.

Retired entities (retire_entity): a claim whose subject or object is retired is left out of the claims; the mention list still names the retired entity, since the note did mention it.

Lifecycle: superseded and soft-deleted experiences still resolve (so an audit deep-link loads), flagged is_live=false; live rows are is_live=true.

Attachments (#42): when the experience has an attachment, the result carries an optional top-level `attachment` block {presigned_url, mime, width, height, byte_len} (absent/None otherwise). The presigned_url is a short-lived (~60s) bearer URL, REGENERATED on every call — do not cache or persist it, and expect a fresh value each read. mime/width/height/byte_len come off the row, so you can render metadata without fetching bytes. Un-share cannot revoke a URL already handed out (no clawback, per #48); the short TTL is the only bound. The block is minted only after the viewer read check passes — a row you can't read returns found=false with no attachment.

Cost: low (indexed SQL lookups by primary/foreign key, no embedding call; one presign computation when an attachment exists).
Idempotent: yes (though the presigned_url differs each call by design).
Reversible: N/A (read-only).
Side effects: none — unlike search_thoughts / recall_recent, this does not write a brain.recall_events row."""

CAPTURE_IMAGE = """Save an image as a first-class, searchable experience backed by a bounded WebP derivative in object storage. The image's `content` is a text description (caller-supplied is primary; a vision fallback covers the textless case only for 'shared' captures), so existing search_thoughts / recall_recent / who_was_at surface it with no new retrieval code. Location (params beat EXIF), an optional `event`, and `participants` are linked as entities so "what happened at <event>" and "in <place>" return the image. Routes through the same write path as capture_thought (owner/visibility stamping, participant resolution, needs_disambiguation) — it is capture_thought for pixels, not a parallel path.

Two intake shapes, supply exactly one:
- `image_base64` — SMALL pasted screenshots only, hard ceiling 256KB of base64 (a 1MB photo is ~350k tokens, uncallable). The server decodes, validates, re-encodes to <=1024px WebP, and uploads.
- `object_key` (+ `original_sha256`, `mime`, `width`, `height`) — the durable app path: the app already uploaded the derivative via a presigned S3 PUT, so no bytes cross the tool boundary. PREFER this for real photos.

Description derivation: pass `description` whenever the device/app has one (on-device OCR + labels are the best describer). `ocr` text is folded into the embedded content ("Detected text: ...") so a receipt/whiteboard is searchable, with the raw copy kept in `metadata`. With NO description: a 'shared' image is described by the third-party vision model; a 'private'/default image is NEVER egressed — it fails closed to a deterministic placeholder ("[image captured ..., description pending]") and is flagged for a later re-description pass.

Use when: the caller has an image worth remembering (a photo of an event, a screenshot, a whiteboard, a receipt) and wants it recallable alongside text memories.
Don't use when: the content is textual (use capture_thought), the same image is already captured (identity is the sha256 of the original bytes — a re-capture dedupes to one stored blob), or you'd need to base64 a large photo (use the presigned-PUT object_key path instead).
On empty result: N/A (this is a write).

Cost: medium-high (image decode + re-encode, one embedding call, an S3 put, and — only for a description-less 'shared' image — a slower third-party vision call).
Idempotent: no (each call writes a new experience + attachment row); the underlying blob is content-addressed, so repeated captures of the same bytes share one stored object.
Reversible: partially — like capture_thought, occurred_at/metadata/visibility are editable via update_experience and content edits supersede (the attachment carries forward). Deleting the experience cascades its attachment; the shared blob survives until the GC reaper (a follow-up) reaps it.
Side effects: writes brain.experiences + brain.attachments + brain.blobs and uploads an object to S3. For a description-less 'shared' capture ONLY, sends the (derivative) image bytes to a third-party vision model — a cross-boundary egress documented in docs/deploy.md; private captures never egress."""

CAPTURE_THOUGHT = """Save a new experience to the brain. Bare form (just `content`) generates an embedding and runs server-side LLM metadata extraction synchronously. Structured form (any of occurred_at / participants / predicate_hints / source_kind / source_ref) skips LLM extraction for the provided fields, resolves participants to brain.entities synchronously, and returns the new experience_id plus per-participant entity info. Claim extraction always runs asynchronously via pg_cron. A note stating that an employment ended ("left X", "no longer works at X") ends the older works_at claim automatically once its claims are extracted; nothing needs retracting. An optional `visibility` ('private' default — only the owner; 'shared' — readable by other household members) sets who can read it; every capture is stamped with the authenticated member as owner.

Participant resolution is capture-then-reconcile (#8) — no resolve_entity pre-call needed. Each named participant resolves server-side to one of: a strong match (bound to the existing entity), a clear miss (a fresh entity is created), or a borderline best-guess (bound to the most-likely entity but flagged `provisional: true`). For each provisional bind the result carries a `needs_disambiguation` block with the candidate ids, a question/options, and a request_disambiguation token — surface those to the user and feed the choice back through resolve_disambiguation, which reconciles the bind (confirm keeps it; reject repoints the mention to a new entity). Provisional binds also queue in review_queue, so an unresolved guess is never silent. Pre-resolved participants passed with an explicit `entity_id` are always linked directly and never provisional.

Use when: the caller has a standalone, self-identifying statement worth remembering — a decision, a finding, identity context, a meeting outcome. Pass structured fields whenever the caller already knows them (process-meeting skill, transcript ingestion) so extraction can't hallucinate them.
Don't use when: the same fact is already captured (search_thoughts first to dedupe), the content is a transient code edit or intermediate debugging step, or the caller is mid-stream and could batch the capture later.
On empty result: N/A (this is a write).

Cost: medium (one embedding call + bare form runs a synchronous LLM metadata extraction; structured form is faster).
Idempotent: no (each call writes a new experience).
Reversible: partially — content is immutable by spec, but occurred_at/metadata/source_ref can be edited via update_experience, inferred claims can be retracted via retract_claim, and a provisional participant bind is reconciled via resolve_disambiguation.
Side effects: writes brain.experiences (legacy public.thoughts is now a view that reflects this row, stamped with owner + visibility), links brain.mentions, opens a brain.disambiguations row per provisional bind, enqueues async claim extraction. If the embeddings provider is unreachable the experience is still written, with a null embedding and `embedding_pending: true` in the result; the consolidation worker fills the embedding in before extracting claims, and until then the row is missing only from the vector channel of search_thoughts (list_thoughts and lexical matching still find it). If bare-form metadata extraction is unreachable, the row gets neutral fallback metadata."""

MERGE_ENTITIES = """Soft-merge a duplicate (loser) entity into the canonical (winner) entity. The loser's canonical_name and aliases are appended to the winner's aliases; loser.merged_into points at winner so existing claims and mentions follow the merge pointer at read time. Refuses a retired loser or winner (retire_entity); unretire_entity it first.

Use when: resolve_entity surfaces two rows for the same real-world person/topic and there is no merge candidate for them (for a review_queue merge candidate, resolve_merge_candidate also stamps the candidate and refuses stale pairs).
Don't use when: the caller wants to repoint a claim onto a stronger source (that's retract_claim plus a fresh capture), or when the two entities are different real-world things that just share a name (call request_disambiguation first if unsure).
On empty result: N/A (this is a write).

Cost: low.
Idempotent: no (subsequent calls error if the loser is already merged).
Reversible: yes via the recorded correction_events row, which carries the prior loser/winner state.
Side effects: writes brain.entities (loser.merged_into, winner.aliases) and brain.correction_events. If other entities were already merged into the loser, their merged_into is repointed at the winner too, so a merge pointer is always one hop from a live entity; each repointed entity gets its own correction_events row."""

RENAME_ENTITY = """Change an entity's canonical_name. The prior name is preserved as an alias so historical references still resolve.

Use when: the captured surface form was wrong (e.g. "A (last name unknown)" → "B") and the correction is confirmed, or canonicalization standardizes spelling/casing for a known entity.
Don't use when: the new name refers to a different real-world entity — that's a fresh capture, not a rename.
On empty result: N/A (this is a write).

Cost: low.
Idempotent: yes — renaming to the current canonical name is a no-op.
Reversible: yes via the recorded correction_events row.
Side effects: writes brain.entities and brain.correction_events."""

RETRACT_CLAIM = """Mark a claim as retracted (polarity='retracted') so it stops surfacing in search by default while remaining auditable.

Use when: a fact was wrong (the classic chained-inference hallucination — "C works at the accelerator" extracted from "she knows C from the accelerator") — typically because an inferred claim was extracted from a misread experience.
Don't use when: the claim was true at capture time but is now stale. Capture a note stating the end in plain words ("no longer works at X", "left X"); the server then marks the older works_at claim as past (valid_until) without retracting it. retract_claim stays for claims that were false.
On empty result: N/A (this is a write).

Cost: low.
Idempotent: no (errors if the claim is already retracted).
Reversible: yes via the recorded correction_events row.
Side effects: writes brain.claims.polarity and brain.correction_events."""

SPLIT_ENTITY = """Split one over-collapsed entity into two by repointing a subset of its references onto a different entity. This is the brain's only HARD reference rewrite: unlike merge_entities (soft — it just sets merged_into and lets reads chase the pointer), split_entity physically rewrites mentions.entity_id + claims.subject_id + claims.object_entity_id for the experiences in experience_ids (claims are scoped via claim_sources). into either mints a new entity ({canonical_name, kind?, aliases?, metadata?}; kind defaults to the source's) or names an existing one ({entity_id}), which must not be retired (retire_entity).

Use when: resolve_entity bound two real-world things to one entity at capture time — two people sharing a first name (the Karen case), a company vs. its product, two concepts fused by the embedder — and you can enumerate the experiences belonging to the other thing.
Don't use when: the two were wrongly split apart and are really the same thing (that's merge_entities), or you only need to undo a soft merge (that's unmerge_entity). If unsure which experiences belong to which side, scope first with who_was_at / search_thoughts.
On empty result: N/A (this is a write). A scope that repoints zero references means experience_ids was wrong — re-scope rather than assume success.

Cost: low.
Idempotent: no — re-running with into.create mints a second entity; with into.entity_id it's a no-op once the references have moved.
Reversible: yes — split back over the same experience set (swap source/target), guided by the recorded correction_events row.
Side effects: writes brain.mentions, brain.claims, optionally a new brain.entities row, and brain.correction_events."""

UNMERGE_ENTITY = """Undo a soft merge: clear entities.merged_into so the entity stands on its own again. True inverse of merge_entities, and cheap because merge never rewrote references — they simply stop following the pointer.

Use when: auto-consolidation or a manual merge_entities joined two entities that are actually distinct, and you want to separate them without touching their individual mentions/claims (those were never moved).
Don't use when: the entity was over-collapsed at CAPTURE time (references bound directly, merged_into is null) — there is no pointer to clear, so use split_entity instead. Not for renames or retractions.
On empty result: N/A (this is a write). Errors if the entity is not merged.

Cost: low.
Idempotent: no — errors if merged_into is already null.
Reversible: yes — re-run merge_entities, or consult the recorded correction_events row.
Side effects: writes brain.entities.merged_into and brain.correction_events. Entities that this entity's merge repointed at the winner are handed back to it, each with its own correction_events row. Reopens the merge_candidates row for the pair that was actually judged, which is not always the current merged_into. Unmerging out of a retired entity (retire_entity) is allowed and makes this entity live again, but the pair with the retired entity is closed as skipped instead of reopened, so it does not come back to review_queue, even after unretire_entity. Aliases that merge appended to the winner are intentionally left in place."""

UPDATE_EXPERIENCE = """Edit non-content fields on an experience: occurred_at, metadata, source_ref, visibility. content is immutable by spec — captures stay verbatim and corrections flow through claims.

Use when: temporal extraction got occurred_at wrong, the caller wants to add a source_ref they knew but didn't pass at capture time, richer metadata needs to be merged in after the fact, or the owner wants to share a private item with the household (visibility='shared') or pull it back (visibility='private').
Don't use when: the captured content itself is wrong — captures are immutable; either retract the wrong claims or supersede the experience with a fresh capture. Also don't try to change another member's item's visibility: only the owner may, and the call is refused otherwise.
On empty result: N/A (this is a write).

Visibility is owner-only and soft. Only the experience's owner can change it (the legacy operator key may change anything). Flipping shared→private stops the other member seeing the item going forward but does not retroactively un-share what they already saw or claims already derived — there is no clawback.

Cost: low.
Idempotent: yes.
Reversible: yes via the recorded correction_events row, which holds the full before/after diff.
Side effects: writes brain.experiences and brain.correction_events."""

RECALL_RECENT = """Time-window-then-semantic recall: filters experiences to the last N days, then runs hybrid search inside that window. Solves the "who did I meet last night" failure that motivated v2. Results are scoped to the calling member — your own experiences plus anything marked shared; the legacy operator key sees everything.

Use when: the query has implicit recency ("yesterday", "last week", "last night", "this morning"). Pass an empty query for a pure recency listing.
Don't use when: the lookup is evergreen and unbounded — search_thoughts is cheaper and will surface older matches that recall_recent's window would hide.
On empty result: broaden the days window, drop the source_kind filter, or fall back to search_thoughts with a date phrase in the query if the recency was approximate rather than literal.

Cost: low (one optional embedding + one SQL window+hybrid query).
Idempotent: yes.
Reversible: N/A (read-only).
Side effects: writes a brain.recall_events row per call."""

WHO_WAS_AT = """Resolve the set of entities mentioned at a specific experience or on a specific calendar date. Pass experience_id for a single capture, or date (YYYY-MM-DD) to span every experience whose occurred_at falls on that day (with captured_at fallback when temporal extraction was inconclusive).

Use when: the caller is reconstructing context ("who was at last night's dinner", "who came up in yesterday's notes").
Don't use when: the question is "everyone I've ever met named X" — call resolve_entity, or relationships_to for graph reachability.
On empty result: try a neighboring date (the temporal extractor may have placed the event one day off), or fall back to recall_recent with the same date to surface the underlying experiences.

Cost: low.
Idempotent: yes.
Reversible: N/A (read-only).
Side effects: none."""

RETIRE_ENTITY = """Retire an entity that is not a real thing: an empty bare first name, a junk phrase, an extraction artifact. Sets retired_at; nothing is deleted. A retired entity drops out of resolve_entity, relationships_to, entity lists and counts, and every claim whose subject or object is the entity is hidden from claim listings (hidden, not retracted). Its notes stay. Search and feed entity lists stop showing it, though a note's own mention list (get_experience, who_was_at) still names it. Pending merge candidates on it are closed as skipped and pending guessed links to it are cancelled, so review_queue stops asking about it. Pass dry_run=true first: it writes nothing and returns how many notes mention it, how many claims are hidden, the entities that would be left with no live mention and no visible claim (orphans), and the review items it would close.

Use when: an entity carries nothing real, and merging would teach a wrong alias while keep_separate would record a false "different thing" verdict, for example a 0-note bare first name paired with a well-attested full name. Each review_queue merge card offers it as a choice for either side.
Don't use when: the entity is real but has the wrong kind (retiring would hide a real thing), it duplicates another real entity (merge_entities), or some of its notes belong to a different entity (split_entity). Not for source-code identifiers you want gone for good; the /review code-names page deletes those. Refuses an entity merged into another: retire the entity it was merged into.
On empty result: N/A (this is a write). A dry run with zero notes and zero claims means nothing depends on it.

Cost: low.
Idempotent: no (errors with "already retired" on a second call).
Reversible: yes, unretire_entity restores the entity and its claims. Merge candidates and guesses it closed stay closed, and the same pair is not raised again.
Side effects: writes brain.entities (retired_at, retired_reason), brain.merge_candidates (status skipped), brain.disambiguations (status cancelled) and one brain.correction_events row listing what it closed. A later capture of the same name resolves as if the entity did not exist and may create a new one."""

UNRETIRE_ENTITY = """Undo retire_entity: clear retired_at so the entity, its links and its claims show again. Nothing was deleted, so nothing is rebuilt.

Use when: an entity was retired by mistake.
Don't use when: the entity is not retired (it errors), or you want a merge pair back: pairs that retire closed stay closed, so merge the two directly with merge_entities.
On empty result: N/A (this is a write).

Cost: low.
Idempotent: no (errors with "not retired" on a second call).
Reversible: yes, retire_entity again.
Side effects: writes brain.entities (retired_at, retired_reason) and one brain.correction_events row."""

RELATIONSHIPS_TO = """Recursive walk over non-retracted entity-to-entity claims. Returns reachable entities with their minimum hop count (BFS) and a propagated confidence — the product of each edge's claim confidence along the path — following merged_into so soft-merges don't sever the path. Paths whose running confidence falls below min_confidence (default 0.6, matching the review_queue low-confidence cutoff) are pruned; pass min_confidence=0 to disable the floor and walk every edge. Retired entities (retire_entity) and every claim they are an endpoint of are left out. Edges include ended relationships (a past employer is still reachable); search_thoughts provenance or get_experience shows which claims are past (valid_until set).

Use when: the caller wants graph reachability ("everyone I know through X", "orgs reachable from this person", "two-hop neighborhood of this entity"), optionally trusting only well-supported chains.
Don't use when: the caller only needs entities mentioned in one experience or on one date — that's who_was_at and is far cheaper. Don't use for free-text similarity either; that's search_thoughts.
On empty result: lower min_confidence (the default 0.6 floor may have pruned every multi-hop chain), increase max_hops (capped at 3 — cost grows ~8x per hop while reachability plateaus, so deeper walks buy almost nothing), or call resolve_entity to confirm the starting entity_id is correct (a typo in the seed will make the graph look empty).

Cost: medium (recursive CTE, bounded by max_hops; cost grows roughly with the local degree of the seed — counting the edges of every entity soft-merged into it, since those are walked too).
Idempotent: yes.
Reversible: N/A (read-only).
Side effects: none."""

RESOLVE_ENTITY = """Fuzzy + phonetic + semantic candidate lookup for a name. Returns ranked candidates with per-channel scores (trgm_score for name similarity, phon_match for dmetaphone equality, vec_score from embedding cosine, fused_score via reciprocal-rank fusion) plus a server-computed `recommendation` — 'reuse', 'disambiguate', or 'create' — banded from the top candidate's trgm_score. The 0.85/0.55 cut-points live server-side (one place to retune), so the recommendation is authoritative; callers no longer replicate the threshold logic. Pass context_text to bias the embedding channel toward the right person when several share a name. Retired entities (retire_entity) are never candidates.

Use when: you want the recommendation before capturing — e.g. to decide whether to pass an explicit entity_id to capture_thought. This is now OPTIONAL: capture_thought resolves and provisional-binds participants itself, so a pre-call is only worth it when you want to inspect candidates first. On 'reuse' pass the top entity_id; on 'disambiguate' surface the options; on 'create' just capture the name.
Don't use when: you're capturing a named participant and are happy to let the server resolve it (skip straight to capture_thought), or the caller wants every entity mentioned in one experience (who_was_at) or graph reachability (relationships_to) — those are different shapes.
On empty result: no candidates and recommendation='create'; the name is genuinely new. Proceed to capture_thought, which will create the entity. Do not silently invent an id.

Cost: low.
Idempotent: yes.
Reversible: N/A (read-only).
Side effects: none."""

REVIEW_QUEUE = """Returns items awaiting human review across six surfaces: borderline merge_candidates, low-confidence inferred claims (confidence<0.6), contradictions (claims with superseded_by set and no end date, not yet retracted), pending disambiguations, pending propose_correction rows, and split_candidates (over-connected "god node" entities). Pass kind to scope to one surface; default 'all' returns every queue. merge_candidates come most-at-stake first: ordered by the notes mentioning either side plus the non-retracted claims touching either side (each counted over the live entity and anything merged into it), then by similarity, then oldest first. Zero-impact merge candidates are deferred rather than listed: husk pairs (either side has no mention from a live note and no non-retracted claim) and pairs of claim-free concepts with at most one mention each. merge_candidates_deferred carries their count, the pending_reviews merge_candidates count leaves them out, and each pair resurfaces automatically once its entities gain a mention or claim. Pairs already decided are left out and not counted: a pair whose two sides now resolve (through merges) to one entity, or to two entities the owner kept separate under another row. Pending disambiguations whose source note was retracted are left out: a retract cancels them, and older ones are hidden. Pairs with a retired side and guesses about a retired entity (retire_entity) are left out and not counted. What clears each section: merge_candidates, resolve_merge_candidate (merge or keep_separate) or retire_entity on a side that is not a real thing; low_confidence_claims, confirm_claim or retract_claim; contradictions, nothing: the newer claim already wins (a claim a later claim ended is past, not a contradiction, and never listed); disambiguations, resolve_disambiguation; proposed_corrections, resolve_correction; split_candidates, nothing dismisses them: the list is the most-linked entities, and split_entity only drops one when enough references move off it.

Provisional participant binds from capture-then-reconcile (#8) surface in the disambiguations lane: capture_thought opens a pending brain.disambiguations token for every borderline best-guess bind, so the backlog of guesses shows up here rather than staying buried in a capture response no one re-reads. Drain them with resolve_disambiguation (confirm keeps the bind; reject repoints the mention).

split_candidates (#15) is a read-time degree pass over the claim graph: it counts the non-retracted claims incident on each entity (following merged_into so a soft-merge survivor accumulates its losers' degree) and surfaces the top-N most-connected as {entity_id, canonical_name, kind, degree}. A high degree flags a junk-drawer entity that may bury retrieval; act on it with the separate, human-initiated split_entity — the pass itself never mutates. Mechanical hubs central by bookkeeping rather than meaning (e.g. the owner "self" node) are excluded by a server-side name list, so a flagged entity is a genuine over-collapse candidate, not a legitimately central one.

Every item also carries agent-facing fields (#143 S5), additive to the fields above: summary (one plain sentence naming what is being asked, with entity names, the claim statement or a note excerpt instead of UUIDs), if_skipped (what happens if nobody acts: the default), and choices, a list of {label, effect, how, note} (note only when there is something to add). how is {tool, args}: the existing MCP tool call that performs that choice with its arguments filled in (resolve_disambiguation with token + choice index, resolve_merge_candidate with id + decision (+ winner_id on merge), confirm_claim with claim_id, retract_claim with claim_id + a default reason you may replace, resolve_correction with id + decision, split_entity with source_entity_id only, retire_entity with entity_id + a default reason you may replace). how is null when no MCP tool does it: note says so, and the owner does it on the /review page. contradictions have no choices; the newer claim already wins. Merge candidates add entity_a_name / entity_a_kind / entity_a_notes, the same for entity_b, and stakes_notes / stakes_claims. Every merge card offers, after merge and keep separate, one retire_entity choice per side, on that side's live entity; its label carries entity_a_live_notes / entity_a_claims (or the b fields): the notes from live notes that mention the side and the visible claims on it, the same counts retire_entity's dry run reports. entity_a_notes counts every mentioning note, live or not, so it can be higher. Low-confidence claims and contradictions add statement (contradictions also superseded_by_statement); low-confidence claims and provisional binds add excerpt, a source note excerpt scoped to what the caller may read (null otherwise). Provisional binds add surface, guessed_entity_id, guessed_name, warning {kind: numbers / swapped / part, reason, hard} when a name check fires (hard: true for numbers or swapped, which usually means a wrong guess; hard: false for part, one name containing the other, which is only a hint because most such guesses are right), and group_size when several pending guesses link the same name to the same entity: the group's first item also lists group_tokens, and every other member carries group_of (the first item's token). Rejecting group members one by one over MCP makes one new entity per note; the /review page folds a rejected group into one.

Pass limit (25 is a good size) to get at most that many items per surface, most urgent first: plain (agent-requested) disambiguation questions, then provisional binds with hard warnings, then bigger groups; merge pairs by stakes. totals gives the full pending count of each surface this call loaded (a scoped kind reports only its own surface) so you can tell the person how many remain; a surface listed in totals_capped (split_candidates, a top-N list) has no full count, so its totals entry is only how many came back. To page, resolve the items you were given and call again; resolved items leave the queue. Without limit every item comes back, which on a large disambiguation backlog can be too big for a client.

When helping a person drain the queue, show each item's summary and if_skipped (and warning.reason when warning.hard is true) rather than raw ids, lead with items whose warning.hard is true, and only call a choice's how after the person picks it.

Use when: starting a Phase-3-style reconciliation session, or periodically draining the queues so the brain doesn't accumulate uncertainty — including provisional participant binds and over-collapsed entities.
Don't use when: the caller is looking for content matches — this surfaces queue state, not search hits. Use search_thoughts or list_thoughts instead.
On empty result: the queues are clean — that's a healthy outcome, not an error. Don't suggest a fallback; report the empty state plainly.

Cost: low.
Idempotent: yes.
Reversible: N/A (read-only).
Side effects: none."""

PROPOSE_CORRECTION = """Queue a non-destructive correction proposal for human approval. Creates a brain.proposed_corrections row in 'pending' status — does not mutate the target.

Use when: the caller suspects something is wrong but lacks authority or confidence to mutate directly. Pair with review_queue(kind='proposed_corrections') to drain. suggested_change.action must be one resolve_correction can apply: repoint_participant, rename, retract (claim or experience target), or delete (experience target only); add a note or fix string to say what is wrong.
Don't use when: the caller is confident and authorized to fix the thing themselves — call merge_entities / rename_entity / retract_claim / update_experience directly so the change lands now and is auditable via correction_events.
On empty result: N/A (this is a write).

Cost: low.
Idempotent: no (each call queues a fresh proposal).
Reversible: trivial — the row is the change; reject it or delete it to undo.
Side effects: writes brain.proposed_corrections."""

RESOLVE_CORRECTION = """Drain a queued propose_correction: transition a brain.proposed_corrections row from pending to applied or rejected. On apply, dispatches suggested_change.action to the matching repair tool (repoint_participant → split_entity, rename → rename_entity, retract on a claim → retract_claim; delete or retract on an experience target → soft-delete that experience as the calling member, which also retracts claims it alone sourced) and stamps the row applied; on reject, stamps the row without mutating. If the repair refuses (unknown action, missing target, not the note's owner) the row returns to pending and the error says why. This is the only thing that makes a proposed correction actionable.

Use when: draining review_queue(kind='proposed_corrections') — an agent (or a past session) suspected something and queued a fix for later human decision; apply the good ones, reject the rest.
Don't use when: you are confident and authorized to fix the thing directly — call split_entity / rename_entity / retract_claim / merge_entities yourself rather than round-tripping through a proposal. Don't call on a proposal that is already resolved (it errors).
On empty result: N/A (this is a write).

Cost: low (plus the cost of the dispatched repair on apply).
Idempotent: no — errors if the proposal is not pending; apply mutates through the dispatched tool.
Reversible: depends on the action. rename and repoint_participant: yes, the dispatched tool records its own correction_events row (rename back, or split back). A claim retract: audited in correction_events, but no tool un-retracts a claim. Delete or retract on an experience target: no — the soft delete has no undelete tool, so confirm with the person before applying it. reject: yes, a status flip.
Side effects: writes brain.proposed_corrections (status/resolved_at/resolved_by) and, on apply, whatever the dispatched tool writes (entities/claims/mentions/experiences.deleted_at + correction_events). Deleting or retracting an experience also cancels the pending disambiguations whose source is that note."""

RESOLVE_MERGE_CANDIDATE = """Decide one pending review_queue merge candidate by its id. decision='merge' folds the other side of the pair into winner_id (required; must be one of the pair) exactly as merge_entities does, and stamps the candidate merged. A side merged into some other entity since the pair was raised is followed to that live entity, so the merge acts on the two live entities the card names; winner_id may be the side's original id or its live id. decision='keep_separate' stamps the candidate kept_separate and touches neither entity, so the pair stops coming back in review_queue; winner_id is ignored. Refuses a candidate that is not pending, or whose pair was already decided under another row, with an error that says "already". A merge also refuses a pair with a retired side (retire_entity).

Use when: draining review_queue(kind='merge_candidates'): the owner (or clear evidence) says the two entities are the same thing (merge) or different things (keep_separate). Prefer this over merge_entities when you hold a candidate id, because it also refuses stale pairs.
Don't use when: there is no candidate row (merge two entities you found yourself with merge_entities), or you are unsure: leave the candidate pending, or ask with request_disambiguation.
On empty result: N/A (this is a write).

Cost: low.
Idempotent: no (errors once the candidate is no longer pending).
Reversible: merge, yes via unmerge_entity and its correction_events row. keep_separate: no tool reopens the candidate, and the pair will not be suggested again.
Side effects: writes brain.merge_candidates (status, resolved_at); a merge also writes brain.entities (merged_into, aliases) and brain.correction_events."""

CONFIRM_CLAIM = """Vouch for a low-confidence inferred claim: raise its confidence to 0.9 so it leaves review_queue and relationship answers count it by default. The claim's support_kind and sources are untouched. Refuses a retracted or missing claim, and one already at 0.9 or above (that error says "already").

Use when: draining review_queue(kind='low_confidence_claims') and the owner, or a source you have read, says the claim is right.
Don't use when: the claim is wrong (use retract_claim) or you are only guessing it is right: leave it pending, since it already shows on entity pages at its current confidence.
On empty result: N/A (this is a write).

Cost: low.
Idempotent: yes in effect: a second call changes nothing and errors with "already confirmed".
Reversible: audited in correction_events with the prior confidence, but no tool lowers confidence again; retract_claim drops the claim if it later proves wrong.
Side effects: writes brain.claims.confidence and one brain.correction_events row."""

REQUEST_DISAMBIGUATION = """Halt the current task and ask the user to choose between options. Returns status='awaiting_user_disambiguation', a token, the question, and the options array — consuming LLMs MUST surface those options to the user verbatim instead of guessing, then call resolve_disambiguation(token, choice) with the user's selection.

Use when: resolve_entity returns multiple borderline candidates, a query is ambiguous, or a destructive operation needs explicit consent before the caller proceeds.
Don't use when: one candidate clearly dominates (top trgm_score >0.85 with a meaningful gap to runner-up) — guessing is fine there. Don't use for purely informational confirmations either; just proceed.
On empty result: N/A (this is a write).

Cost: low.
Idempotent: no (each call creates a fresh disambiguation row).
Reversible: yes — leave the token unresolved or resolve it with the corrective choice.
Side effects: writes brain.disambiguations."""

RESOLVE_DISAMBIGUATION = """Apply the user's choice to a pending disambiguation token. Pass either the option's index (number), its label (string), or the matching {label, value} object. When the token was opened by capture_thought for a provisional participant bind (#8), this also reconciles the bind: choosing the 'same as' option confirms it (the mention stays on the best-guess entity, and the surface is recorded as an alias so the next capture reuses that entity directly instead of re-asking); choosing the 'different' option repoints just that one bound mention onto a fresh entity — co-mentions of the same candidate in the same capture are left untouched. The result carries a `reconciliation` block on those tokens.

Use when: closing the loop after request_disambiguation — or a capture_thought needs_disambiguation block — surfaced options to the user; feed the user's literal choice through, don't reinterpret.
Don't use when: the original disambiguation has already been resolved (the call will error) or when the user declined to choose (leave the token unresolved so it stays in review_queue).
On empty result: N/A (this is a write).

Cost: low (plus a single-mention repoint when a provisional bind is rejected).
Idempotent: no (errors if the token is already resolved).
Reversible: the token flip is audited by the disambiguations row itself; a reject's mention repoint is reversible via its own correction_events row (split back). If reconciliation fails after the token is stamped, the token is reopened so the bind resurfaces in review_queue.
Side effects: writes brain.disambiguations; a confirmed provisional bind appends one alias to the candidate entity, and a rejected one writes brain.mentions + brain.entities + brain.correction_events via a mention-scoped split."""
