// Shared TypeScript types matching the backend Pydantic models

export type SystemMode = "world_architect" | "autonomous_gm" | "gm_assistant";

export interface Session {
  id: string;
  title: string;
  mode: SystemMode;
  multiverse_id: string | null;
  multiverse_label?: string | null;
  universe_id: string | null;
  universe_label?: string | null;
  world_id: string | null;
  character_id: string | null;
  speaker_character_id?: string | null;
  speaker_label?: string | null;
  controlled_character_ids?: string[];
  system_id?: string | null;
  pack_id?: string | null;
  system_source_type?: string | null;
  system_source_id?: string | null;
  system_label?: string | null;
  benchmark_id?: string | null;
  benchmark_label?: string | null;
  tone?: string;
  play_mode?: string;
  roll_model?: string; // "tap" | "manual" | "gm"
  scene_id?: string | null;
  story_id?: string | null;
  phase?: string;
  created_at: string;
  updated_at: string;
  message_count: number;
  // P1.4 — persisted wrap-up artifacts (null until "Wrap up session" runs).
  recap_text?: string | null;
  wrapped_up_at?: string | null;
  // P3.3 — GM archive flag for gm_assistant recordings.
  archived?: boolean;
}

export interface PlaytestBenchmark {
  benchmark_id: string;
  name: string;
  description: string;
  comparison_group?: string | null;
  mode: string;
  tone: string;
  play_mode: string;
  system_name?: string | null;
  resolved_system_id?: string | null;
  resolved_system_name?: string | null;
  system_available?: boolean;
  requested_system_available?: boolean;
  system_match_type?: "exact" | "fallback" | "missing";
  system_fallback_used?: boolean;
  fallback_reason?: string | null;
  core_mechanic?: string | null;
  session_title?: string | null;
  scripted_turn_count: number;
  scripted_turns?: string[];
  tags: string[];
  focus_areas: string[];
  expected_signals: string[];
  comparison_metrics: string[];
  adversarial_goals: string[];
  starter_questions: string[];
  player_persona?: string;
  llm_player_brief?: string;
  ui_notes?: string;
}

export interface Message {
  id: string;
  session_id: string;
  role: "gm" | "player" | "system";
  content: string;
  timestamp: string;
  metadata: Record<string, unknown>;
  chat_mode?: "ic" | "ooc";
  character_id?: string | null;
  // G03 (CF-1 amendment) — mid-session strike/edit of logged entries.
  struck?: boolean;
  struck_at?: string | null;
  edited_at?: string | null;
}

/**
 * Result of POST /chat/{id}/rewind (UX-6 turn controls): how many messages
 * the last exchange removed, and the removed player message's text — the
 * string edit/regenerate re-fill the composer with.
 */
export interface RewindResult {
  removed: number;
  last_player_text: string | null;
}

/** One logged (or struck) recorder entry as the G03 correction routes see it. */
export interface SessionLogEntryInfo {
  id: string;
  session_id: string;
  role: string;
  content: string;
  timestamp: string;
  struck: boolean;
  struck_at: string | null;
  struck_reason: string | null;
  edited_at: string | null;
}

export interface SessionLogEntryPatchResponse {
  entry: SessionLogEntryInfo;
  insight: CaptureInsight | null;
  insight_skipped: boolean;
  proposal_ids: string[];
  proposal_errors: string[];
}

export interface SessionLogEntryStrikeResponse {
  entry: SessionLogEntryInfo;
  retracted_proposal_ids: string[];
  retract_errors: string[];
}

export interface SessionLogEntryRestoreResponse {
  entry: SessionLogEntryInfo;
  restored_proposal_ids: string[];
  restore_errors: string[];
}

export interface ChatSessionState {
  session: Session;
  message_count: number;
  latest_gm_message_id?: string | null;
  latest_gm_metadata: Record<string, unknown>;
  recent_phase_sequence: string[];
  recent_success_levels: string[];
  recent_npc_stances?: string[];
  pending_consequence?: Record<string, unknown>;
  last_consequence_choice?: string | null;
  latest_working_state?: Record<string, unknown>;
  latest_scene_checkpoint?: Record<string, unknown>;
  latest_social_read?: Record<string, unknown>;
  latest_relationship_snapshot?: Record<string, unknown>;
}

export interface ModeConfig {
  id: string;
  label: string;
  tagline: string;
  description: string;
  capabilities: string[];
  color: "cyan" | "purple" | "emerald";
  icon: string;
}

export interface ActiveMode {
  mode_id: string;
  world_id: string | null;
  character_id: string | null;
  tone: string;
  context_depth: string;
}

// ─── World Snapshots (M-34 / DL-23) ──────────────────────────

export interface WorldSnapshot {
  snapshot_id: string;
  universe_id: string;
  name: string;
  description: string | null;
  entity_count: number;
  fact_count: number;
  relationship_count: number;
  axiom_count: number;
  created_at: string;
}

export interface SnapshotDiff {
  type: "added" | "removed" | "modified";
  entity_id: string;
  field?: string;
  old_value?: unknown;
  new_value?: unknown;
}

export interface SnapshotComparison {
  snapshot_a: string;
  snapshot_b: string;
  entities_added: number;
  entities_removed: number;
  entities_modified: number;
  facts_added: number;
  facts_removed: number;
  facts_modified: number;
  diff: SnapshotDiff[];
}

export type SourceStatus = "pending" | "processing" | "indexed" | "error";
export type SourceType = "pdf" | "txt" | "epub" | "url" | "manual";

export interface Source {
  id: string;
  title: string;
  filename: string;
  source_type: SourceType;
  status: SourceStatus;
  size_bytes: number;
  page_count: number | null;
  entity_count: number;
  relation_count: number;
  canon_level: string;
  error_message: string | null;
  uploaded_at: string;
  indexed_at: string | null;
  tags: string[];
  metadata: Record<string, unknown>;
}

export interface IngestJobLastError {
  category: string;
  message: string;
  failed_at: string;
  detail?: string | null;
}

export interface IngestJobFailedSection {
  section_path: string;
  stage: string;
  reason: string;
}

export interface IngestJobDecomposition {
  sentences_total: number;
  sentences_done: number;
  sentences_quarantined: number;
  claims_kept: number;
  claims_held_back: number;
  claims_for_review?: number;
  pause_reason: string | null;
}

/** A claim book review couldn't settle, waiting for a person (I-17). */
export interface HeldClaim {
  claim_id: string;
  kind: string;
  statement: string;
  original_statement: string;
  name: string | null;
  reason: string;
  page: number;
  sources: { id: string; text: string; page: number }[];
  conflicts: { claim_id: string; statement: string }[];
  decision: { claim_id: string; accepted: boolean; statement: string; decided_at: string } | null;
}

export interface IngestJob {
  id: string;
  universe_id?: string;
  source_id: string;
  source_title: string;
  job_type: string;
  status: string;
  progress: number;
  current_stage: string | null;
  stages_completed: string[];
  processing_checklist: string[];
  activity_log: string[];
  warnings: string[];
  errors: string[];
  snippet_count: number;
  entities_extracted: number;
  axioms_extracted: number;
  proposals_generated: number;
  total_batches?: number;
  succeeded_batches?: number;
  failed_batches?: number;
  retried_batches?: number;
  total_attempts?: number;
  failed_sections?: IngestJobFailedSection[];
  decomposition?: IngestJobDecomposition | null;
  current_provider?: string | null;
  current_model?: string | null;
  last_error?: IngestJobLastError | null;
  next_retry_at?: string | null;
  partial?: boolean;
  kill_reason?: string | null;
  started_at: string | null;
  completed_at: string | null;
  duration_seconds: number | null;
  error: string | null;
  pack_id: string | null;
}

// ─── Ingestion Jobs Health (F1-2) ────────────────────────────

/**
 * GET /api/jobs/health payload.
 *
 * NOTE: StatusCounts only exposes 7 of the 13 IngestionStatus values —
 * `indexing`, `analyzing`, `failed_non_retryable`, `backing_off`,
 * `cancelled` and `killed` are dropped server-side. Absence here does NOT
 * mean zero; derive active/failed/stale sets from the full /ingest/jobs
 * list, never from these counts alone.
 */
export interface JobsHealthStatusCounts {
  pending: number;
  running: number;
  failed: number;
  completed: number;
  partial: number;
  flagged_duplicate: number;
  blocked_provider: number;
}

export interface JobsWatchdogHealth {
  enabled: boolean;
  is_running: boolean;
  last_scanned: number;
  last_failed: number;
  last_skipped: number;
}

export interface StaleJobRef {
  job_id: string;
  source_title: string;
  last_progress_at: string | null;
  stale_for_min: number;
}

export interface JobsHealthResponse {
  watchdog: JobsWatchdogHealth;
  counts: JobsHealthStatusCounts;
  stale: StaleJobRef[];
  generated_at: string;
}

export interface LLMTaskAttempt {
  id?: string;
  job_id?: string | null;
  source_id?: string | null;
  stage: string;
  batch_id?: string | null;
  provider_id?: string | null;
  model?: string | null;
  role?: string | null;
  attempt_no: number;
  max_attempts: number;
  status: string;
  retryable: boolean;
  error_class?: string | null;
  error_message?: string | null;
  backoff_ms?: number | null;
  started_at?: string | null;
  ended_at?: string | null;
  request_id?: string | null;
  prompt_hash?: string | null;
  input_size?: number | null;
  output_size?: number | null;
  metadata?: Record<string, unknown>;
}

export type LLMProvider =
  | "anthropic"
  | "openai"
  | "github_models"
  | "google_ai_studio"
  | "ollama"
  | "groq"
  | "openrouter"
  | "z_ai"
  | "minimax"
  | "custom";

export interface LLMConnection {
  id: string;
  name: string;
  provider: LLMProvider;
  model: string;
  api_key_masked: string | null;
  base_url: string | null;
  status: "connected" | "error" | "unconfigured";
  latency_ms: number | null;
  is_default: boolean;
  role: "light" | "standard" | "heavy" | "embedding" | "image" | "transcription";
  /** Chat models: the embedding provider registered for this model; null = the default one. */
  embedding_provider_id?: string | null;
  /** Embedding models: measured vector length. */
  embedding_dimension?: number | null;
  /** Default chat models that are not in use: the "name (model)" answering instead. */
  replaced_by?: string | null;
}

export interface NodeAssignment {
  node_name: string;
  provider_id: string;
  param_overrides: Record<string, number | string | null>;
  notes: string | null;
  // joined from llm_providers:
  provider_name: string | null;
  model: string | null;
  provider: LLMProvider | null;
}

export interface TestResult {
  ok: boolean;
  latency_ms: number | null;
  model_response: string | null;
  error: string | null;
}

export type DBType =
  | "neo4j"
  | "mongodb"
  | "qdrant"
  | "minio";

export interface DatabaseStatus {
  name: string;
  db_type: DBType;
  url: string;
  status: "online" | "offline" | "degraded";
  latency_ms: number | null;
  version: string | null;
  stats: Record<string, string | number>;
  error: string | null;
}

export interface NPC {
  id: string;
  name: string;
  entity_type: string;
  universe_id: string | null;
  universe_name: string | null;
  description: string | null;
  state_tags: string[];
  properties: Record<string, unknown>;
  memory_count: number;
  canon_level: string;
  is_archetype: boolean;
}

export interface NPCMemory {
  id: string;
  content: string;
  timestamp: string;
  importance: number;
  memory_type: string;
}

export interface NPCDetail extends NPC {
  memories: NPCMemory[];
  stats: Record<string, unknown>;
  relationships: Array<Record<string, unknown>>;
  facts: Array<{ id: string; statement: string; fact_type: string; confidence: number }>;
}

export interface CoreMechanicInfo {
  mechanic_type: string;
  formula: string | null;
  success_type: string | null;
  target_number: number | null;
  description: string | null;
}

export interface AttributeInfo {
  name: string;
  abbreviation: string | null;
  min_value: number | null;
  max_value: number | null;
  description: string | null;
}

export interface SkillInfo {
  name: string;
  linked_attribute: string | null;
  description: string | null;
  untrained_allowed: boolean;
}

export interface ResourceInfo {
  name: string;
  abbreviation: string | null;
  max_value: number | null;
  recovers_on: string | null;
  depleted_effect: string | null;
}

export interface RuleInfo {
  name: string;
  rule_type: string;
  description: string | null;
  formula: string | null;
  examples: string[];
  exceptions: string[];
}

export interface RPGSystem {
  id: string;
  name: string;
  description: string | null;
  version: string | null;
  core_mechanic: CoreMechanicInfo | null;
  attributes: AttributeInfo[];
  skills: SkillInfo[];
  resources: ResourceInfo[];
  rules: RuleInfo[];
  is_builtin: boolean;
  /** In the pool every user can read, put there by an admin. */
  is_public: boolean;
  is_mine: boolean;
  source_document_id: string | null;
  character_count: number;
  session_count: number;
  needs_review: boolean;
  degenerate_reason: string | null;
}

export interface Character {
  id: string;
  name: string;
  system_id: string | null;
  system_name: string | null;
  universe_id: string | null;
  description: string | null;
  attributes: Record<string, unknown>;
  state_tags: string[];
  canon_level: string;
}

/** Standalone character (Roleplay UI) — stored in MongoDB, optionally linked to a Neo4j entity. */
export interface StandaloneCharacter {
  id: string;
  name: string;
  description: string;
  avatar_url: string | null;
  personality: string;
  gm_notes: string;
  first_message: string;
  is_ooc_persona: boolean;
  // G-6 — the portable-template fields. A persona carries the same voice and
  // backstory the templates do, so one editor serves both.
  voice?: string;
  backstory_beats?: string[];
  entity_id: string | null;
  // Character Versions: per-universe incarnations. Always present (defaults
  // to [] for legacy docs); see character_storage.add_version.
  default_universe_id: string | null;
  versions: CharacterVersion[];
  memory_count: number;
  created_at: string;
  updated_at: string;
}

/**
 * A portable character template (G-6 / P&F §6).
 *
 * Deliberately carries no stats, skills or world binding: a template says who
 * a character *is*; the world they play in supplies the mechanics.
 */
export interface CharacterTemplate {
  template_id: string;
  name: string;
  concept: string;
  personality: string;
  backstory_beats: string[];
  voice: string;
  portrait_url: string | null;
  first_message: string;
  gm_notes: string;
  usage_count: number;
  created_at?: string | null;
  updated_at?: string | null;
}

export interface CharacterTemplateCreate {
  name: string;
  concept?: string;
  personality?: string;
  backstory_beats?: string[];
  voice?: string;
  portrait_url?: string | null;
  first_message?: string;
  gm_notes?: string;
}

export interface CharacterTemplateListResponse {
  templates: CharacterTemplate[];
  total: number;
  limit: number;
  offset: number;
}

export interface PaginatedNPCs {
  items: NPC[];
  total: number;
  limit: number;
  offset: number;
}

// ─── Conversatory (MONITOR-backed chat with a roster character) ───

export interface CharacterExpandResult {
  character_id: string;
  entity_id: string;
  universe_id: string;
}

export interface CharacterCardDraft {
  name: string;
  description: string;
  personality: string;
  first_message: string;
  gm_notes: string;
}

export interface ConversationStart {
  conversation_id: string;
  character_id: string;
  entity_id: string;
  universe_id?: string;
  version_id?: string;
  opening: string;
}

/**
 * One Character Version (per-universe incarnation) of a roster character.
 * Memories, emotional state, and relationship deltas are scoped to the
 * (character, universe_id) pair — see character_versions_api.test.ts.
 */
export interface CharacterVersion {
  version_id: string;
  universe_id: string;
  entity_id: string;
  npc_profile_id: string | null;
  created_at: string;
  last_chatted_at: string | null;
}

export interface CharacterReply {
  text: string;
  emotional_state: string | null;
  relationship_snapshot: Record<string, unknown>;
}

export interface CharacterConversation {
  conversation_id: string | null;
  status: string | null;
  turn_count: number;
  created_at: string;
  updated_at: string;
}

// ─── Source / World profiles ─────────────────────────────────

export interface ProfileEvidenceRef {
  ref: string;
  section_path: string | null;
  page_hint: string | null;
  note: string | null;
}

export interface SourceProfile {
  profile_type: string;
  source_kind: string | null;
  world_kind: string | null;
  system_name: string | null;
  edition: string | null;
  family: string | null;
  genre_tone: string[];
  narrative_frame: string[];
  lore_domains: string[];
  taxonomy_containers: string[];
  institution_model: string[];
  relationship_patterns: string[];
  term_lexicon: Record<string, string[]>;
  aliases: Record<string, string[]>;
  canon_signal_terms: string[];
  important_named_sets: string[];
  coverage_summary: string | null;
  known_open_questions: string[];
  confidence_by_field: Record<string, number>;
  evidence_refs: ProfileEvidenceRef[];
  profile_version: string | null;
  prompt_version: string | null;
  model_used: string | null;
}

// ─── Knowledge Pack extracted item types ─────────────────────

export interface ExtractedAxiom {
  statement: string;
  domain: string;
  confidence: number;
  source_ref: string | null;
  tags: string[];
}

export interface ExtractedEntity {
  name: string;
  entity_type: "character" | "faction" | "location" | "object" | "concept" | "organization";
  sub_type?: string | null;
  description: string;
  properties: Record<string, unknown>;
  entity_roles?: string[];
  is_container?: boolean;
  parent_entity_name?: string | null;
  source_ref: string | null;
  confidence: number;
  tags: string[];
}

export interface ExtractedRelationship {
  from_entity: string;
  rel_type: string;
  to_entity: string;
  description: string;
  confidence: number;
  source_ref: string | null;
}

export interface ExtractedLoreFact {
  statement: string;
  fact_type: string;
  entity_names: string[];
  source_ref: string | null;
  confidence: number;
  tags: string[];
}

export interface ChunkSummaryArtifact {
  chunk_id: string;
  chunk_index: number;
  source_ref: string | null;
  summary: string;
  confidence: number;
  tags: string[];
}

export interface SectionSummaryArtifact {
  section_key: string;
  heading_path: string[];
  chunk_ids: string[];
  summary: string;
  confidence: number;
  semantic_category: string | null;
}

export interface SourceMindscapeArtifact {
  source_name: string;
  summary: string;
  themes: string[];
  taxonomy_hints: string[];
  system_name: string | null;
  confidence: number;
}

export interface KnowledgePack {
  id: string;
  name: string;
  description: string | null;
  pack_type: string;
  status: "draft" | "pending" | "ready" | "review_pending" | "applied" | "archived" | "error" | "canonizing";
  system_name: string | null;
  game_system_id: string | null;
  game_system: Record<string, unknown> | null;
  game_system_data: Record<string, unknown> | null;
  source_profile_data: SourceProfile | null;
  chunk_summaries: ChunkSummaryArtifact[];
  section_summaries: SectionSummaryArtifact[];
  source_mindscape: SourceMindscapeArtifact | null;
  tags: string[];
  axiom_count: number;
  entity_count: number;
  lore_fact_count: number;
  axioms: ExtractedAxiom[];
  entity_archetypes: ExtractedEntity[];
  lore_facts: ExtractedLoreFact[];
  entity_relationships: ExtractedRelationship[];
  created_at: string;
  updated_at: string | null;
  applied_to: string[];
  parent_pack_ids: string[];
  source_document_ids: string[];
}

export interface PackConflict {
  item_type: "entity" | "axiom" | "lore" | "game_system";
  item_name: string;
  pack_value: unknown;
  world_value: unknown;
  resolution: "pack_wins" | "world_wins" | "llm_merged" | "human_picked" | null;
  resolved_value: unknown | null;
  llm_suggestion: string | null;
  resolved_by: "user" | "llm" | "auto" | null;
  auto_committed: boolean;
}

// ─── Proposal Review (I-4) ──────────────────────────────────

export interface ProposalItem {
  proposal_id: string;
  change_type: "fact" | "entity" | "relationship" | "mechanic" | "state_change" | "event";
  content: Record<string, unknown>;
  confidence: number;
  authority: string;
  proposer: string;
  status: "pending" | "accepted" | "rejected";
  evidence: Array<{ type: string; ref_id: string }>;
  created_at: string | null;
  /** Extraction subtype + lineage (by-ingest surface, F1-4). */
  proposal_type?: string | null;
  source?: string | null;
  /** CF-8 review disposition. Deferred proposals remain pending. */
  deferred?: boolean;
  defer_reason?: string | null;
  edit_reason?: string | null;
  decision_metadata?: {
    decided_by: string;
    decided_at: string;
    reason: string;
  } | null;
  /** G-9 Phase 2 — advisory review flag set by CanonKeeper's transition rules. */
  needs_review?: boolean;
  review_reason?: string | null;
  review_source?: string | null;
  review_flags?: Array<{ kind: string; explanation?: string }>;
}

// ─── CanonKeeper Review (CF-8) ────────────────────────────────

export interface SceneReview {
  /** Null for the story-level lane: proposals with no scene attribution. */
  scene_id: string | null;
  summary?: string | null;
  participants?: string[];
  locations?: string[];
  pending: ProposalItem[];
  deferred?: ProposalItem[];
  accepted: ProposalItem[];
  rejected: ProposalItem[];
  by_change_type: Record<string, number>;
}

export interface CanonQueue {
  story_id: string;
  scenes: SceneReview[];
  total_pending: number;
  total_deferred?: number;
}

/** Per-ingestion-job review payload (F1-4 by-ingest scope). */
export interface IngestJobReview {
  ingestion_job_id: string;
  pending: ProposalItem[];
  accepted: ProposalItem[];
  rejected: ProposalItem[];
  by_change_type: Record<string, number>;
}

export interface VerdictItem {
  proposal_id: string;
  decision: "accepted" | "rejected";
  reason: string;
}

export interface BatchVerdictResult {
  proposal_id: string;
  status: string;
  decision_metadata: {
    decided_by: string;
    decided_at: string;
    reason: string;
  };
}

export interface BatchVerdictError {
  proposal_id: string;
  error: string;
}

/** Batch verdicts report per-item failures instead of aborting (F2-3). */
export interface BatchVerdictResponse {
  results: BatchVerdictResult[];
  errors: BatchVerdictError[];
}

// ─── Bulk verdicts by filter (F2-3c) ─────────────────────────

/** Server-side "select all matching active filters" request. */
export interface VerdictByFilterRequest {
  decided_by?: string;
  decision: "accepted" | "rejected";
  reason: string;
  story_id?: string | null;
  scene_id?: string | null;
  source?: string | null;
  status?: string | null;
  change_type?: string | null;
  /** G-9 Phase 2 — restrict the bulk set to flagged / unflagged proposals. */
  needs_review?: boolean | null;
  confidence_min?: number | null;
  confidence_max?: number | null;
  created_after?: string | null;
  created_before?: string | null;
  search?: string | null;
  dry_run: boolean;
  preview_token?: string | null;
}

/**
 * Dry-run: only affected_count + preview_token are meaningful.
 * Execute: results/errors carry the per-item partial-failure contract.
 */
export interface VerdictByFilterResponse {
  affected_count: number;
  preview_token: string | null;
  results: BatchVerdictResult[];
  errors: BatchVerdictError[];
}

// ─── Performance Monitoring ───────────────────────────────────

export interface PerformanceOverview {
  request_count: number;
  avg_latency_ms: number;
  error_rate: number;
  p50_ms: number;
  p95_ms: number;
  p99_ms: number;
  slow_query_count: number;
  active_alerts: number;
}

export interface SlowQuery {
  query_id: string;
  query_type: string;
  database: string;
  duration_ms: number;
  timestamp: string;
  query_summary: string;
}

export interface PerformanceAlert {
  alert_id: string;
  alert_type: string;
  severity: "info" | "warning" | "critical";
  message: string;
  timestamp: string;
  resolved: boolean;
  resolved_at: string | null;
}

export interface AlertConfig {
  enabled: boolean;
  latency_threshold_ms: number;
  error_rate_threshold: number;
  slow_query_threshold_ms: number;
  cooldown_seconds: number;
}

export interface PerformanceReport {
  overview: PerformanceOverview;
  slow_queries: SlowQuery[];
  recent_alerts: PerformanceAlert[];
  database_health: Array<{
    database: string;
    status: string;
    latency_ms: number;
    connection_count: number;
  }>;
}

export interface ProposalSummary {
  total: number;
  pending: number;
  accepted: number;
  rejected: number;
}

export interface PackApplySession {
  id: string;
  pack_id: string;
  target_universe_id: string;
  mode: "new_world" | "selective" | "full";
  auto_commit_llm: boolean;
  conflicts: PackConflict[];
  status: "pending" | "review" | "committed" | "abandoned";
  applied_at: string | null;
  items_written: number;
}

// ─── Multiverse / Universe ────────────────────────────────────

export interface Multiverse {
  id: string;
  name: string;
  description: string | null;
  tags: string[];
  system_name?: string | null;
  is_template?: boolean;
  knowledge_tree_type?: string | null;
  parent_multiverse_id?: string | null;
  universe_count: number;
  created_at: string;
}

export interface Universe {
  id: string;
  name: string;
  multiverse_id: string;
  genre: string | null;
  tone?: string | null;
  description: string | null;
  is_template?: boolean;
  default_game_system_id?: string | null;
  tags: string[];
  is_active: boolean;
  entity_count: number;
  session_count: number;
  story_count?: number;
  created_at: string;
}

// ─── World Graph (architect view) ────────────────────────────

export type GraphNodeKind =
  | "multiverse"
  | "universe"
  | "character"
  | "location"
  | "faction"
  | "concept"
  | "axiom"
  | "lore"
  | "rule"
  | "pack";

export interface GraphNodeData extends Record<string, unknown> {
  label: string;
  kind: GraphNodeKind;
  subtitle?: string;
  description?: string;
  tags?: string[];
}

/** A relationship edge between two entities (M-37). */
export interface EntityRelationship {
  relationship_id: string;
  from_entity_id: string;
  to_entity_id: string;
  rel_type: string;
  category: string;
  subcategory?: string | null;
  properties: Record<string, unknown>;
  tags: string[];
  created_at?: string | null;
}

/** A single canon entity as returned by the entities CRUD endpoints (M-36/M-38). */
export interface EntityDetail {
  id: string;
  universe_id: string;
  name: string;
  entity_type: string;
  description: string;
  properties: Record<string, unknown>;
  state_tags: string[];
  canon_level: string;
  confidence: number;
  authority: string;
  is_archetype: boolean;
}

// ─── Ontology CRUD (F2-2 — facts / axioms / events) ───────────

export type FactType = "state" | "relationship" | "attribute" | "occurrence";
export type FactStatus = "active" | "superseded" | "tombstoned";
export type CanonLevel =
  | "proposed"
  | "canon"
  | "rumor"
  | "character_belief"
  | "player_knowledge"
  | "retconned"
  | "superseded";
export type KnowledgeScope = "world" | "character" | "player" | "faction" | "rumor";
export type SimulationScope = "local" | "regional" | "global" | "cosmic";

/** Fact as returned by GET /entities/{universe_id}/facts (F2-2). */
export interface OntologyFact {
  id: string;
  universe_id: string;
  statement: string;
  fact_type: FactType;
  magnitude: number;
  scope: SimulationScope;
  time_ref: string | null;
  duration: number | null;
  canon_level: CanonLevel;
  knowledge_scope: KnowledgeScope;
  confidence: number;
  authority: string;
  status: FactStatus;
  created_at: string;
  replaces: string | null;
  properties: Record<string, unknown> | null;
  entity_ids: string[];
  source_ids: string[];
  snippet_ids: string[];
  scene_ids: string[];
}

/** Axiom as returned by GET /entities/{universe_id}/axioms (F2-2). */
export interface OntologyAxiom {
  id: string;
  universe_id: string;
  statement: string;
  domain: string;
  magnitude: number;
  scope: SimulationScope;
  canon_level: CanonLevel;
  confidence: number;
  authority: string;
  source_ref: string | null;
  tags: string[];
  properties: Record<string, unknown> | null;
  created_at: string;
  source_ids: string[];
}

/** Temporal event as returned by GET /entities/{universe_id}/events (F2-2). */
export interface OntologyEvent {
  id: string;
  universe_id: string;
  scene_id: string | null;
  title: string;
  description: string | null;
  start_time: string;
  end_time: string | null;
  magnitude: number;
  scope: SimulationScope;
  canon_level: CanonLevel;
  knowledge_scope: KnowledgeScope;
  confidence: number;
  authority: string;
  created_at: string;
  properties: Record<string, unknown> | null;
  entity_ids: string[];
  source_ids: string[];
  timeline_after: string[];
  timeline_before: string[];
  causes: string[];
}

// ─── NPC profile (F2-2 phase 5) ───────────────────────────────

export interface EmotionalTendency {
  emotion: string;
  baseline: number;
  volatility: number;
}

export interface CharacterPreference {
  category: string;
  item: string;
  valence: number;
  reason?: string | null;
}

export interface BehavioralTrigger {
  condition: string;
  reaction: string;
  intensity: number;
  is_hidden: boolean;
}

/** NPCProfile as returned by GET /entities/npcs/{id}/profile (F2-2). */
export interface NPCProfile {
  profile_id: string;
  entity_id: string;
  universe_id: string | null;
  traits: Record<string, number>;
  values: string[];
  fears: string[];
  desires: string[];
  speech_style: string | null;
  catchphrases: string[];
  mannerisms: string[];
  emotional_tendencies: EmotionalTendency[];
  preferences: CharacterPreference[];
  triggers: BehavioralTrigger[];
  secrets: string[];
  gm_notes: string | null;
  current_emotional_state: string | null;
  relationship_states: Record<string, Record<string, unknown>>;
  created_at: string;
  updated_at: string | null;
}

/** Writable subset of NPCProfile sent by the profile editor (PUT). */
export interface NPCProfileUpsert {
  traits?: Record<string, number>;
  values?: string[];
  fears?: string[];
  desires?: string[];
  speech_style?: string | null;
  catchphrases?: string[];
  mannerisms?: string[];
  emotional_tendencies?: EmotionalTendency[];
  preferences?: CharacterPreference[];
  triggers?: BehavioralTrigger[];
  secrets?: string[];
  gm_notes?: string | null;
  current_emotional_state?: string | null;
}

export interface GraphNode {
  id: string;
  type: "worldNode";
  position: { x: number; y: number };
  data: GraphNodeData;
}

export interface GraphEdge {
  id: string;
  source: string;
  target: string;
  type?: string;
  label?: string;
  style?: Record<string, unknown>;
}

export interface WorldGraph {
  nodes: GraphNode[];
  edges: GraphEdge[];
  error?: string;
  entity_types?: string[];
  rel_types?: string[];
}

export interface WorldGraphFilter {
  multiverse_id?: string;
  universe_id?: string;
  entity_types?: string[];
  related_to?: string;
}

// ─── Prompt modules (DSPy) ────────────────────────────────────

export interface PromptFieldInfo {
  name: string;
  desc: string;
}

export interface PromptModuleSummary {
  module_id: string;
  agent: string;
  label: string;
  description: string;
  predictor_type: "Predict" | "ChainOfThought";
  llm_node: string;
  llm_role: "light" | "standard" | "heavy" | "embedding";
  has_override: boolean;
}

export interface PromptModuleDetail extends PromptModuleSummary {
  default_instructions: string;
  current_instructions: string;
  input_fields: PromptFieldInfo[];
  output_fields: PromptFieldInfo[];
  override_updated_at: string | null;
}

export interface PromptTestResult {
  ok: boolean;
  outputs: Record<string, string>;
  raw_prompt: string | null;
  raw_response: string | null;
  latency_ms: number | null;
  error: string | null;
}

// ─── Binary Assets (I-6) ──────────────────────────────────────

export interface BinaryAsset {
  id: string;
  filename: string;
  content_type: string;
  size_bytes: number;
  object_key: string;
  asset_type: string;
  label: string;
  source_id: string | null;
  universe_id: string | null;
  presigned_url: string;
  created_at: string;
}

// ─── Stories (Phase 5) ────────────────────────────────────────

export interface StoryResponse {
  story_id: string;
  universe_id: string;
  arc_label: string;
  tension_score: number;
  scenes_completed: number;
  active_threads: string[];
  completed_threads: string[];
  next_scene_type?: string;
  created_at: string;
  updated_at: string;
}

export interface SceneSummary {
  id: string;
  story_id?: string;
  title?: string;
  purpose?: string;
  status: string;
  narrative_order?: number | null;
  summary: string;
  turn_count?: number;
  created_at: string;
  updated_at: string;
  completed_at?: string | null;
}

export interface StorySummary {
  id: string;
  universe_id: string;
  title: string;
  story_type: string;
  theme?: string | null;
  premise?: string | null;
  status: string;
  scene_count: number;
  created_at: string;
  completed_at?: string | null;
}

export interface SceneTurn {
  turn_id?: string | null;
  speaker?: string | null;
  entity_id?: string | null;
  text: string;
  timestamp?: string | null;
}

// CF-12 — campaign-level (story-arc) recap, persisted per story.
export type ArcRecapDetail = "short" | "standard" | "detailed";

export interface ArcRecap {
  story_id: string;
  universe_id: string | null;
  recap: string;
  detail: ArcRecapDetail;
  scene_count: number;
  scenes_watermark: string;
  last_scene_id: string | null;
  generated_at: string;
  persisted: boolean;
}

export interface StoryThread {
  id?: string | null;
  title: string;
  thread_type?: string | null;
  status: string;
  urgency?: string | null;
  priority?: string | null;
  gm_notes?: string;
  source: "graph" | "checkpoint";
}

// ─── Lorebook (Untracked Feature) ──────────────────────────────

export interface LorebookEntry {
  id: string;
  character_id: string;
  keywords: string[];
  secondary_keywords: string[];
  content: string;
  comment: string;
  priority: number;
  order: number;
  position: number;
  depth: number;
  is_active: boolean;
  constant: boolean;
  selective: boolean;
  selective_logic: number;
  probability: number;
  use_probability: boolean;
  case_sensitive: boolean | null;
  match_whole_words: boolean | null;
  tags: string[];
  scene_filter: string | null;
  group: string;
  group_override: boolean;
  sticky: number;
  cooldown: number;
  delay: number;
  exclude_recursion: boolean;
  prevent_recursion: boolean;
  vectorized: boolean;
  trigger_count: number;
  last_triggered: string | null;
  created_at: string;
}

export interface LorebookEntryCreate {
  keywords: string[];
  secondary_keywords?: string[];
  content: string;
  comment?: string;
  priority?: number;
  order?: number;
  position?: number;
  depth?: number;
  is_active?: boolean;
  constant?: boolean;
  selective?: boolean;
  selective_logic?: number;
  probability?: number;
  use_probability?: boolean;
  case_sensitive?: boolean | null;
  match_whole_words?: boolean | null;
  tags?: string[];
  scene_filter?: string | null;
  group?: string;
  group_override?: boolean;
  sticky?: number;
  cooldown?: number;
  delay?: number;
  exclude_recursion?: boolean;
  prevent_recursion?: boolean;
  vectorized?: boolean;
  auto_generate_keywords?: boolean;
  st_extensions?: Record<string, unknown>;
}

export interface LorebookScanConfig {
  scan_depth: number;
  token_budget: number;
  recursive_scanning: boolean;
  case_sensitive: boolean;
  match_whole_words: boolean;
  include_names: boolean;
}

export interface LorebookIngestRequest {
  source: string;
  content: string;
  chunk_size: number;
  character_id: string;
  auto_keywords: boolean;
  priority_hint: number;
  tags: string[];
}

// ─── GM Assistant Types (CF-4, CF-5, CF-6, CF-7) ─────────────

export interface PlotHook {
  hook_id?: string;
  thread_id?: string;
  title: string;
  description: string;
  urgency: "low" | "medium" | "high" | "critical";
  suggested_scene_type: string;
  connected_entities: string[];
  potential_outcomes?: string[];
  connected_threads?: string[];
}

export interface Contradiction {
  fact_a: string;
  fact_b: string;
  severity: "low" | "medium" | "high";
  explanation: string;
  suggestion: string;
  conflict_type?: string;
  scope?: string;
  fact_a_id?: string | null;
  fact_b_id?: string | null;
  event_a_id?: string | null;
  event_b_id?: string | null;
  suggested_resolutions?: string[];
}

export interface CaptureInsight {
  participants: string[];
  locations: string[];
  candidate_facts: string[];
  advances_thread: string;
  /** Pending CF-8 proposal IDs created from this entry's candidate facts. */
  proposal_ids?: string[];
  proposal_errors?: string[];
}

export interface PrepItem {
  item_id: string;
  category: string;
  description: string;
  status: "pending" | "ready" | "skipped";
  generated_content?: string | null;
}

// CF-13 (G06) — how fair the proposed encounter is for this party.
// Carries its own working, so the GM can see the arithmetic.
export interface EncounterDifficulty {
  label: string;
  rationale: string;
  threat: number;
  party_budget: number;
  ratio: number | null;
  basis: string;
  details: Record<string, unknown>;
}

export interface SessionPrep {
  recap: string;
  open_threads: string[];
  hooks: PlotHook[];
  npc_reminders: string[];
  world_state_changes: string[];
  checklist?: PrepItem[];
  encounter_difficulty?: EncounterDifficulty | null;
}

// P1.3 — guided end-of-session wrap-up digest (gm_assistant recordings).
export interface WrapUpCanonItem {
  proposal_id: string;
  change_type: string;
  status: string; // "accepted" | "rejected" | "pending"
  label: string;
}

export interface WrapUpDigest {
  recap: string;
  accepted: number;
  rejected: number;
  pending: number;
  canon_items: WrapUpCanonItem[];
  open_threads: string[];
  next_prep: SessionPrep | null;
}

export interface Handout {
  title: string;
  content: string;
  handout_type: "letter" | "map_note" | "prophecy" | "journal_entry" | "notice" | "rumor" | "campaign_summary";
  related_entities: string[];
  tone: "mysterious" | "urgent" | "warm" | "ominous" | "neutral";
  spoiler_level: "safe" | "partial" | "full";
}

// ─── Player-facing sharing (CF-14 / G07) ────────────────────

export type ShareArtifactType = "recap" | "handout";
export type ShareSpoilerLevel = "party" | "character";

export interface ShareArtifactSummary {
  id: string;
  artifact_type: ShareArtifactType;
  title: string;
  spoiler_level: ShareSpoilerLevel;
  updated_at: string;
}

export interface SharedArtifact extends ShareArtifactSummary {
  story_id: string;
  content: string;
  scope_character_id: string | null;
  published: boolean;
  created_at: string;
}

export interface ShareCharacter {
  id: string;
  name: string;
}

export interface PlayerShareView {
  story_id: string;
  character_id: string | null;
  artifacts: ShareArtifactSummary[];
  characters: ShareCharacter[];
}

export interface ShareLink {
  story_id: string;
  token: string;
  share_path: string;
  revoked: boolean;
}

export interface SharePublishResult {
  artifact_id: string;
  token: string;
  share_path: string;
  published: boolean;
}

// ─── Entity Template Types (M-31, CF-2) ─────────────────────

export interface VariableProperty {
  property_path: string;
  generation_type: "fixed" | "choice" | "range" | "pattern" | "table" | "llm";
  options: unknown[];
  range_min?: number | null;
  range_max?: number | null;
  pattern?: string | null;
  table_id?: string | null;
  llm_hint?: string | null;
}

export interface NamingPattern {
  type: "pattern" | "numbered" | "list" | "llm" | "user";
  pattern?: string | null;
  adjectives?: string[];
  nouns?: string[];
  name_list?: string[];
}

export interface StatGeneration {
  method: string;
  formulas: Record<string, string>;
  constraints: Record<string, unknown>;
  game_system_id?: string | null;
}

export interface DefaultPersonality {
  trait_pool: string[];
  fear_pool: string[];
  desire_pool: string[];
  speech_styles: string[];
  default_disposition?: string | null;
}

export interface EntityTemplate {
  template_id: string;
  universe_id: string;
  name: string;
  description: string;
  entity_type: string;
  base_properties: Record<string, unknown>;
  variable_properties: VariableProperty[];
  naming_pattern: NamingPattern;
  stat_generation: StatGeneration;
  default_state_tags: string[];
  default_detail_level: string;
  default_personality: DefaultPersonality | null;
  parent_template_id: string | null;
  usage_count: number;
  created_at: string;
  updated_at: string | null;
}

export interface EntityTemplateListResponse {
  templates: EntityTemplate[];
  total: number;
  limit: number;
  offset: number;
}

/** Resolved create-payload returned by POST /templates/{id}/instantiate (F3-2). */
export interface InstantiateTemplateResponse {
  template_id: string;
  universe_id: string;
  name: string;
  entity_type: string;
  description: string;
  properties: Record<string, unknown>;
  resolved_variables: Record<string, unknown>;
  llm_hints: Record<string, string>;
  state_tags: string[];
  detail_level: string;
  default_personality: DefaultPersonality | null;
  usage_count: number;
  scene_id: string | null;
  story_id: string | null;
}

// ─── Random Table Types (M-33, DL-21) ────────────────────────

export type RandomTableType =
  | "encounter" | "loot" | "name" | "trait" | "weather"
  | "rumor" | "npc" | "event" | "location" | "complication" | "custom";

export interface RandomTableEntry {
  min_roll: number;
  max_roll: number;
  weight: number | null;
  value: string;
  subtable_id: string | null;
  conditions: Record<string, unknown> | null;
}

export interface RandomTable {
  table_id: string;
  universe_id: string | null;
  name: string;
  description: string;
  table_type: RandomTableType;
  dice_formula: string;
  weighted: boolean;
  entries: RandomTableEntry[];
  source_id: string | null;
  game_system_id: string | null;
  created_at: string;
  updated_at: string | null;
}

export interface RandomTableListResponse {
  tables: RandomTable[];
  total: number;
  limit: number;
  offset: number;
}

export interface RollResult {
  roll: number;
  entry: RandomTableEntry;
  sub_results?: RollResult[];
}

// ─── Prompt Collections (Session Zero / char-creation curation) ──

export interface PromptEntry {
  entry_id: string;
  order: number;
  category: string;
  question_text: string;
  answer_options: string[];
  guidance: string | null;
  is_final: boolean;
}

export interface PromptCollection {
  collection_id: string;
  name: string;
  description: string | null;
  category: string;
  system_id: string | null;
  universe_id: string | null;
  tags: string[];
  entries: PromptEntry[];
  version: string | null;
  is_builtin: boolean;
  hand_authored: boolean;
  created_at: string;
  updated_at: string | null;
}

export interface PromptCollectionListResponse {
  collections: PromptCollection[];
  total: number;
  limit: number;
  offset: number;
}

export interface PromptCollectionVersion {
  version_id: string;
  collection_id: string;
  version: string;
  name: string;
  description: string | null;
  category: string;
  tags: string[];
  entries: PromptEntry[];
  note: string | null;
  published_at: string;
}

export interface PromptCollectionVersionListResponse {
  versions: PromptCollectionVersion[];
  total: number;
}


// ─── Semantic Search (Q-1..Q-5) ──────────────────────────────

export interface SearchResultItem {
  id: string;
  collection: string;
  score: number;
  payload: Record<string, unknown>;
  text: string | null;
  entity_type: string | null;
  universe_id: string | null;
  story_id: string | null;
}

export interface SemanticSearchResponse {
  query: string;
  collections_searched: string[];
  total_results: number;
  results: SearchResultItem[];
}

// ─── Tone system ─────────────────────────────────────────────

export interface ToneProfile {
  profile_id: string;
  name: string;
  description: string;
  instruction: string;
  trigger_tags: string[];
  category: string;
  language: string;
  pack_id: string | null;
  is_builtin: boolean;
  example_output: string | null;
  created_at: string;
  updated_at: string | null;
}

export interface ToneLibrary {
  library_id: string;
  name: string;
  description: string;
  tone_profile_ids: string[];
  pack_id: string | null;
  universe_id: string | null;
  priority: number;
  is_default: boolean;
  created_at: string;
  updated_at: string | null;
}

// ─── Tag registry (F3-4.3) ─────────────────────────────────────

export type TagCategory = "tone" | "theme" | "style" | "concept";

export interface TagDefinition {
  tag: string;
  category: TagCategory;
  synonyms: string[];
  description: string;
  example_tones: string[];
  pack_id: string | null;
  is_builtin: boolean;
  created_at: string;
  updated_at: string | null;
}

// ─── Change Log (Q-10 audit trail) ──────────────────────────────
export interface ChangeLogEntry {
  change_id: string;
  subject_type: string;
  subject_id: string;
  change_type: string;
  timestamp: string;
  field_path?: string | null;
  old_value?: unknown;
  new_value?: unknown;
  author: string;
  authority: string;
  evidence_type?: string | null;
  evidence_id?: string | null;
  reason?: string | null;
  transaction_id?: string | null;
}

export interface ChangeLogListResponse {
  entries: ChangeLogEntry[];
  total: number;
  limit: number;
  offset: number;
}


// ─── World Coverage (F2-1 — formal coverage model) ────────────
// Mirrors packages/data-layer/src/monitor_data/schemas/coverage.py.

export type CoverageStatus = "missing" | "thin" | "ok";

export interface CoverageGap {
  code: string;
  message: string;
}

export interface CoverageThresholds {
  min_axioms: number;
  min_entities: number;
  min_facts: number;
  thin_fact_count: number;
  conflict_magnitude: number;
  max_isolated_ratio: number;
  min_provenance_ratio: number;
  min_random_tables: number;
  require_mechanics: boolean;
  require_random_tables: boolean;
}

export interface DimensionCoverage {
  status: CoverageStatus;
  gaps: CoverageGap[];
}

export interface IdentityCoverage extends DimensionCoverage {
  has_name: boolean;
  has_genre: boolean;
  has_tone: boolean;
  has_narrative_frame: boolean;
  has_default_system: boolean;
  name: string | null;
  genre: string | null;
  tone: string | null;
  default_system_name: string | null;
}

export interface EntityTaxonomyCoverage extends DimensionCoverage {
  total: number;
  by_type: Record<string, number>;
  /** entity_type -> detail_level -> count */
  detail_histogram: Record<string, Record<string, number>>;
  stub_count: number;
}

export interface FactTaxonomyCoverage extends DimensionCoverage {
  total_active: number;
  by_type: Record<string, number>;
  with_entity_refs: number;
  with_provenance: number;
  current_conflict: number;
  historical_founding: number;
}

export interface AxiomCoverage extends DimensionCoverage {
  total: number;
  domains: string[];
}

export interface RelationshipCoverage extends DimensionCoverage {
  total_edges: number;
  by_category: Record<string, number>;
  isolated_entities: string[];
  factions_without_members: string[];
  npcs_without_affiliations: string[];
}

export interface MechanicsCoverage extends DimensionCoverage {
  applicable: boolean;
  has_linked_system: boolean;
  system_name: string | null;
  has_core_mechanic: boolean;
  success_method: string | null;
  attribute_count: number;
  skill_count: number;
  resolution_mechanic_count: number;
  has_combat_rules: boolean;
  has_social_rules: boolean;
  condition_count: number;
  has_advancement: boolean;
  has_character_creation: boolean;
}

export interface RandomTableCoverage extends DimensionCoverage {
  applicable: boolean;
  total: number;
  by_type: Record<string, number>;
  linked_to_universe: number;
  linked_to_system: number;
}

export interface ProvenanceCoverage extends DimensionCoverage {
  primitives_total: number;
  with_source_refs: number;
  with_evidence: number;
  avg_confidence: number | null;
  by_canon_level: Record<string, number>;
  pending_review: number;
  ingested_material: boolean;
}

export interface WorldCoverage {
  universe_id: string | null;
  computed_at: string;
  thresholds: CoverageThresholds;
  identity: IdentityCoverage;
  entity_taxonomy: EntityTaxonomyCoverage;
  fact_taxonomy: FactTaxonomyCoverage;
  axioms: AxiomCoverage;
  relationships: RelationshipCoverage;
  mechanics: MechanicsCoverage;
  random_tables: RandomTableCoverage;
  provenance: ProvenanceCoverage;
  floor_met: boolean;
  overall_status: CoverageStatus;
}

/** Priority gap derived by WorldArchitect, attached to GM message metadata. */
export interface ArchitectPriorityGap {
  area: string;
  priority: number;
  suggestion: string;
  example_prompt: string;
}

// ─── Generated image assets & visual identities (canon-anchored image gen) ──
// Mirrors packages/data-layer/src/monitor_data/schemas/generated_assets.py and
// visual_identity.py, plus the response models of the /api/image routers.
// Field names match the backend exactly — no frontend-only vocabulary.

export type AssetType = "portrait" | "scene" | "location" | "object";
export type ApprovalStatus = "pending" | "approved" | "rejected";
export type ReferenceStatus = "none" | "primary" | "supporting";
export type ModerationStatus = "provider_default" | "allowed" | "blocked";
export type TriggerSource = "user" | "loop_suggestion";

/** Persisted generated-asset record (GET /api/image/assets response shape). */
export interface GeneratedAsset {
  asset_id: string;
  asset_type: AssetType;
  minio_key: string;
  content_type: string;
  byte_size: number;
  character_id: string | null;
  entity_id: string | null;
  universe_id: string | null;
  story_id: string | null;
  scene_id: string | null;
  conversation_id: string | null;
  source_message_ids: string[];
  visual_identity_id: string | null;
  visual_identity_version: number | null;
  canon_fact_ids: string[];
  prompt: string;
  negative_prompt: string | null;
  prompt_warnings: string[];
  reference_asset_ids: string[];
  provider_id: string;
  provider_model: string;
  provider_capabilities: Record<string, unknown>;
  trigger: TriggerSource;
  moderation_status: ModerationStatus;
  approval_status: ApprovalStatus;
  reference_status: ReferenceStatus;
  approved_by: string | null;
  approved_at: string | null;
  /** Provider-reported USD cost; the backend serializes Decimal. */
  estimated_cost_usd: string | number | null;
  created_at: string;
  updated_at: string;
}

/** Query filters for GET /api/image/assets (all exact matches). */
export interface GeneratedAssetListFilter {
  character_id?: string;
  entity_id?: string;
  universe_id?: string;
  story_id?: string;
  scene_id?: string;
  conversation_id?: string;
  asset_type?: AssetType;
  approval_status?: ApprovalStatus;
  reference_status?: ReferenceStatus;
  trigger?: TriggerSource;
  include_rejected?: boolean;
  limit?: number;
  offset?: number;
}

/** POST /api/image/assets/{id}/approve body (all optional server-side). */
export interface AssetApprovalRequest {
  approved_by?: string;
  use_as_avatar?: boolean;
  reference_status?: ReferenceStatus;
}

/** POST /api/image/assets/{id}/reject body (all optional server-side). */
export interface AssetRejectRequest {
  rejected_by?: string;
}

/** POST /api/image/portrait response. */
export interface PortraitResponse {
  avatar_url: string;
  key: string;
  asset_id: string;
  approval_status: ApprovalStatus;
  prompt_warnings: string[];
}

/** POST /api/image/scene response. */
export interface SceneResponse {
  image_url: string;
  key: string;
  asset_id: string;
  approval_status: ApprovalStatus;
  prompt_warnings: string[];
}

/** Image-generation policy / budget settings (Task 10). Mirrors
 *  packages/data-layer/src/monitor_data/schemas/image_settings.py.
 *
 *  `image_moderation_mode` selects the policy applied before the
 *  provider is invoked. `provider_default` is a pass-through; the
 *  provider's own safety filter still applies. `lines_and_veils`
 *  blocks prompts that directly violate an active campaign's
 *  agreements — MONITOR cannot override provider-level moderation.
 *
 *  All numeric caps are 0..max; 0 disables the scope.
 */
export type ImageModerationMode = "provider_default" | "lines_and_veils";

export interface ImageGenerationSettings {
  image_moderation_mode: ImageModerationMode;
  image_max_per_scene: number;
  image_max_per_conversation: number;
  image_max_per_actor_hour: number;
  image_suggestions_enabled: boolean;
}

export type VisualIdentitySource = "manual" | "card_import" | "canon" | "ai_extracted";
export type VisualIdentityStatus = "draft" | "approved" | "superseded";

/** Persisted VisualIdentity record (GET /api/image/visual-identities* shape). */
export interface VisualIdentity {
  identity_id: string;
  character_id: string | null;
  entity_id: string | null;
  universe_id: string | null;
  version: number;
  description: string;
  species_or_type: string | null;
  apparent_age: string | null;
  build: string | null;
  hair: string | null;
  eyes: string | null;
  skin_or_surface: string | null;
  signature_attire: string | null;
  distinguishing_features: string[];
  palette: string[];
  style_hint: string | null;
  source: VisualIdentitySource;
  approved_reference_asset_ids: string[];
  status: VisualIdentityStatus;
  decision_proposal_id: string | null;
  created_at: string;
  updated_at: string;
}

/**
 * PUT /api/image/visual-identities/current body. ``identity_id`` +
 * ``expected_version`` are optimistic-lock metadata (409 on mismatch).
 * When the identity has an entity anchor the backend stages a CanonKeeper
 * proposal; card-default identities save directly.
 */
export interface VisualIdentityUpdate {
  identity_id: string;
  expected_version: number;
  description?: string | null;
  species_or_type?: string | null;
  apparent_age?: string | null;
  build?: string | null;
  hair?: string | null;
  eyes?: string | null;
  skin_or_surface?: string | null;
  signature_attire?: string | null;
  distinguishing_features?: string[] | null;
  palette?: string[] | null;
  style_hint?: string | null;
  source?: VisualIdentitySource | null;
  approved_reference_asset_ids?: string[] | null;
  status?: VisualIdentityStatus | null;
}

// ─── Marketplace (MP-10 / MP-11) ─────────────────────────────

export type ListingKind = "world" | "character" | "character_template";
export type ListingStatus = "published" | "unlisted" | "removed";

export interface MarketplaceListing {
  listing_id: string;
  kind: ListingKind;
  title: string;
  summary: string;
  tags: string[];
  status: ListingStatus;
  publisher_name: string;
  contains_ingested: boolean;
  import_count: number;
  created_at: string | null;
  updated_at: string | null;
  is_mine: boolean;
  /** World listings only: entities, facts, axioms, relationships. */
  counts: Record<string, number> | null;
}

export interface MarketplaceListingDetail extends MarketplaceListing {
  payload: Record<string, unknown>;
}

export interface MarketplaceListingPage {
  listings: MarketplaceListing[];
  total: number;
  limit: number;
  offset: number;
}

export interface MarketplacePublishRequest {
  kind: ListingKind;
  source: string;
  title?: string;
  summary?: string;
  tags?: string[];
  attest?: boolean;
}

export interface MarketplaceImportResult {
  kind: ListingKind;
  created_id: string;
  name: string;
  counts: Record<string, number> | null;
  error_count: number;
}

/** M-36: whether the world is still moving after the last scene. */
export interface WorldStatus {
  status: "advancing" | "ready" | "failed";
  phase?: string | null;
  scene_id?: string | null;
  error?: string | null;
}
