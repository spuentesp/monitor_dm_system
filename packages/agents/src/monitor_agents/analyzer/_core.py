"""
Analyzer Agent — extracts structured knowledge from ingested source text.

LAYER: 2 (agents)
IMPORTS FROM: monitor_data (Layer 1), monitor_agents.prompts

The Analyzer sits between the Indexer and the CanonKeeper in the ingestion
pipeline:

    Indexer → text chunks in Qdrant
    Analyzer → KnowledgePack (MongoDB, status=ready)
                ProposedChanges (ready for CanonKeeper review)
    CanonKeeper → evaluates proposals → Neo4j nodes

Pipeline for a single source:
  1. Receive job_id + source metadata
  2. Run thematic Qdrant queries to retrieve representative chunks
  3. For each extraction category, call a DSPy reasoning module
  4. Parse structured output → typed lists (axioms, entities, lore, rules)
  5. Optionally detect & extract game system definition
  6. Write ProposedChanges for each extracted item (if universe_id provided)
  7. Create KnowledgePack (status=ready) with all extracted content
  8. Update IngestionJob progress throughout

Extraction categories:
  AXIOM           — Ontological world truths: "Magic exists", "Gods are real"
  ENTITY_ARCHETYPE — Type/template: "Wizard", "Dragon", "The Thieves' Guild"
  LORE_FACT       — Specific canon fact: "The Sundering happened 1000 years ago"
  GAME_RULE       — Mechanical procedure: "Spell slots", "AC = 10 + DEX mod"

Authority:
  - Qdrant: read-only (search for chunks)
  - MongoDB: read/write (IngestionJob progress, KnowledgePack, ProposedChanges)
  - Neo4j: NO access — all writes go through CanonKeeper via ProposedChanges
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import UUID

from monitor_data.db.qdrant import get_qdrant_client
from monitor_data.schemas.agendas import ExtractedAgenda
from monitor_data.schemas.base import IngestionStatus
from monitor_data.schemas.book_graph import BookRecordType
from monitor_data.schemas.game_systems import CreationLogicStep
from monitor_data.schemas.ingestion_jobs import IngestionJobUpdate, IngestionStage
from monitor_data.schemas.knowledge_packs import (  # type: ignore[attr-defined]
    ApplyKnowledgePackRequest,
    EmbeddedGameSystem,
    EmbeddedSourceProfile,
    ExtractedAxiom,
    ExtractedCharacterProfile,
    ExtractedEntityArchetype,
    ExtractedGenerationTemplate,
    ExtractedLoreFact,
    ExtractedPlotThread,
    ExtractedRandomTable,
    ExtractedRelationship,
    ExtractedToneProfile,
    ExtractedTopology,
    KnowledgePackCreate,
    KnowledgePackStatus,
    KnowledgePackType,
    KnowledgePackUpdate,
    SectionSummaryArtifact,
    SourceMindscapeArtifact,
)
from monitor_data.schemas.llm_config import ModelRole
from monitor_data.tools.mongodb_tools import (
    mongodb_apply_knowledge_pack,
    mongodb_create_knowledge_pack,
    mongodb_document_owner,
    mongodb_update_ingestion_job,
    mongodb_update_knowledge_pack,
)
from monitor_data.tools.mongodb_tools.book_decomposition import mongodb_list_book_records
from qdrant_client.http.models import SearchRequest
from qdrant_client.models import FieldCondition, Filter, MatchAny, MatchText, MatchValue

from monitor_agents.analyzer._batching import plan_word_batches, run_covered_batch
from monitor_agents.analyzer._cancel import AnalysisCancelledError, job_is_cancelled
from monitor_agents.analyzer._sampling import log_sample, scroll_all, select_spread
from monitor_agents.analyzer._settings import batch_sections, batch_words, summary_batch
from monitor_agents.analyzer._store import (
    AnalyzerBatchStore,
    ResponseDiskCache,
    prediction_from_jsonable,
    prediction_to_jsonable,
    prompt_key,
)
from monitor_agents.analyzer._constants import (
    CATEGORIES_AXIOMS as _CATEGORIES_AXIOMS,
)
from monitor_agents.analyzer._constants import (
    CATEGORIES_CHARACTER_PROFILES as _CATEGORIES_CHARACTER_PROFILES,
)
from monitor_agents.analyzer._constants import (
    CATEGORIES_CHARACTER_SHEET as _CATEGORIES_CHARACTER_SHEET,
)
from monitor_agents.analyzer._constants import (
    CATEGORIES_ENTITIES as _CATEGORIES_ENTITIES,
)
from monitor_agents.analyzer._constants import (
    CATEGORIES_GAME_DETECTION as _CATEGORIES_GAME_DETECTION,
)
from monitor_agents.analyzer._constants import (
    CATEGORIES_GENERATION_TEMPLATES as _CATEGORIES_GENERATION_TEMPLATES,
)
from monitor_agents.analyzer._constants import (
    CATEGORIES_LORE as _CATEGORIES_LORE,
)
from monitor_agents.analyzer._constants import (
    CATEGORIES_NPC as _CATEGORIES_NPC,
)
from monitor_agents.analyzer._constants import (
    CATEGORIES_RULES as _CATEGORIES_RULES,
)
from monitor_agents.analyzer._constants import (
    CATEGORIES_TABLES as _CATEGORIES_TABLES,
)
from monitor_agents.analyzer._constants import (
    CATEGORIES_TONE as _CATEGORIES_TONE,
)
from monitor_agents.analyzer._constants import (
    CLASSIFIER_BATCH_SIZE as _CLASSIFIER_BATCH_SIZE,
)
from monitor_agents.analyzer._constants import (
    DETECTION_SAMPLE_SIZE as _DETECTION_SAMPLE_SIZE,
)
from monitor_agents.analyzer._constants import (
    EXTRACTION_CONCURRENCY as _EXTRACTION_CONCURRENCY,
)
from monitor_agents.analyzer._constants import (
    FALLBACK_QUERIES_AXIOMS as _FALLBACK_QUERIES_AXIOMS,
)
from monitor_agents.analyzer._constants import (
    FALLBACK_QUERIES_CHARACTER_PROFILES as _FALLBACK_QUERIES_CHARACTER_PROFILES,
)
from monitor_agents.analyzer._constants import (
    FALLBACK_QUERIES_ENTITIES as _FALLBACK_QUERIES_ENTITIES,
)
from monitor_agents.analyzer._constants import (
    FALLBACK_QUERIES_GAME as _FALLBACK_QUERIES_GAME,
)
from monitor_agents.analyzer._constants import (
    FALLBACK_QUERIES_GENERATION_TEMPLATES as _FALLBACK_QUERIES_GENERATION_TEMPLATES,
)
from monitor_agents.analyzer._constants import (
    FALLBACK_QUERIES_LORE as _FALLBACK_QUERIES_LORE,
)
from monitor_agents.analyzer._constants import (
    FALLBACK_QUERIES_NPC as _FALLBACK_QUERIES_NPC,
)
from monitor_agents.analyzer._constants import (
    FALLBACK_QUERIES_TABLES as _FALLBACK_QUERIES_TABLES,
)
from monitor_agents.analyzer._constants import (
    FALLBACK_QUERIES_TONE as _FALLBACK_QUERIES_TONE,
)
from monitor_agents.analyzer._constants import (
    MAX_CATEGORY_CHUNKS as _MAX_CATEGORY_CHUNKS,
)
from monitor_agents.analyzer._constants import (
    MAX_REFERENCE_SECTIONS as _MAX_REFERENCE_SECTIONS,
)
from monitor_agents.analyzer._constants import (
    MAX_SECTION_WORDS as _MAX_SECTION_WORDS,
)
from monitor_agents.analyzer._constants import (
    MAX_SECTIONS_PER_LAYER as _MAX_SECTIONS_PER_LAYER,
)
from monitor_agents.analyzer._constants import (
    SYSTEM_SCHEMA_SECTION_LIMIT as _SYSTEM_SCHEMA_SECTION_LIMIT_FROM_CONSTANTS,
)
from monitor_agents.analyzer._enrichment import enrich_entities_from_evidence
from monitor_agents.analyzer._game_system_persistence import save_game_system
from monitor_agents.analyzer._mindscape_projection import project_mindscape_to_qdrant
from monitor_agents.analyzer._models import AnalysisRunResult, LLMExecutionSummary
from monitor_agents.base import BaseAgent
from monitor_agents.dspy_runtime import describe_dspy_target
from monitor_agents.lenient_parsing import recover_parse_failure
from monitor_agents.llm_errors import LLMErrorClass, classify_llm_error
from monitor_agents.llm_execution import (
    LLMAttemptRecord,
    LLMAttemptStatus,
    LLMExecutionContext,
    LLMTaskRunner,
)
from monitor_agents.analyzer.analyzer import (
    IndividualsModule,
    AgendaExtractionModule,
    BatchedExtractionModule,
    BatchedSectionSummaryModule,
    CharacterProfileExtractionModule,
    CharacterSheetExtractionModule,
    CreationLogicSynthesizerModule,
    CreationProcedureExtractionModule,
    GameRuleExtractionModule,
    GameSystemDetectionModule,
    GenerationTemplateExtractionModule,
    ModuleIntroExtractionModule,
    NPCExtractionModule,
    PlotThreadExtractionModule,
    RandomTableExtractionModule,
    RelationshipInferenceModule,
    SectionClassifierModule,
    SectionSummaryModule,
    SourceMindscapeSynthesisModule,
    SourceProfileSynthesisModule,
    ToneExtractionModule,
    TopologyExtractionModule,
)
from monitor_agents.utils.analyzer_support import (
    REFERENCE_SECTION_KEYWORDS as _REFERENCE_SECTION_KEYWORDS,
)
from monitor_agents.utils.analyzer_support import (
    REFERENCE_SECTION_RE as _REFERENCE_SECTION_RE,
)
from monitor_agents.utils.analyzer_support import (
    SectionDigest as _SectionDigest,
)
from monitor_agents.utils.analyzer_support import (
    append_section_chunk,
    build_alias_map,
    build_chunk_summary_artifacts,
    build_graph_snapshot,
    build_section_digests,
    build_section_summary_inputs,
    build_source_profile_seed,
    dedupe_named_items,
    dedupe_relationships,
    derive_hierarchy_relationships,
    format_mindscape_context,
    format_section_context,
    format_source_profile_context,
    heuristic_extract_character_sheet_sections,
    materialize_container_entities,
    materialize_social_entities_and_relationships,
    merge_entity_archetypes,
    merge_source_profiles,
    normalize_relationship_refs,
    parse_section_classifications,
    parse_source_profile,
    persist_mindscape_artifacts,
    prioritize_schema_sections,
    rank_sections_with_profile,
    summarize_source_profile,
    system_section_score,
)

# Alias for backwards compat — some methods reference _SYSTEM_SCHEMA_SECTION_LIMIT
_SYSTEM_SCHEMA_SECTION_LIMIT = _SYSTEM_SCHEMA_SECTION_LIMIT_FROM_CONSTANTS

__all__ = ["AnalysisRunResult", "Analyzer"]

logger = logging.getLogger(__name__)


class _SectionBundle:
    """Typed container for the section retrieval phase of ``analyze_source``."""

    __slots__ = (
        "character_profile_sections",
        "charsheet_sections",
        "content_sections",
        "game_chunks",
        "generation_template_sections",
        "npc_sections",
        "plot_thread_sections",
        "reference_sections",
        "rule_sections",
        "table_sections",
        "tone_sections",
    )

    def __init__(
        self,
        *,
        content_sections: list[_SectionDigest],
        game_chunks: list[str],
        rule_sections: list[_SectionDigest],
        charsheet_sections: list[_SectionDigest],
        reference_sections: list[_SectionDigest],
        npc_sections: list[_SectionDigest],
        table_sections: list[_SectionDigest] = None,  # type: ignore[assignment]
        tone_sections: list[_SectionDigest] = None,  # type: ignore[assignment]
        character_profile_sections: list[_SectionDigest] = None,  # type: ignore[assignment]
        generation_template_sections: list[_SectionDigest] = None,  # type: ignore[assignment]
        plot_thread_sections: list[_SectionDigest] = None,  # type: ignore[assignment]
    ) -> None:
        self.content_sections = content_sections
        self.game_chunks = game_chunks
        self.rule_sections = rule_sections
        self.charsheet_sections = charsheet_sections
        self.reference_sections = reference_sections
        self.npc_sections = npc_sections
        self.table_sections = table_sections or []
        self.tone_sections = tone_sections or []
        self.character_profile_sections = character_profile_sections or []
        self.generation_template_sections = generation_template_sections or []
        self.plot_thread_sections = plot_thread_sections or []


def _plan_section_batches(sections: Sequence[_SectionDigest]) -> list[list[_SectionDigest]]:
    """Word-budget batches for the Analyzer's section passes (I-17 task 13).

    Same budget as ``_batched_extract_all``; with the pre-phase settings
    (``MONITOR_ANALYZER_BATCH_SECTIONS=2`` and a huge word budget) it produces
    the old two-section batches.
    """
    return plan_word_batches(
        sections,
        words_of=lambda section: len((section.text or "").split()),
        max_words=batch_words(),
        max_sections=batch_sections(),
    )


class Analyzer(BaseAgent):
    """
    Extracts structured knowledge from a set of ingested text chunks.

    STATELESS — uses job_id for progress tracking, all results go to MongoDB.
    """

    def __init__(self, agent_id: str = "analyzer-1") -> None:
        super().__init__(agent_type="Analyzer", agent_id=agent_id)
        self._llm_runner = LLMTaskRunner(agent_name=self.agent_type, timeout_s=self._LLM_CALL_TIMEOUT)
        self._active_job_id: UUID | None = None
        self._active_execution_summary: LLMExecutionSummary | None = None
        self._game_detector = GameSystemDetectionModule()
        self._rule_extractor = GameRuleExtractionModule()
        self._charsheet_extractor = CharacterSheetExtractionModule()
        self._creation_proc_extractor = CreationProcedureExtractionModule()
        self._npc_extractor = NPCExtractionModule()
        self._table_extractor = RandomTableExtractionModule()
        self._agenda_extractor = AgendaExtractionModule()
        self._topology_extractor = TopologyExtractionModule()
        self._rel_inferer = RelationshipInferenceModule()
        self._individuals = IndividualsModule()
        self._section_classifier = SectionClassifierModule()
        self._source_profiler = SourceProfileSynthesisModule()
        self._batched_extractor = BatchedExtractionModule()
        self._tone_extractor = ToneExtractionModule()
        self._character_profile_extractor = CharacterProfileExtractionModule()
        self._generation_template_extractor = GenerationTemplateExtractionModule()
        self._creation_logic_synthesizer = CreationLogicSynthesizerModule()
        self._plot_thread_extractor = PlotThreadExtractionModule()
        # [G-2](b) Module-intro extractor — only invoked for ADVENTURE_MODULE
        # packs (gate enforced in ``_extract_module_intro`` below).
        self._module_intro_extractor = ModuleIntroExtractionModule()
        # Per-run state for cancellation checks and batch reuse (set by
        # ``analyze_source``, cleared by ``_assemble_and_finalize``).
        self._active_doc_ids: list[UUID] = []
        self._batch_store: AnalyzerBatchStore | None = None
        self._response_cache: ResponseDiskCache | None = None
        self._cancel_seen = False

    async def run(self) -> None:
        pass  # driven externally by IngestionPipeline

    # ------------------------------------------------------------------
    # Cancellation + reuse helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _decomposition_fills_content() -> bool:
        """True when book decomposition will fill axioms, lore and rules (I-17).

        Imported lazily: ``ingestion.book_stage`` pulls the whole decomposition
        service, and the Analyzer must not depend on it at import time.
        """
        from monitor_agents.ingestion.book_stage import book_decomposition_enabled

        return book_decomposition_enabled()

    def _decomposition_tree_present(self) -> bool:
        """True when a stored book tree already gives the later stages structure (I-17)."""
        if not self._active_doc_ids:
            return False
        try:
            return bool(mongodb_list_book_records(str(self._active_doc_ids[0]), BookRecordType.TREE_META))
        except Exception as exc:  # noqa: BLE001  # reason: absence of the tree must not fail the analysis
            logger.warning("Book tree lookup failed (summaries will run): %s", exc)
            return False

    async def _raise_if_cancelled(self, job_id: UUID | None) -> None:
        """Stop between batches as soon as the job record says the run was stopped (I-17)."""
        if self._cancel_seen:
            raise AnalysisCancelledError(f"Ingestion job {job_id} was cancelled")
        if await job_is_cancelled(job_id):
            self._cancel_seen = True
            raise AnalysisCancelledError(f"Ingestion job {job_id} was cancelled")

    def _reuse_key(self, *, module: Any, stage: str, kwargs: dict[str, Any], role: ModelRole) -> str | None:
        """Key for the reuse layers, or None when neither layer is active."""
        store = self._batch_store
        cache = self._response_cache
        store_active = store is not None and store.enabled
        cache_active = cache is not None and cache.enabled
        if not store_active and not cache_active:
            return None
        signature = getattr(module, "_signature", None)
        try:
            target = describe_dspy_target("analyzer", role)
            model = target.get("model") or target.get("role") or str(role.value)
        except Exception:  # noqa: BLE001  # reason: the role alone still keys the reuse layers
            model = str(getattr(role, "value", role))
        return prompt_key(
            model=model,
            stage=stage,
            instructions=str(getattr(signature, "instructions", "") or ""),
            kwargs=kwargs,
        )

    def _reused_value(self, key: str | None, signature: Any) -> Any:
        """Saved batch first, disk cache second; None means 'call the model'."""
        if key is None:
            return None
        payload: dict[str, Any] | None = None
        store = self._batch_store
        if store is not None and store.enabled:
            payload = store.get(key)
        if payload is None:
            cache = self._response_cache
            if cache is not None and cache.enabled:
                payload = cache.get(key)
        if payload is None:
            return None
        try:
            if signature is not None:
                value = prediction_from_jsonable(payload, signature)
            else:
                import dspy

                value = dspy.Prediction(**payload)
        except Exception as exc:  # noqa: BLE001  # reason: a stale entry is a cache miss, never a wrong result
            logger.warning("Saved analyzer batch unusable (treating as a miss): %s", exc)
            return None
        logger.info("Analyzer reused a saved batch (key=%s...)", key[:12])
        return value

    def _remember_value(self, key: str | None, value: Any) -> None:
        """Persist one finished batch to every active reuse layer.

        Best-effort by design: the model call already succeeded, so a
        serialization or storage problem is logged and never fails the batch.
        """
        if key is None:
            return
        try:
            payload = prediction_to_jsonable(value)
            store = self._batch_store
            if store is not None and store.enabled:
                store.put(key, payload)
            cache = self._response_cache
            if cache is not None and cache.enabled:
                cache.put(key, payload)
        except Exception as exc:  # noqa: BLE001  # reason: persistence is optional; the call itself succeeded
            logger.warning("Analyzer batch not saved for reuse: %s", exc)

    # ------------------------------------------------------------------
    # DSPy call wrapper — enforces a hard Python-level timeout so a single
    # blocked LLM request cannot stall the entire pipeline indefinitely.
    # litellm's request_timeout kwarg is unreliable for some providers
    # (GitHub Models / Azure backend), so we enforce the limit here via
    # asyncio.wait_for + asyncio.to_thread.
    # ------------------------------------------------------------------

    _LLM_CALL_TIMEOUT: float = float(os.environ.get("MONITOR_ANALYZER_LLM_TIMEOUT", "300"))

    async def _call_module(
        self,
        module: Callable[..., Any],
        timeout: float | None = None,
        *,
        stage: str | None = None,
        batch_id: str | None = None,
        job_id: UUID | None = None,
        source_id: UUID | None = None,
        summary: LLMExecutionSummary | None = None,
        **kwargs: Any,
    ) -> Any:
        """Run a DSPy module through the shared retry/backoff execution layer."""
        active_summary = summary if summary is not None else self._active_execution_summary
        active_job_id = job_id if job_id is not None else self._active_job_id

        # Between batches: once the job record says this run was stopped, no
        # further model call is made (I-17 — a cancelled job used to keep
        # calling the model for over an hour).
        await self._raise_if_cancelled(active_job_id)

        if active_summary is not None and active_summary.blocked_provider:
            raise RuntimeError(
                "LLM provider blocked for this job after a non-retryable failure; skipping remaining DSPy work"
            )

        effective_timeout = timeout if timeout is not None else self._LLM_CALL_TIMEOUT
        module_role = ModelRole.coerce(getattr(module, "_role", None)) or self._default_model_role()
        # 2026-07-22: ingestion-stage analysis must always use HEAVY. Any
        # module called through the analyzer pipeline gets escalated from
        # LIGHT/STANDARD → HEAVY so local-ollama fallback never blocks a real
        # ingest on a slow qwen2.5 model. This is the defense-in-depth layer
        # on top of (a) the explicit `_role = HEAVY` on individual modules and
        # (b) the analyzer node-level default in `_NODE_DEFAULT_ROLES`.
        if module_role != ModelRole.HEAVY:
            module_role = ModelRole.HEAVY
        context = LLMExecutionContext(
            job_id=active_job_id,
            source_id=source_id,
            stage=stage or type(module).__name__.replace("Module", "").lower(),
            batch_id=batch_id,
            node_name="analyzer",
            role=module_role,
        )

        # Reuse layers (I-17): saved batches on the document, then the disk
        # cache. A hit returns the previous reply without a model call.
        signature = getattr(module, "_signature", None)
        reuse_key = self._reuse_key(module=module, stage=context.stage, kwargs=kwargs, role=module_role)
        reused = self._reused_value(reuse_key, signature)
        if reused is not None:
            return reused

        async def _run() -> Any:
            return await self._llm_runner.run_blocking(
                module,
                kwargs=kwargs,
                context=context,
                timeout=effective_timeout,
                on_attempt=lambda attempt: self._record_llm_attempt(active_job_id, active_summary, attempt),
            )

        try:
            result = await _run()
        except Exception as exc:
            # DSPy AdapterParseError (the LM returned fields the JSON adapter
            # can't parse) is frequently transient with non-deterministic
            # providers like MiniMax — a single re-run usually returns valid
            # output. Without this, whole extraction batches were silently lost.
            msg = f"{type(exc).__name__}: {exc}".lower()
            if "adapterparseerror" in msg or "failed to parse" in msg:
                if classify_llm_error(exc).error_class == LLMErrorClass.CONTENT_REFUSED:
                    # PART 5A (I-2): a content refusal is not retried unchanged —
                    # the identical request comes back refused. The batch caller
                    # splits the batch instead (monitor_agents.book_batching).
                    raise
                recovered = recover_parse_failure(exc)
                if recovered is not None:
                    # PART 5A (I-2): the reply was field-for-field recoverable
                    # after lenient repair (unknown enum → other, JSON-string
                    # object parsed), so keep the batch instead of retrying it.
                    self._remember_value(reuse_key, recovered)
                    return recovered
                logger.warning(
                    "Module %s parse failure; retrying once: %s",
                    context.stage,
                    exc,
                )
                result = await _run()
            else:
                raise
        self._remember_value(reuse_key, result.value)
        return result.value

    def _record_llm_attempt(
        self,
        job_id: UUID | None,
        summary: LLMExecutionSummary | None,
        attempt: LLMAttemptRecord,
    ) -> None:
        """Fold attempt telemetry into the active ingestion job state."""
        if summary is None:
            return

        if attempt.attempt_no == 1:
            summary.total_batches += 1
        else:
            summary.retried_batches += 1
        summary.total_attempts += 1

        if attempt.provider_id:
            summary.current_provider = attempt.provider_id
        if attempt.model:
            summary.current_model = attempt.model
        if attempt.error_message:
            summary.last_error = attempt.error_message

        if attempt.status == LLMAttemptStatus.SUCCEEDED:
            summary.succeeded_batches += 1
        elif attempt.status in {
            LLMAttemptStatus.FAILED,
            LLMAttemptStatus.FAILED_NON_RETRYABLE,
            LLMAttemptStatus.CANCELLED,
        }:
            summary.failed_batches += 1
            # AUTH/QUOTA/MISCONFIGURATION are provider-level: every remaining
            # batch will fail the same way, so block the provider. A VALIDATION
            # error, however, is per-batch *content* (the model returned output
            # that didn't match the schema for THIS batch); other batches can and
            # do still succeed. Treating it as a provider block poisoned the whole
            # job (BLOCKED_PROVIDER) and skipped canonization of all good data.
            if attempt.error_class in {
                LLMErrorClass.AUTH.value,
                LLMErrorClass.QUOTA.value,
                LLMErrorClass.MISCONFIGURATION.value,
            }:
                summary.blocked_provider = True

        if job_id is None:
            return

        next_retry_at = None
        status = None
        warnings = None
        errors = None
        activity_log = None

        if attempt.status == LLMAttemptStatus.BACKING_OFF:
            # The run is still working: only the retry signal goes on the job,
            # never the status. Monitoring used to see status=backing_off on a
            # job that was very much still running (I-17).
            if attempt.backoff_ms:
                next_retry_at = datetime.now(UTC) + timedelta(milliseconds=attempt.backoff_ms)
            activity_log = [self._format_attempt_message(attempt)]
            warnings = [attempt.error_message] if attempt.error_message else None
        elif attempt.status == LLMAttemptStatus.FAILED_NON_RETRYABLE:
            # Likewise: a permanently failed batch does not end the run — the
            # final status (partial / blocked_provider / ...) is written once
            # in _assemble_and_finalize, when the work has actually stopped.
            activity_log = [self._format_attempt_message(attempt)]
            errors = [attempt.error_message] if attempt.error_message else None
        elif attempt.status == LLMAttemptStatus.FAILED:
            activity_log = [self._format_attempt_message(attempt)]
            warnings = [attempt.error_message] if attempt.error_message else None
        elif attempt.status == LLMAttemptStatus.CANCELLED:
            status = IngestionStatus.CANCELLED
            activity_log = [self._format_attempt_message(attempt)]
            warnings = [attempt.error_message] if attempt.error_message else None
        elif attempt.status == LLMAttemptStatus.SUCCEEDED:
            next_retry_at = None

        self._update_job(
            job_id,
            status=status,
            next_retry_at=next_retry_at,
            warnings=warnings,
            errors=errors,
            activity_log=activity_log,
            **summary.as_job_update(),
        )

    @staticmethod
    def _format_attempt_message(attempt: LLMAttemptRecord) -> str:
        """Convert an attempt record into a concise operator-visible timeline entry."""
        batch_label = f" {attempt.batch_id}" if attempt.batch_id else ""
        provider_label = "/".join(
            part
            for part in [
                attempt.provider_id or "unknown-provider",
                attempt.model or "unknown-model",
            ]
            if part
        )
        error_label = attempt.error_class or "unknown"

        if attempt.status == LLMAttemptStatus.BACKING_OFF:
            return (
                f"Retrying {attempt.stage}{batch_label} after {error_label} "
                f"(attempt {attempt.attempt_no}/{attempt.max_attempts}, provider={provider_label})"
            )
        if attempt.status == LLMAttemptStatus.FAILED_NON_RETRYABLE:
            return f"Provider blocked during {attempt.stage}{batch_label}: {error_label} ({provider_label})"
        if attempt.status == LLMAttemptStatus.CANCELLED:
            return f"LLM work cancelled during {attempt.stage}{batch_label} ({provider_label})"
        return f"LLM batch failed during {attempt.stage}{batch_label}: {error_label} ({provider_label})"

    async def analyze(
        self,
        job_id: UUID,
        source_name: str,
        source_document_ids: list[UUID],
        pack_name: str,
        pack_type: KnowledgePackType = KnowledgePackType.SETTING_SUPPLEMENT,
        universe_id: UUID | None = None,
        multiverse_id: UUID | None = None,
        analysis_layers: list[str] | None = None,
        auto_apply: bool = False,
    ) -> AnalysisRunResult:
        """Backward-compatible alias for the primary analysis entry point."""
        return await self.analyze_source(
            job_id=job_id,
            source_name=source_name,
            source_document_ids=source_document_ids,
            pack_name=pack_name,
            pack_type=pack_type,
            universe_id=universe_id,
            multiverse_id=multiverse_id,
            analysis_layers=analysis_layers,
            auto_apply=auto_apply,
        )

    # ------------------------------------------------------------------
    # Primary entry point
    # ------------------------------------------------------------------

    async def analyze_source(
        self,
        job_id: UUID,
        source_name: str,
        source_document_ids: list[UUID],
        pack_name: str,
        pack_type: KnowledgePackType = KnowledgePackType.SETTING_SUPPLEMENT,
        universe_id: UUID | None = None,
        multiverse_id: UUID | None = None,
        analysis_layers: list[str] | None = None,
        auto_apply: bool = False,
    ) -> AnalysisRunResult:
        """
        Full analysis pass over a source document's Qdrant chunks.

        Creates a KnowledgePack with all extracted axioms, entity archetypes,
        lore facts, and game rules.  Optionally auto-applies the pack to a
        multiverse (creating ProposedChanges for CanonKeeper to evaluate).

        Args:
            job_id:               IngestionJob to track progress.
            source_name:          Logical name used during indexing (e.g. "D&D 5e PHB").
            source_document_ids:  MongoDB document IDs of the source files.
            pack_name:            Display name for the resulting KnowledgePack.
            pack_type:            Type of source (rulebook, setting_supplement, etc.).
            universe_id:          Neo4j universe scope for proposals (optional).
            multiverse_id:        Neo4j multiverse for proposals (optional).
            auto_apply:           If True and multiverse_id set, auto-apply pack.

        Returns:
            pack_id: UUID of the created KnowledgePack.
        """
        selected_layers = {
            layer.strip().lower()
            for layer in (
                analysis_layers
                or [
                    "axioms",
                    "entities",
                    "lore",
                    "game_system",
                    "rules",
                    "tone",
                    "character_profiles",
                    "generation_templates",
                    "plot_threads",
                ]
            )
            if layer
        }
        # I-17 task 11: book decomposition fills axioms, lore and rules, so
        # with the flag on the Analyzer runs only what decomposition does not
        # produce. With the flag off, nothing here changes.
        decomposition_fills_content = self._decomposition_fills_content()
        if decomposition_fills_content:
            selected_layers.discard("axioms")
            selected_layers.discard("lore")
        include_axioms = "axioms" in selected_layers
        include_entities = "entities" in selected_layers
        include_lore = "lore" in selected_layers
        include_tone = "tone" in selected_layers
        include_character_profiles = "character_profiles" in selected_layers
        include_generation_templates = "generation_templates" in selected_layers
        include_plot_threads = "plot_threads" in selected_layers
        include_content = (
            include_axioms
            or include_entities
            or include_lore
            or include_tone
            or include_character_profiles
            or include_generation_templates
            or include_plot_threads
        )
        include_game_system = "game_system" in selected_layers or "rules" in selected_layers
        include_rules = "rules" in selected_layers

        execution_summary = LLMExecutionSummary()
        self._active_job_id = job_id
        self._active_execution_summary = execution_summary
        self._active_doc_ids = list(source_document_ids)
        self._batch_store = AnalyzerBatchStore(str(source_document_ids[0]) if source_document_ids else None)
        self._response_cache = ResponseDiskCache()
        self._cancel_seen = False

        # --- Stage: ANALYZE starts ---
        start_activity = [f"Analyzer started for layers: {', '.join(sorted(selected_layers))}"]
        if decomposition_fills_content:
            start_activity.append("Book decomposition fills axioms, lore and rules — analyzer runs only its own layers")
        self._update_job(
            job_id,
            status=IngestionStatus.RUNNING,
            current_stage=IngestionStage.ANALYZE,
            progress=0.0,
            activity_log=start_activity,
        )

        # Create a DRAFT pack immediately so callers can track it
        pack = mongodb_create_knowledge_pack(
            KnowledgePackCreate(
                name=pack_name,
                pack_type=pack_type,
                system_name=None,  # set later if game system detected
                source_document_ids=source_document_ids,
                ingestion_job_id=job_id,
                # The uploader owns the pack: unowned, it was hidden from their pack list (I-1).
                owner_id=next(
                    (o for o in (mongodb_document_owner(d) for d in source_document_ids or []) if o), None
                ),
            )
        )
        # `KnowledgePackResponse` exposes the primary key as the `id` attribute
        # (with `pack_id` as a deserialization alias). Reading `.pack_id` here
        # raised AttributeError and crashed the analyzer with no job-side error
        # other than the bare exception name — found during T-082 live diagnosis.
        pack_id = pack.id

        # Link job → pack so the user can navigate from a completed job
        self._update_job(job_id, pack_id=pack_id)

        # Phase 1: Retrieve sections
        sections = await self._retrieve_all_sections(
            job_id,
            source_name,
            include_content=include_content,
            include_game_system=include_game_system,
            include_rules=include_rules,
            universe_id=universe_id,
        )

        # Phase 2: Classify & filter sections, synthesize profile + mindscape
        (
            filtered_sections,
            source_profile,
            source_profile_context,
        ) = await self._classify_and_build_profile(
            job_id,
            pack_id,
            source_name,
            sections,
            pack_type,
            include_axioms,
            include_entities,
            include_lore,
        )

        # Phase 3: Detect game system
        is_game_system, detected_system_name = await self._detect_game_system_phase(
            job_id,
            pack_id,
            source_name,
            sections.game_chunks,
            include_game_system,
            source_profile,
            source_profile_context,
        )

        # Phase 4: Batched extraction + entity enrichment + relationship inference
        axioms, entities, lore_facts, relationship_facts = await self._extract_and_enrich_entities(
            job_id,
            source_name,
            filtered_sections,
            source_profile_context,
            source_profile,
            include_axioms,
            include_entities,
            include_lore,
            universe_id=universe_id,
        )

        (
            game_rules,
            charsheet_data,
            creation_procedure_data,
            npc_data,
            random_tables,
            agendas,
            topologies,
            tone_profiles,
            character_profiles,
            generation_templates,
            plot_threads,
        ) = await self._extract_game_subsystems(
            job_id,
            source_name,
            sections,
            is_game_system,
            detected_system_name,
            include_rules,
            source_profile_context,
            known_entities=entities,
            include_tone=include_tone,
            include_character_profiles=include_character_profiles,
            include_generation_templates=include_generation_templates,
            include_plot_threads=include_plot_threads,
            # I-17 task 11: decomposition fills rules; the analyzer keeps the
            # passes only it produces (tables, agendas, topology, game system).
            extract_rules=include_rules and not decomposition_fills_content,
        )

        # [G-2](b) Detect the verbatim authored intro for ADVENTURE_MODULE
        # packs. Runs AFTER every other extraction pass (we don't want the
        # LLM to depend on partial state). Returns ``None`` when there's
        # no authored intro; empty string when the pack isn't an adventure
        # module; ``>40 char str`` otherwise.
        intro_text = await self._extract_module_intro(
            pack_type=pack_type,
            source_name=source_name,
            sections=sections,
        )

        # Phase 6: Assemble game system + save pack + finalize
        return await self._assemble_and_finalize(
            job_id,
            pack_id,
            source_name,
            source_document_ids,
            axioms,
            entities,
            lore_facts,
            relationship_facts,
            game_rules,
            charsheet_data,
            creation_procedure_data,
            npc_data,
            random_tables,
            agendas,
            topologies,
            tone_profiles,
            character_profiles,
            generation_templates,
            plot_threads,
            is_game_system,
            detected_system_name,
            source_profile,
            pack_type,
            auto_apply,
            multiverse_id,
            universe_id,
            execution_summary,
            intro_text=intro_text,
        )

    # ------------------------------------------------------------------
    # Phase helpers (extracted from analyze_source)
    # ------------------------------------------------------------------

    async def _retrieve_all_sections(
        self,
        job_id: UUID,
        source_name: str,
        *,
        include_content: bool,
        include_game_system: bool,
        include_rules: bool,
        universe_id: UUID | None = None,
    ) -> _SectionBundle:
        """Phase 1: Retrieve source sections by semantic category (LLM-free)."""
        content_sections: list[_SectionDigest] = []
        game_chunks: list[str] = []
        rule_sections: list[_SectionDigest] = []
        charsheet_sections: list[_SectionDigest] = []
        reference_sections: list[_SectionDigest] = []
        npc_sections: list[_SectionDigest] = []
        table_sections: list[_SectionDigest] = []
        tone_sections: list[_SectionDigest] = []
        character_profile_sections: list[_SectionDigest] = []
        generation_template_sections: list[_SectionDigest] = []
        plot_thread_sections: list[_SectionDigest] = []

        if include_content:
            seen_paths: set[str] = set()
            for categories, fallback in [
                (_CATEGORIES_AXIOMS, _FALLBACK_QUERIES_AXIOMS),
                (_CATEGORIES_ENTITIES, _FALLBACK_QUERIES_ENTITIES),
                (_CATEGORIES_LORE, _FALLBACK_QUERIES_LORE),
                (_CATEGORIES_TONE, _FALLBACK_QUERIES_TONE),
                (_CATEGORIES_CHARACTER_PROFILES, _FALLBACK_QUERIES_CHARACTER_PROFILES),
                (_CATEGORIES_GENERATION_TEMPLATES, _FALLBACK_QUERIES_GENERATION_TEMPLATES),
            ]:
                batch = await self._retrieve_sections_by_category(
                    source_name,
                    categories,
                    "snippets",
                    fallback_queries=fallback,
                    universe_id=universe_id,
                )
                for section in batch:
                    if section.section_path not in seen_paths:
                        seen_paths.add(section.section_path)
                        content_sections.append(section)

            # Assign specialized sections for targeted extraction passes
            tone_sections = [
                s
                for s in content_sections
                if s.semantic_category in _CATEGORIES_TONE or "tone" in s.section_path.lower()
            ]
            character_profile_sections = [
                s
                for s in content_sections
                if s.semantic_category in _CATEGORIES_CHARACTER_PROFILES
                or any(kw in s.section_path.lower() for kw in ["character", "profile", "npc"])
            ]
            generation_template_sections = [
                s
                for s in content_sections
                if s.semantic_category in _CATEGORIES_GENERATION_TEMPLATES or "generation" in s.section_path.lower()
            ]
            # Plot threads: narrative sections with story/promise/mystery keywords
            _plot_keywords = {
                "promise",
                "threat",
                "mystery",
                "plot",
                "quest",
                "foreshadow",
                "ominous",
                "danger",
                "looming",
                "prophecy",
                "cliffhanger",
                "unresolved",
                "consequence",
                "vendetta",
                "secret",
                "hidden",
            }
            plot_thread_sections = [
                s
                for s in content_sections
                if any(kw in s.text.lower() or kw in s.section_path.lower() for kw in _plot_keywords)
            ]
            # If no narrative sections found, fall back to all content
            if not plot_thread_sections:
                plot_thread_sections = content_sections[:10]

            content_sections.sort(key=lambda s: (s.min_page, s.min_chunk_index))

        if include_game_system:
            _game_sections = await self._retrieve_sections_by_category(
                source_name,
                _CATEGORIES_GAME_DETECTION,
                "snippets",
                fallback_queries=_FALLBACK_QUERIES_GAME,
                universe_id=universe_id,
            )
            game_chunks = [s.text for s in _game_sections]
        if include_rules:
            rule_sections = await self._retrieve_sections_by_category(
                source_name,
                _CATEGORIES_RULES,
                "snippets",
                fallback_queries=_FALLBACK_QUERIES_GAME,
                universe_id=universe_id,
            )
        if include_game_system:
            charsheet_sections = await self._retrieve_sections_by_category(
                source_name,
                _CATEGORIES_CHARACTER_SHEET,
                "snippets",
                fallback_queries=_FALLBACK_QUERIES_GAME,
                universe_id=universe_id,
            )
            reference_sections = await self._retrieve_reference_sections(
                source_name, "snippets", universe_id=universe_id
            )
        if include_game_system or include_rules:
            npc_sections = await self._retrieve_sections_by_category(
                source_name,
                _CATEGORIES_NPC,
                "snippets",
                fallback_queries=_FALLBACK_QUERIES_NPC,
                universe_id=universe_id,
            )
            table_sections = await self._retrieve_sections_by_category(
                source_name,
                _CATEGORIES_TABLES,
                "snippets",
                fallback_queries=_FALLBACK_QUERIES_TABLES,
                universe_id=universe_id,
            )

        self._update_job(
            job_id,
            progress=0.1,
            activity_log=[
                f"Retrieved {len(content_sections)} content sections, "
                f"{len(rule_sections)} rule sections, "
                f"{len(charsheet_sections)} charsheet sections, "
                f"{len(reference_sections)} reference sections, "
                f"{len(table_sections)} table sections"
            ],
        )

        return _SectionBundle(
            content_sections=content_sections,
            game_chunks=game_chunks,
            rule_sections=rule_sections,
            charsheet_sections=charsheet_sections,
            reference_sections=reference_sections,
            npc_sections=npc_sections,
            table_sections=table_sections,
            tone_sections=tone_sections,
            character_profile_sections=character_profile_sections,
            generation_template_sections=generation_template_sections,
            plot_thread_sections=plot_thread_sections,
        )

    async def _classify_and_build_profile(
        self,
        job_id: UUID,
        pack_id: UUID,
        source_name: str,
        sections: _SectionBundle,
        pack_type: KnowledgePackType,
        include_axioms: bool,
        include_entities: bool,
        include_lore: bool,
    ) -> tuple[list[_SectionDigest], EmbeddedSourceProfile | None, str]:
        """Phase 2: Classify sections, synthesize source profile + mindscape context."""
        include_content = include_axioms or include_entities or include_lore
        filtered_sections: list[_SectionDigest] = []
        source_profile: EmbeddedSourceProfile | None = None
        source_profile_context = ""

        if include_content and sections.content_sections:
            filtered_sections = await self._classify_and_filter_sections(sections.content_sections, source_name)
            self._update_job(
                job_id,
                progress=0.2,
                activity_log=[
                    f"Section classifier kept {len(filtered_sections)} of "
                    f"{len(sections.content_sections)} sections (filtered metadata/credits)"
                ],
            )

        # Synthesize and persist source profile
        profile_sections = (
            filtered_sections or sections.content_sections or sections.rule_sections or sections.charsheet_sections
        )
        if profile_sections or sections.reference_sections:
            source_profile = await self._synthesize_source_profile(
                source_name=source_name,
                sections=profile_sections,
                reference_sections=sections.reference_sections,
                source_kind=pack_type.value,
            )
            if source_profile is not None:
                mongodb_update_knowledge_pack(
                    pack_id,
                    KnowledgePackUpdate(
                        source_profile_data=source_profile,
                        system_name=source_profile.system_name,
                    ),
                )
                source_profile_context = format_source_profile_context(source_profile)
                mode_label = "generic fallback" if not source_profile_context else "profile-guided"
                self._update_job(
                    job_id,
                    progress=0.28,
                    activity_log=[f"{summarize_source_profile(source_profile)} ({mode_label})"],
                )
            else:
                self._update_job(
                    job_id,
                    progress=0.28,
                    activity_log=["Source profile unavailable; using generic extraction mode"],
                )

        # Mindscape synthesis
        mindscape_sections = filtered_sections or sections.content_sections
        if mindscape_sections:
            try:
                mindscape = await self.synthesize_mindscape(
                    sections=mindscape_sections,
                    source_name=source_name,
                    pack_id=pack_id,
                )
                mindscape_context = format_mindscape_context(mindscape)
                if mindscape_context:
                    source_profile_context = (
                        f"{source_profile_context}\n\n{mindscape_context}"
                        if source_profile_context
                        else mindscape_context
                    )
                self._update_job(
                    job_id,
                    progress=0.32,
                    activity_log=[
                        f"Mindscape synthesis complete: {len(mindscape.themes)} themes, "
                        f"{len(mindscape.taxonomy_hints)} taxonomy hints"
                    ],
                )
            except Exception as exc:  # noqa: BLE001  # reason: boundary logs and degrades gracefully (in _classify_and_build_profile)
                logger.warning("Mindscape synthesis skipped for '%s': %s", source_name, exc)

        return filtered_sections, source_profile, source_profile_context

    async def _detect_game_system_phase(
        self,
        job_id: UUID,
        pack_id: UUID,
        source_name: str,
        game_chunks: list[str],
        include_game_system: bool,
        source_profile: EmbeddedSourceProfile | None,
        source_profile_context: str,
    ) -> tuple[bool, str | None]:
        """Phase 3: Detect game system from game_chunks."""
        is_game_system = False
        detected_system_name: str | None = None

        if include_game_system:
            is_game_system, detected_system_name = await self._detect_game_system(
                game_chunks,
                source_name,
                source_profile_context=source_profile_context,
            )
            if detected_system_name and source_profile is not None and not source_profile.system_name:
                confidence_map = dict(source_profile.confidence_by_field)
                confidence_map.setdefault("system_name", 0.92)
                source_profile = source_profile.model_copy(
                    update={
                        "system_name": detected_system_name,
                        "confidence_by_field": confidence_map,
                    }
                )
                mongodb_update_knowledge_pack(
                    pack_id,
                    KnowledgePackUpdate(
                        source_profile_data=source_profile,
                        system_name=detected_system_name,
                    ),
                )
                source_profile_context = format_source_profile_context(source_profile)
        self._update_job(
            job_id,
            game_system_found=is_game_system,
            progress=0.35,
            activity_log=[
                f"Game system detection: {'detected ' + detected_system_name if is_game_system and detected_system_name else 'none'}"
            ],
        )

        return is_game_system, detected_system_name

    async def _extract_and_enrich_entities(
        self,
        job_id: UUID,
        source_name: str,
        filtered_sections: list[_SectionDigest],
        source_profile_context: str,
        source_profile: EmbeddedSourceProfile | None,
        include_axioms: bool,
        include_entities: bool,
        include_lore: bool,
        universe_id: UUID | None = None,
    ) -> tuple[
        list[ExtractedAxiom],
        list[ExtractedEntityArchetype],
        list[ExtractedLoreFact],
        list[ExtractedRelationship],
    ]:
        """Phase 4: Batched extraction, entity enrichment, container/social synthesis, relationship inference."""
        axioms: list[ExtractedAxiom] = []
        entities: list[ExtractedEntityArchetype] = []
        lore_facts: list[ExtractedLoreFact] = []
        include_content = include_axioms or include_entities or include_lore

        # Batched extraction
        if include_content and filtered_sections:
            axioms, entities, lore_facts = await self._batched_extract_all(
                filtered_sections,
                source_name,
                include_axioms,
                include_entities,
                include_lore,
                source_profile_context=source_profile_context,
                source_profile=source_profile,
            )
        self._update_job(
            job_id,
            axioms_extracted=len(axioms),
            entities_extracted=len(entities),
            world_template_found=bool(axioms),
            progress=0.55,
            activity_log=[
                f"Batched extraction complete: {len(axioms)} axioms, "
                f"{len(entities)} entities, {len(lore_facts)} lore facts"
            ],
        )

        # Entity evidence enrichment
        if include_entities and entities:
            entity_names = [e.name for e in entities if e.name]
            evidence = await self._retrieve_entity_evidence(source_name, entity_names, universe_id=universe_id)
            entities = self._enrich_entities_from_evidence(entities, evidence)
            self._update_job(
                job_id,
                progress=0.58,
                activity_log=[
                    f"Entity evidence enrichment: {len(evidence)} of {len(entity_names)} "
                    "entities gained cross-section evidence from Qdrant MatchText search"
                ],
            )

        entities, synthesized_count = self._materialize_container_entities(entities, source_name)
        if synthesized_count:
            self._update_job(
                job_id,
                progress=0.59,
                activity_log=[f"Container synthesis complete: {synthesized_count} named container entities added"],
            )

        entities, heuristic_relationships, social_synth_count = self._materialize_social_entities_and_relationships(
            entities,
            source_name,
        )
        if social_synth_count or heuristic_relationships:
            self._update_job(
                job_id,
                progress=0.62,
                activity_log=[
                    f"Institution synthesis complete: {social_synth_count} social entities and "
                    f"{len(heuristic_relationships)} relationship hints added"
                ],
            )

        if include_entities and entities:
            entities = await self._mark_individuals(entities, job_id)

        # Hierarchy derivation + relationship inference
        hierarchy_relationships = derive_hierarchy_relationships(entities) if include_entities else []
        if hierarchy_relationships:
            self._update_job(
                job_id,
                progress=0.63,
                activity_log=[
                    f"Hierarchy derivation: {len(hierarchy_relationships)} structural edges "
                    "derived from parent_entity_name links"
                ],
            )

        llm_relationships = (
            await self._infer_relationships(
                entities,
                source_name,
                source_profile_context=source_profile_context,
            )
            if include_entities and entities
            else []
        )
        relationship_facts = self._dedupe_relationships(
            [*hierarchy_relationships, *heuristic_relationships, *llm_relationships]
        )
        _alias_map = build_alias_map(entities)
        relationship_facts = normalize_relationship_refs(relationship_facts, _alias_map)
        self._update_job(
            job_id,
            progress=0.65,
            activity_log=[f"Relationship inference complete: {len(relationship_facts)} relationship(s) inferred"],
        )

        # Lore facts already extracted in batch step
        self._update_job(
            job_id,
            progress=0.7,
            activity_log=[f"Lore pass complete: {len(lore_facts)} lore facts extracted"],
        )

        return axioms, entities, lore_facts, relationship_facts

    async def _extract_game_subsystems(
        self,
        job_id: UUID,
        source_name: str,
        sections: _SectionBundle,
        is_game_system: bool,
        detected_system_name: str | None,
        include_rules: bool,
        source_profile_context: str,
        known_entities: list[ExtractedEntityArchetype] | None = None,
        include_tone: bool = True,
        include_character_profiles: bool = True,
        include_generation_templates: bool = True,
        include_plot_threads: bool = True,
        extract_rules: bool = True,
    ) -> tuple[
        list[dict[str, Any]],
        dict[str, Any],
        dict[str, Any],
        dict[str, Any],
        list[ExtractedRandomTable],
        list[ExtractedAgenda],
        list[ExtractedTopology],
        list[ExtractedToneProfile],
        list[ExtractedCharacterProfile],
        list[ExtractedGenerationTemplate],
        list[ExtractedPlotThread],
    ]:
        """Phase 5: Extract game rules, character sheet, creation procedure, NPC data, tables, agendas, topologies, tones, profiles, templates, and plot threads."""
        game_rules: list[dict[str, Any]] = []
        charsheet_data: dict[str, Any] = {}
        creation_procedure_data: dict[str, Any] = {}
        npc_data: dict[str, Any] = {}
        random_tables: list[ExtractedRandomTable] = []
        agendas: list[ExtractedAgenda] = []
        topologies: list[ExtractedTopology] = []
        tone_profiles: list[ExtractedToneProfile] = []
        character_profiles: list[ExtractedCharacterProfile] = []
        generation_templates: list[ExtractedGenerationTemplate] = []
        plot_threads: list[ExtractedPlotThread] = []
        combined_charsheet_sections: list[_SectionDigest] = []
        source_label = detected_system_name or source_name

        # Game rules
        if include_rules and not extract_rules:
            rules_log = "Rules pass skipped: book decomposition fills rules"
        elif is_game_system and include_rules:
            fallback_rule_sections = sections.rule_sections or sections.charsheet_sections
            game_rules = await self._extract_game_rules(
                fallback_rule_sections,
                source_label,
                source_profile_context=source_profile_context,
            )
            rules_log = f"Rules pass complete: {len(game_rules)} rules extracted"
        elif include_rules:
            rules_log = "Rules pass skipped: no game system detected"
        else:
            rules_log = "Rules pass skipped: rules layer not selected"
        self._update_job(
            job_id,
            progress=0.8,
            activity_log=[rules_log],
        )

        # Random tables, agendas, and topology are useful for adventure/setting
        # sources even when no formal game system is detected.
        if include_rules:
            random_tables = await self._extract_random_tables(
                sections.table_sections,
                source_label,
            )
        self._update_job(
            job_id,
            progress=0.82,
            activity_log=[f"Random tables pass complete: {len(random_tables)} tables extracted"],
        )

        # Agendas & Clocks
        if include_rules:
            agendas = await self._extract_agendas(
                sections.content_sections,
                source_label,
            )
        self._update_job(
            job_id,
            progress=0.84,
            activity_log=[f"Agenda pass complete: {len(agendas)} agendas extracted"],
        )

        # Spatial Topology
        if include_rules:
            topologies = await self._extract_topologies(
                sections.content_sections,
                source_label,
            )
        self._update_job(
            job_id,
            progress=0.86,
            activity_log=[f"Topology pass complete: {len(topologies)} connections extracted"],
        )

        # Narrative Tone
        if include_tone:
            tone_profiles = await self._extract_tone_profiles(
                sections.tone_sections,
                source_label,
            )
        self._update_job(
            job_id,
            progress=0.87,
            activity_log=[f"Tone pass complete: {len(tone_profiles)} tone profiles extracted"],
        )

        # Character Profiles (Narrative/Psychology)
        if include_character_profiles:
            character_profiles = await self._extract_character_profiles(
                sections.character_profile_sections,
                source_label,
            )
        self._update_job(
            job_id,
            progress=0.88,
            activity_log=[f"Character profile pass complete: {len(character_profiles)} profiles extracted"],
        )

        if not is_game_system:
            # Plot threads are valuable even without a game system
            if include_plot_threads:
                thread_sections = sections.plot_thread_sections or sections.content_sections
                plot_threads = await self._extract_plot_threads(
                    thread_sections,
                    source_label,
                )
            self._update_job(
                job_id,
                progress=0.895,
                activity_log=[f"Plot thread pass complete: {len(plot_threads)} threads extracted"],
            )
            return (
                game_rules,
                charsheet_data,
                creation_procedure_data,
                npc_data,
                random_tables,
                agendas,
                topologies,
                tone_profiles,
                character_profiles,
                generation_templates,
                plot_threads,
            )

        # Character sheet
        fallback_charsheet_sections = sections.charsheet_sections or sections.rule_sections
        seen_section_paths: set[str] = set()
        for section in [*fallback_charsheet_sections, *sections.reference_sections]:
            key = f"{section.section_path}|{section.min_page}|{section.min_chunk_index}"
            if key in seen_section_paths:
                continue
            seen_section_paths.add(key)
            combined_charsheet_sections.append(section)

        charsheet_data = await self._extract_character_sheet(
            combined_charsheet_sections,
            source_label,
            source_profile_context=source_profile_context,
        )
        attrs = len(charsheet_data.get("attributes", []))
        skills = len(charsheet_data.get("skills", []))
        res = len(charsheet_data.get("resources", []))
        powers = len(charsheet_data.get("powers", []))
        subsystems = len(charsheet_data.get("subsystems", []))
        self._update_job(
            job_id,
            activity_log=[
                f"Character sheet pass complete: {attrs} attributes, {skills} skills, "
                f"{res} resources, {powers} powers, {subsystems} subsystems"
            ],
        )

        # Creation procedure
        creation_procedure_data = await self._extract_creation_procedure(
            combined_charsheet_sections
            if charsheet_data
            else (sections.charsheet_sections or sections.rule_sections or []),
            source_label,
            source_profile_context=source_profile_context,
        )
        n_steps = len(creation_procedure_data.get("steps", []))
        n_bgs = len(creation_procedure_data.get("backgrounds", []))
        has_gen = bool(creation_procedure_data.get("ability_score_generation"))
        has_adv = bool(creation_procedure_data.get("advancement"))
        self._update_job(
            job_id,
            activity_log=[
                f"Creation procedure pass complete: {n_steps} steps, "
                f"{n_bgs} backgrounds, ability_gen={'yes' if has_gen else 'no'}, "
                f"advancement={'yes' if has_adv else 'no'}"
            ],
        )

        # Actionable Creation Logic Synthesis
        if include_rules and n_steps > 0:
            # Build context of known entities and tables for logic mapping
            entities_summary = (
                f"Archetypes: {', '.join([e.name for e in (known_entities or [])])}\n"
                f"Tables: {', '.join([t.name for t in random_tables])}\n"
                f"Attributes: {', '.join([a.name for a in charsheet_data.get('attributes', []) or []])}"
            )

            creation_logic = await self._extract_creation_logic(
                creation_procedure_data.get("steps", []),
                entities_summary,
            )
            creation_procedure_data["logic"] = creation_logic
            self._update_job(
                job_id,
                progress=0.885,
                activity_log=[f"Creation logic synthesis complete: {len(creation_logic)} actionable steps generated"],
            )

        # NPC data
        fallback_npc_sections = sections.npc_sections or sections.rule_sections or []
        npc_data = await self._extract_npc_data(
            fallback_npc_sections,
            source_label,
            core_mechanic_hint=charsheet_data.get("core_mechanic", {}),
            source_profile_context=source_profile_context,
        )
        n_blocks = len(npc_data.get("stat_blocks", []))
        has_rules = bool(npc_data.get("creation_rules"))
        self._update_job(
            job_id,
            activity_log=[f"NPC pass complete: {n_blocks} stat blocks, creation_rules={'yes' if has_rules else 'no'}"],
        )

        # Generation Templates (depends on archetypes, stat blocks, and profiles)
        if include_generation_templates:
            # Build known entity roster for cross-referencing
            archetype_list = [e.name for e in (known_entities or [])]
            statblock_list = [s.name for s in npc_data.get("stat_blocks", []) or []]
            profile_list = [p.name for p in character_profiles]

            known_entity_context = (
                f"Archetypes: {', '.join(archetype_list)}\n"
                f"Stat Blocks: {', '.join(statblock_list)}\n"
                f"Profiles: {', '.join(profile_list)}"
            )

            generation_templates = await self._extract_generation_templates(
                sections.generation_template_sections,
                source_label,
                known_entities=known_entity_context,
            )
        self._update_job(
            job_id,
            progress=0.89,
            activity_log=[f"Generation template pass complete: {len(generation_templates)} templates extracted"],
        )

        # Plot Thread extraction (dangling promises, threats, mysteries)
        if include_plot_threads:
            thread_sections = sections.plot_thread_sections or sections.content_sections
            plot_threads = await self._extract_plot_threads(
                thread_sections,
                source_label,
            )
        self._update_job(
            job_id,
            progress=0.895,
            activity_log=[f"Plot thread pass complete: {len(plot_threads)} threads extracted"],
        )

        return (
            game_rules,
            charsheet_data,
            creation_procedure_data,
            npc_data,
            random_tables,
            agendas,
            topologies,
            tone_profiles,
            character_profiles,
            generation_templates,
            plot_threads,
        )

    async def _extract_module_intro(
        self,
        pack_type: KnowledgePackType,
        source_name: str,
        sections: _SectionBundle,
    ) -> str | None:
        """[G-2](b) Detect the verbatim read-aloud intro of an adventure module.

        Returns the intro string (>40 chars), an empty string when the source
        is not an ``ADVENTURE_MODULE`` pack, or ``None`` when extraction
        fails (warned-and-continues per the plan). The 40-char floor
        prevents a one-line quote from short-circuiting the system's cold
        open; the empty-when-not-adventure gate keeps the HEAVY LLM call
        off rulebooks/settings.
        """
        if pack_type != KnowledgePackType.ADVENTURE_MODULE:
            return ""

        # One direct dspy call, outside _call_module — check cancellation here too.
        await self._raise_if_cancelled(self._active_job_id)

        sections_ctx = self._format_first_n_sections(sections, n=6)
        if not sections_ctx:
            return None

        try:
            from monitor_agents.dspy_runtime import (
                dspy_context_for,
            )
        except Exception as exc:  # noqa: BLE001  # reason: boundary logs and degrades gracefully (in _extract_module_intro)
            logger.warning(
                "analyzer._extract_module_intro dspy_runtime import failed for '%s': %s",
                source_name,
                exc,
            )
            return None

        try:
            with dspy_context_for("analyzer", ModelRole.HEAVY):
                result = self._module_intro_extractor(
                    sections_context=sections_ctx,
                    source_name=source_name,
                )
        except Exception as exc:  # noqa: BLE001  # reason: boundary logs and degrades gracefully (in _extract_module_intro)
            logger.warning(
                "analyzer._extract_module_intro LLM call failed for '%s': %s",
                source_name,
                exc,
            )
            return None

        intro = (getattr(result, "intro_text", "") or "").strip()
        if len(intro) <= 40:
            return None
        return intro

    @staticmethod
    def _format_first_n_sections(sections: _SectionBundle, n: int = 6) -> str:
        """Format the first ``n`` page-ordered sections as LLM input.

        Helper for ``_extract_module_intro``. ``_SectionBundle`` already
        orders by ``(min_page, min_chunk_index)`` so ``content_sections[:n]``
        is the first page-ordered window. Each section's ``section_path``
        is its " > "-joined heading; ``text`` is the combined chunk content
        (per ``format_section_context`` in ``_sections.py``).
        """
        content = getattr(sections, "content_sections", None) or []
        if not content:
            return ""
        rendered: list[str] = []
        for s in content[:n]:
            heading = s.section_path or "General"
            text = (s.text or "").strip()
            if not text:
                continue
            rendered.append(f"## {heading}\n\n{text[:4000]}")
        return "\n\n---\n\n".join(rendered)

    async def _assemble_and_finalize(
        self,
        job_id: UUID,
        pack_id: UUID,
        source_name: str,
        source_document_ids: list[UUID],
        axioms: list[ExtractedAxiom],
        entities: list[ExtractedEntityArchetype],
        lore_facts: list[ExtractedLoreFact],
        relationship_facts: list[ExtractedRelationship],
        game_rules: list[dict[str, Any]],
        charsheet_data: dict[str, Any],
        creation_procedure_data: dict[str, Any],
        npc_data: dict[str, Any],
        random_tables: list[ExtractedRandomTable],
        agendas: list[ExtractedAgenda],
        topologies: list[ExtractedTopology],
        tone_profiles: list[ExtractedToneProfile],
        character_profiles: list[ExtractedCharacterProfile],
        generation_templates: list[ExtractedGenerationTemplate],
        plot_threads: list[ExtractedPlotThread],
        is_game_system: bool,
        detected_system_name: str | None,
        source_profile: EmbeddedSourceProfile | None,
        pack_type: KnowledgePackType,
        auto_apply: bool,
        multiverse_id: UUID | None,
        universe_id: UUID | None,
        execution_summary: LLMExecutionSummary,
        intro_text: str | None = None,
    ) -> AnalysisRunResult:
        """Phase 6: Assemble game system, save pack, auto-apply, and finalize."""
        system_name: str | None = None
        game_system_id: UUID | None = None
        embedded_game_system = None

        if is_game_system and detected_system_name:
            system_name = detected_system_name
            source_doc_id = source_document_ids[0] if source_document_ids else None
            game_system_id, embedded_game_system = await self._save_game_system(
                detected_system_name,
                game_rules,
                source_name,
                charsheet_data=charsheet_data,
                creation_procedure_data=creation_procedure_data,
                npc_data=npc_data,
                random_tables=random_tables,
                agendas=agendas,
                topologies=topologies,
                character_profiles=character_profiles,
                generation_templates=generation_templates,
                resolution_mechanics=charsheet_data.get("resolution_mechanics"),
                source_document_id=source_doc_id,
            )

        # Update pack with all extracted content
        mongodb_update_knowledge_pack(
            pack_id,
            KnowledgePackUpdate(
                status=KnowledgePackStatus.READY,
                tags=[pack_type.value] + ([system_name] if system_name else []),
                axioms=axioms,
                entity_archetypes=entities,
                lore_facts=lore_facts,
                entity_relationships=relationship_facts,
                random_tables=random_tables,
                agendas=agendas,
                topologies=topologies,
                tone_profiles=tone_profiles,
                character_profiles=character_profiles,
                generation_templates=generation_templates,
                plot_threads=plot_threads,
                game_system_id=game_system_id,
                game_system_data=embedded_game_system,
                source_profile_data=source_profile,
                system_name=system_name,
                # [G-2](b) Authored module intro — set in ``analyze_source``
                # via ``_extract_module_intro``. ``None`` here is the
                # no-intro case (rulebooks, sources w/o authored intro).
                intro_text=intro_text,
            ),
        )

        # Finalize job stage
        self._update_job(
            job_id,
            current_stage=IngestionStage.PROPOSE,
            stages_completed=[
                IngestionStage.UPLOAD,
                IngestionStage.EXTRACT,
                IngestionStage.EMBED,
                IngestionStage.ANALYZE,
            ],
            progress=0.9,
            activity_log=["Knowledge pack assembled and ready for proposal/apply step"],
        )

        # Auto-apply if requested
        if auto_apply and multiverse_id is not None:
            try:
                mongodb_apply_knowledge_pack(
                    pack_id,
                    ApplyKnowledgePackRequest(
                        multiverse_id=multiverse_id,
                        universe_id=universe_id,
                        proposer=self.agent_id,
                    ),
                )
                proposals = len(axioms) + len(entities) + len(lore_facts) + len(relationship_facts)
                self._update_job(
                    job_id,
                    proposals_generated=proposals,
                    progress=0.95,
                    current_stage=IngestionStage.CANONIZE,
                    stages_completed=[
                        IngestionStage.UPLOAD,
                        IngestionStage.EXTRACT,
                        IngestionStage.EMBED,
                        IngestionStage.ANALYZE,
                        IngestionStage.PROPOSE,
                    ],
                    activity_log=[f"Auto-apply complete: {proposals} proposals generated for CanonKeeper"],
                )
            except Exception as apply_exc:  # noqa: BLE001  # reason: boundary logs and degrades gracefully (in _assemble_and_finalize)
                logger.warning("Auto-apply failed for pack %s (pack is still usable): %s", pack_id, apply_exc)
                self._update_job(
                    job_id,
                    progress=0.95,
                    warnings=[f"Auto-apply failed: {apply_exc}"],
                    activity_log=[f"Auto-apply failed (pack still usable): {apply_exc}"],
                )
        else:
            self._update_job(
                job_id,
                progress=0.95,
                activity_log=["Analysis complete; pack ready for review in the Packs tab"],
            )

        final_status = execution_summary.final_status()
        reused_batches = self._batch_store.reused if self._batch_store is not None else 0
        if reused_batches:
            self._update_job(
                job_id,
                activity_log=[f"Reused {reused_batches} saved analyzer batch(es) from an earlier run"],
            )
        self._update_job(
            job_id,
            next_retry_at=None,
            **execution_summary.as_job_update(),
        )
        if final_status != IngestionStatus.COMPLETED:
            self._update_job(
                job_id,
                status=final_status,
                activity_log=[
                    f"Analysis finished with {execution_summary.failed_batches} failed LLM batch(es); status={final_status.value}"
                ],
                **execution_summary.as_job_update(),
            )

        result = AnalysisRunResult(
            pack_id=pack_id,
            status=final_status,
            total_batches=execution_summary.total_batches,
            succeeded_batches=execution_summary.succeeded_batches,
            failed_batches=execution_summary.failed_batches,
            retried_batches=execution_summary.retried_batches,
            total_attempts=execution_summary.total_attempts,
            current_provider=execution_summary.current_provider,
            current_model=execution_summary.current_model,
            last_error=execution_summary.last_error,
            failed_sections=list(execution_summary.failed_sections),
        )
        self._active_execution_summary = None
        self._active_job_id = None
        self._active_doc_ids = []
        self._batch_store = None
        self._response_cache = None
        self._cancel_seen = False
        return result

    # ------------------------------------------------------------------
    # Chunk retrieval
    # ------------------------------------------------------------------

    async def _retrieve_sections_by_category(
        self,
        source_name: str,
        categories: list[str],
        collection: str = "snippets",
        fallback_queries: list[str] | None = None,
        universe_id: UUID | None = None,
    ) -> list[_SectionDigest]:
        """
        Retrieve Qdrant chunks grouped by section_path into coherent section digests.

        Returns one _SectionDigest per section — heading + combined body text trimmed
        to _MAX_SECTION_WORDS — preserving the narrative and structural context that
        flat batch retrieval loses.  Falls back to semantic search for documents
        ingested before section_path tagging was added.
        """
        from qdrant_client.models import MatchAny

        client = get_qdrant_client()
        await client.ensure_collection(collection)
        qdrant = client.get_client()

        # section_path → {"texts": [(page, idx, text)], "min_page": int, "min_chunk_index": int}
        sections: dict[str, dict[str, Any]] = {}
        seen_texts: set[str] = set()

        # --- Primary: category filter scroll ---
        try:
            cat_must = [
                FieldCondition(key="source_name", match=MatchValue(value=source_name)),
                FieldCondition(key="semantic_category", match=MatchAny(any=categories)),
            ]
            if universe_id is not None:
                # Tenant isolation: never retrieve another universe's chunks.
                cat_must.append(FieldCondition(key="universe_id", match=MatchValue(value=str(universe_id))))
            cat_filter = Filter(
                must=cat_must,
                must_not=[
                    FieldCondition(
                        key="artifact_type",
                        match=MatchAny(any=["chunk_summary", "section_summary", "source_mindscape"]),
                    )
                ],
            )
            matching = await scroll_all(qdrant, collection, cat_filter)
            unique = {str((pt.payload or {}).get("text", "")): pt for pt in matching}
            unique.pop("", None)
            chosen = select_spread(list(unique.values()), _MAX_CATEGORY_CHUNKS)
            log_sample(source_name, "category", len(unique), len(chosen))
            for pt in chosen:
                payload = pt.payload or {}
                text = payload.get("text", "")
                seen_texts.add(text)
                section_path = (
                    payload.get("section_path")
                    or " > ".join(str(h) for h in (payload.get("heading_path") or []) if h)
                    or "General"
                )
                append_section_chunk(
                    sections,
                    section_path=section_path,
                    page=payload.get("page_number") or 0,
                    idx=payload.get("chunk_index") or 0,
                    text=text,
                    chunk_id=payload.get("chunk_id"),
                    semantic_category=payload.get("semantic_category"),
                )
        except Exception as exc:  # noqa: BLE001  # reason: boundary logs and degrades gracefully (in _retrieve_sections_by_category)
            logger.warning("Section retrieval failed for '%s' %s: %s", source_name, categories, exc)

        # --- Fallback: semantic search for untagged documents ---
        if not sections and fallback_queries:
            logger.info(
                "No category-tagged sections for '%s' %s; using fallback semantic search",
                source_name,
                categories,
            )
            for query in fallback_queries:
                try:
                    from monitor_data.retrieval import default_retrieval_service

                    vector = await default_retrieval_service().embed_query(query)
                    fb_must = [FieldCondition(key="source_name", match=MatchValue(value=source_name))]
                    if universe_id is not None:
                        fb_must.append(FieldCondition(key="universe_id", match=MatchValue(value=str(universe_id))))
                    src_filter = Filter(
                        must=fb_must,
                        must_not=[
                            FieldCondition(
                                key="artifact_type",
                                match=MatchAny(any=["chunk_summary", "section_summary", "source_mindscape"]),
                            )
                        ],
                    )
                    hits = await self._search_qdrant_points(
                        qdrant=qdrant,
                        collection=collection,
                        vector=vector,
                        query_filter=src_filter,
                        limit=16,
                    )
                    for scored in hits:
                        payload = scored.payload or {}
                        text = payload.get("text", "")
                        if not text or text in seen_texts:
                            continue
                        seen_texts.add(text)
                        section_path = (
                            payload.get("section_path")
                            or " > ".join(str(h) for h in (payload.get("heading_path") or []) if h)
                            or "General"
                        )
                        page = payload.get("page_number") or 0
                        idx = payload.get("chunk_index") or 0
                        append_section_chunk(
                            sections,
                            section_path=section_path,
                            page=page,
                            idx=idx,
                            text=text,
                            chunk_id=payload.get("chunk_id"),
                            semantic_category=payload.get("semantic_category"),
                        )
                except Exception as exc:  # noqa: BLE001  # reason: boundary logs and degrades gracefully (in _retrieve_sections_by_category)
                    logger.warning("Fallback section search failed for '%s': %s", query, exc)

        # --- Assemble section digests ---
        digests = build_section_digests(sections, max_words=_MAX_SECTION_WORDS)
        if len(digests) >= _MAX_SECTIONS_PER_LAYER:
            logger.warning(
                "Section cap (%d) reached for '%s' %s — some sections may be missing. "
                "Raise _MAX_SECTIONS_PER_LAYER if this source has many sub-sections.",
                _MAX_SECTIONS_PER_LAYER,
                source_name,
                categories,
            )
        return digests[:_MAX_SECTIONS_PER_LAYER]

    async def _retrieve_reference_sections(
        self,
        source_name: str,
        collection: str = "snippets",
        universe_id: UUID | None = None,
    ) -> list[_SectionDigest]:
        """Retrieve table-of-contents, glossary, index, and chapter-map sections.

        TTRPG books often encode the system schema in appendices, glossaries,
        chapter lists, and indexed reference pages rather than in one neat
        "character sheet" chapter. This pass intentionally scans for those
        reference sections so the system-mapping prompts can enumerate
        attributes, skills, powers, and subsystems more completely.
        """
        client = get_qdrant_client()
        await client.ensure_collection(collection)
        qdrant = client.get_client()

        sections: dict[str, dict[str, Any]] = {}

        try:
            ref_must = [FieldCondition(key="source_name", match=MatchValue(value=source_name))]
            if universe_id is not None:
                ref_must.append(FieldCondition(key="universe_id", match=MatchValue(value=str(universe_id))))
            src_filter = Filter(
                must=ref_must,
                must_not=[
                    FieldCondition(
                        key="artifact_type",
                        match=MatchAny(any=["chunk_summary", "section_summary", "source_mindscape"]),
                    )
                ],
            )
            matching = await scroll_all(qdrant, collection, src_filter)
            unique: dict[str, Any] = {}
            for pt in matching:
                payload = pt.payload or {}
                text = payload.get("text", "")
                section_path = (
                    payload.get("section_path")
                    or " > ".join(str(h) for h in (payload.get("heading_path") or []) if h)
                    or "General"
                )
                heading_blob = f"{section_path}\n{text[:500]}".lower()
                is_reference = any(
                    keyword in heading_blob for keyword in _REFERENCE_SECTION_KEYWORDS
                ) or _REFERENCE_SECTION_RE.search(heading_blob)
                if text and is_reference:
                    unique[text] = (pt, section_path)
            by_point = {id(pt): path for pt, path in unique.values()}
            chosen = select_spread([pt for pt, _ in unique.values()], _MAX_CATEGORY_CHUNKS)
            log_sample(source_name, "reference", len(unique), len(chosen))
            for pt in chosen:
                payload = pt.payload or {}
                append_section_chunk(
                    sections,
                    section_path=by_point[id(pt)],
                    page=payload.get("page_number") or 0,
                    idx=payload.get("chunk_index") or 0,
                    text=payload.get("text", ""),
                    chunk_id=payload.get("chunk_id"),
                    semantic_category=payload.get("semantic_category"),
                )
        except Exception as exc:  # noqa: BLE001  # reason: boundary logs and degrades gracefully (in _retrieve_reference_sections)
            logger.warning("Reference section retrieval failed for '%s': %s", source_name, exc)

        digests = build_section_digests(sections, max_words=_MAX_SECTION_WORDS)
        return digests[:_MAX_REFERENCE_SECTIONS]

    # ------------------------------------------------------------------
    # DSPy extraction helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _format_section_context(section: _SectionDigest) -> str:
        """Format a section digest as a labelled heading + body for the DSPy prompt."""
        return format_section_context(section)

    # ------------------------------------------------------------------
    # Section classification — filter metadata before extraction
    # ------------------------------------------------------------------

    async def _classify_and_filter_sections(
        self,
        sections: list[_SectionDigest],
        source_name: str,
    ) -> list[_SectionDigest]:
        """
        Classify sections using a single LLM call and return only game_content sections.

        Sends section headings + short previews (not full text) to the classifier,
        which is cheap and fast.  Sections classified as metadata, index, or
        front_matter are filtered out.
        """
        if not sections:
            return []

        # Classify in batches of _CLASSIFIER_BATCH_SIZE so each call stays within
        # ~2.5K tokens and completes within MONITOR_LLM_TIMEOUT on slow providers.
        classifications: dict[int, str] = {}  # 1-based global index → label

        n_batches = (len(sections) + _CLASSIFIER_BATCH_SIZE - 1) // _CLASSIFIER_BATCH_SIZE
        for batch_num, batch_start in enumerate(range(0, len(sections), _CLASSIFIER_BATCH_SIZE), 1):
            batch = sections[batch_start : batch_start + _CLASSIFIER_BATCH_SIZE]

            preview_lines = []
            for local_i, section in enumerate(batch, 1):
                heading = section.section_path or "General"
                preview = section.text[:120].replace("\n", " ")
                preview_lines.append(f"{local_i}. [{heading}] {preview}...")

            section_list = "\n".join(preview_lines)

            try:
                result = await self._call_module(
                    self._section_classifier,
                    stage="section_classification",
                    batch_id=f"{batch_num}/{n_batches}",
                    section_list=section_list,
                    source_name=source_name,
                )
                batch_classifications = parse_section_classifications(result.classification_reasoning)
                for local_i, label in batch_classifications.items():
                    classifications[batch_start + local_i] = label
                logger.info(
                    "Section classifier batch %d/%d: classified %d sections",
                    batch_num,
                    n_batches,
                    len(batch_classifications),
                )
            except (TimeoutError, Exception) as exc:  # noqa: BLE001  # reason: boundary logs and degrades gracefully (in _classify_and_filter_sections)
                logger.warning(
                    "Section classification failed for batch %d/%d of '%s': %s — keeping these sections",
                    batch_num,
                    n_batches,
                    source_name,
                    exc,
                )

        # Keep only game_content sections (default for unclassified = keep)
        filtered: list[_SectionDigest] = []
        for i, section in enumerate(sections, 1):
            classification = classifications.get(i, "game_content")
            if classification == "game_content":
                filtered.append(section)
            else:
                logger.info(
                    "Filtered section %d '%s' as %s",
                    i,
                    section.section_path,
                    classification,
                )

        return filtered

    # ------------------------------------------------------------------
    # Batched extraction — multiple sections per LLM call
    # ------------------------------------------------------------------

    async def _recorded_section_batch(
        self,
        batch: Sequence[_SectionDigest],
        call: Callable[[Sequence[_SectionDigest]], Any],
        *,
        stage: str,
    ) -> list[Any] | None:
        """Run one section batch through the coverage/refusal splitter (I-17, I-2).

        Refusals split via the shared Part C helper, truncated or partial
        replies split and retry only the uncovered sections, and anything that
        still cannot be processed reaches the job's ``failed_sections`` with
        its section id and the reason — never a silent drop. ``None`` means the
        whole batch failed unrecoverably (already recorded); cancellation
        propagates so no further model call is made.
        """

        def _id(section: _SectionDigest) -> str:
            return section.section_path or "General"

        try:
            outcome = await run_covered_batch(batch, call, id_of=_id)
        except AnalysisCancelledError:
            raise
        except Exception as exc:  # noqa: BLE001  # reason: boundary records the failure on the job, then continues
            logger.warning("%s batch failed for %d section(s): %s", stage, len(batch), exc)
            if self._active_execution_summary is not None:
                for section in batch:
                    self._active_execution_summary.record_section_failure(
                        section_path=_id(section),
                        stage=stage,
                        reason=f"{type(exc).__name__}: {exc}",
                    )
            return None
        for held in outcome.held:
            logger.warning("%s held section %s: %s", stage, held.id, held.reason)
            if self._active_execution_summary is not None:
                self._active_execution_summary.record_section_failure(
                    section_path=held.id,
                    stage=stage,
                    reason=held.reason,
                )
        return outcome.results

    async def _batched_extract_all(
        self,
        sections: list[_SectionDigest],
        source_name: str,
        include_axioms: bool,
        include_entities: bool,
        include_lore: bool,
        source_profile_context: str = "",
        source_profile: EmbeddedSourceProfile | None = None,
    ) -> tuple[list[ExtractedAxiom], list[ExtractedEntityArchetype], list[ExtractedLoreFact]]:
        """
        Extract axioms, entities, and lore facts from sections using parallel batched LLM calls.

        Batches are planned by word budget (``MONITOR_ANALYZER_BATCH_WORDS`` /
        ``MONITOR_ANALYZER_BATCH_SECTIONS``, I-17 task 13) and every reply is
        verified to cover the sections it was sent: a refusal splits via the
        shared Part C helper, a truncated or partial reply splits and retries
        only what is missing, and anything still uncovered reaches the job as a
        held item. Finished batches are saved on the document so a rescan or
        resume with the same settings does not pay for them again (I-17 task 14).

        When a source_profile is supplied, sections are pre-ranked by profile relevance
        so the batches most likely to yield high-quality axioms, entities, and lore facts
        are processed first (and any early-exit / sampling logic benefits from the ordering).
        """
        all_axioms: list[ExtractedAxiom] = []
        all_entities: list[ExtractedEntityArchetype] = []
        all_lore: list[ExtractedLoreFact] = []

        if not sections:
            return all_axioms, all_entities, all_lore

        # Re-rank sections by profile signal density before batching.
        if source_profile is not None:
            sections = rank_sections_with_profile(sections, source_profile)

        max_words = batch_words()
        max_sections = batch_sections()
        batches = _plan_section_batches(sections)

        n_batches = len(batches)
        logger.info(
            "Batched extraction: %d sections → %d batches (≤%d words, ≤%d sections, concurrency=%d)",
            len(sections),
            n_batches,
            max_words,
            max_sections,
            _EXTRACTION_CONCURRENCY,
        )

        # Semaphore caps concurrent LLM calls to avoid provider rate-limits.
        sem = asyncio.Semaphore(_EXTRACTION_CONCURRENCY)

        async def _run_batch(batch_idx: int, batch: list[_SectionDigest]) -> list[Any] | None:
            async with sem:

                async def _call(items: Sequence[_SectionDigest]) -> Any:
                    sections_context = "\n\n---SECTION---\n\n".join(self._format_section_context(s) for s in items)
                    return await self._call_module(
                        self._batched_extractor,
                        stage="batched_extraction",
                        batch_id=f"{batch_idx + 1}/{n_batches}",
                        sections_context=sections_context,
                        source_name=source_name,
                        known_graph_context="",
                        source_profile_context=source_profile_context,
                    )

                results = await self._recorded_section_batch(batch, _call, stage="batched_extraction")
                if results is not None:
                    logger.info("Batch %d/%d complete", batch_idx + 1, n_batches)
                return results

        # Fire all batches concurrently
        batch_results = list(await asyncio.gather(*[_run_batch(i, b) for i, b in enumerate(batches)]))

        # Collect typed results from all batches (one entry per successful sub-batch)
        for batch_result in batch_results:
            if not batch_result:
                continue
            for result in batch_result:
                if include_axioms:
                    all_axioms.extend(result.axioms or [])
                if include_entities:
                    all_entities.extend(result.entities or [])
                if include_lore:
                    all_lore.extend(result.lore_facts or [])

        logger.info(
            "Parallel extraction complete: %d axioms, %d entities, %d lore (pre-merge)",
            len(all_axioms),
            len(all_entities),
            len(all_lore),
        )

        return all_axioms, merge_entity_archetypes(all_entities), all_lore

    def _materialize_container_entities(
        self,
        entities: list[ExtractedEntityArchetype],
        source_name: str,
    ) -> tuple[list[ExtractedEntityArchetype], int]:
        """Create generic named parent/container entities from child hierarchy hints."""
        return materialize_container_entities(entities, source_name)

    def _materialize_social_entities_and_relationships(
        self,
        entities: list[ExtractedEntityArchetype],
        source_name: str,
    ) -> tuple[list[ExtractedEntityArchetype], list[ExtractedRelationship], int]:
        """Create missing social/institutional entities and explicit membership links from traits."""
        return materialize_social_entities_and_relationships(entities, source_name)

    @staticmethod
    def _dedupe_relationships(
        relationships: list[ExtractedRelationship],
    ) -> list[ExtractedRelationship]:
        """Remove duplicate relationships while preserving the first-seen order."""
        return dedupe_relationships(relationships)

    @staticmethod
    def _build_graph_snapshot(
        entities: dict[str, ExtractedEntityArchetype],
        relationships: list[ExtractedRelationship],
        *,
        max_nodes: int = 40,
        max_edges: int = 30,
    ) -> str:
        """Build a compact Cypher-style snapshot of the known graph for context injection."""
        return build_graph_snapshot(
            entities,
            relationships,
            max_nodes=max_nodes,
            max_edges=max_edges,
        )

    async def _synthesize_source_profile(
        self,
        source_name: str,
        sections: list[_SectionDigest],
        reference_sections: list[_SectionDigest],
        source_kind: str,
    ) -> EmbeddedSourceProfile | None:
        """Synthesize a structured source profile before deep extraction begins."""
        if not sections and not reference_sections:
            return None

        seed_profile = build_source_profile_seed(
            source_name,
            sections,
            reference_sections,
            source_kind=source_kind,
        )

        representative_sections = "\n\n---SECTION---\n\n".join(
            self._format_section_context(section) for section in (sections[:6] or reference_sections[:6])
        )
        heading_paths = (
            "\n".join(
                f"- {section.section_path}"
                for section in [*reference_sections[:10], *sections[:12]]
                if section.section_path
            )
            or "- General"
        )
        reference_signals = (
            "\n\n---REFERENCE---\n\n".join(self._format_section_context(section) for section in reference_sections[:8])
            or "None"
        )

        synthesized: EmbeddedSourceProfile | None = None
        try:
            result = await self._call_module(
                self._source_profiler,
                stage="source_profile_synthesis",
                representative_sections=representative_sections or "None",
                heading_paths=heading_paths,
                reference_signals=reference_signals,
                source_name=source_name,
                draft_profile_context=seed_profile.model_dump_json(indent=2),
            )
            synthesized = parse_source_profile(getattr(result, "profile_json", ""))
        except Exception as exc:  # noqa: BLE001  # reason: boundary logs and degrades gracefully (in _synthesize_source_profile)
            logger.warning("Source profile synthesis failed for '%s': %s", source_name, exc)

        profile = merge_source_profiles(seed_profile, synthesized)
        if not any(
            [
                profile.system_name,
                profile.taxonomy_containers,
                profile.lore_domains,
                (profile.coverage_summary or "").strip(),
            ]
        ):
            return None
        return profile

    async def synthesize_mindscape(
        self,
        *,
        sections: list[_SectionDigest],
        source_name: str,
        pack_id: UUID | str,
    ) -> SourceMindscapeArtifact:
        """
        Generate section summaries and a source-level semantic frame.
        Persists artifacts to the KnowledgePack and returns the SourceMindscapeArtifact.

        Section summaries are batched (``MONITOR_ANALYZER_SUMMARY_BATCH`` per
        call, I-17 task 12) with the same refusal/coverage splitting as
        extraction. When the document already has a stored decomposition tree,
        the summaries are skipped entirely — the tree already gives the later
        stages their structure.
        """
        global_synthesizer = SourceMindscapeSynthesisModule()

        section_inputs = build_section_summary_inputs(
            [
                {
                    "heading_path": s.section_path.split(" > "),
                    "text": s.text,
                    "chunk_ids": getattr(s, "chunk_ids", []),
                    "semantic_category": getattr(s, "semantic_category", None),
                }
                for s in sections
            ]
        )
        chunk_summary_artifacts = build_chunk_summary_artifacts(sections)
        section_summary_artifacts: list[SectionSummaryArtifact] = []
        formatted_section_summaries: list[str] = []

        def _artifact_for(inp: dict[str, Any], summary_text: str) -> SectionSummaryArtifact:
            return SectionSummaryArtifact(
                section_key=inp["heading_path"].replace(" > ", "_").lower(),
                heading_path=inp["heading_path"].split(" > "),
                chunk_ids=list(inp.get("chunk_ids", []) or []),
                summary=summary_text or inp.get("section_text", "")[:280],
                confidence=0.8 if summary_text else 0.55,
                semantic_category=inp.get("semantic_category"),
            )

        tree_present = bool(section_inputs) and self._decomposition_tree_present()
        if tree_present:
            # I-17 task 12: no summary call — the stored decomposition tree
            # already gives the later stages what they need.
            logger.info(
                "Section summaries skipped for '%s': decomposition tree present (%d sections)",
                source_name,
                len(section_inputs),
            )
        elif section_inputs and summary_batch() <= 1:
            # Pre-phase behaviour, reachable with MONITOR_ANALYZER_SUMMARY_BATCH=1:
            # exactly one call per section.
            section_summarizer = SectionSummaryModule()
            for inp in section_inputs:
                try:
                    result = await self._call_module(
                        section_summarizer,
                        stage="section_summary",
                        heading_path=inp["heading_path"],
                        section_text=inp["section_text"],
                    )
                    summary_text = getattr(result, "summary", "") or ""
                except AnalysisCancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001  # reason: one failed section falls back to its text
                    logger.warning("Section summary failed for '%s': %s", inp["heading_path"], exc)
                    summary_text = ""
                section_summary_artifacts.append(_artifact_for(inp, summary_text))
                if summary_text:
                    formatted_section_summaries.append(f"{inp['heading_path']}: {summary_text}")
        elif section_inputs:
            collected: dict[str, Any] = {}
            batch_size = summary_batch()
            for start in range(0, len(section_inputs), batch_size):
                batch = section_inputs[start : start + batch_size]

                async def _call(items: Sequence[dict[str, Any]]) -> Any:
                    sections_context = "\n\n---SECTION---\n\n".join(
                        f"# Section: {item['heading_path']}\n\n{item['section_text']}" for item in items
                    )
                    return await self._call_module(
                        BatchedSectionSummaryModule(),
                        stage="section_summary",
                        sections_context=sections_context,
                        source_name=source_name,
                    )

                def _covered(prediction: Any, items: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
                    found = {
                        str(getattr(entry, "heading_path", "") or "").strip().casefold()
                        for entry in (getattr(prediction, "summaries", None) or [])
                    }
                    return [item for item in items if str(item["heading_path"]).strip().casefold() in found]

                def _id(item: dict[str, Any]) -> str:
                    return str(item["heading_path"])

                try:
                    outcome = await run_covered_batch(batch, _call, id_of=_id, covered_by=_covered)
                except AnalysisCancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001  # reason: a failed batch falls back to section text, recorded
                    logger.warning("Section summary batch failed for %d section(s): %s", len(batch), exc)
                    if self._active_execution_summary is not None:
                        for item in batch:
                            self._active_execution_summary.record_section_failure(
                                section_path=_id(item),
                                stage="section_summary",
                                reason=f"{type(exc).__name__}: {exc}",
                            )
                    continue
                for held in outcome.held:
                    logger.warning("Section summary held '%s': %s", held.id, held.reason)
                    if self._active_execution_summary is not None:
                        self._active_execution_summary.record_section_failure(
                            section_path=held.id,
                            stage="section_summary",
                            reason=held.reason,
                        )
                for prediction in outcome.results:
                    for entry in getattr(prediction, "summaries", None) or []:
                        collected[str(getattr(entry, "heading_path", "") or "").strip().casefold()] = entry

            for inp in section_inputs:
                entry = collected.get(str(inp["heading_path"]).strip().casefold())
                summary_text = (getattr(entry, "summary", "") or "") if entry is not None else ""
                section_summary_artifacts.append(_artifact_for(inp, summary_text))
                if summary_text:
                    formatted_section_summaries.append(f"{inp['heading_path']}: {summary_text}")

        mindscape: SourceMindscapeArtifact
        if tree_present:
            mindscape = SourceMindscapeArtifact(
                source_name=source_name,
                summary="",
                themes=[],
                taxonomy_hints=[],
                system_name=None,
                confidence=0.0,
            )
        else:
            try:
                global_result = await self._call_module(
                    global_synthesizer,
                    stage="mindscape_synthesis",
                    section_summaries="\n".join(formatted_section_summaries),
                    source_name=source_name,
                )
                mindscape = SourceMindscapeArtifact(
                    source_name=source_name,
                    summary=getattr(global_result, "global_summary", "") or "",
                    themes=getattr(global_result, "themes", []) or [],
                    taxonomy_hints=getattr(global_result, "taxonomy_hints", []) or [],
                    system_name=getattr(global_result, "system_name", None),
                    confidence=0.85,
                )
            except AnalysisCancelledError:
                raise
            except Exception as exc:  # noqa: BLE001  # reason: boundary logs and degrades gracefully (in synthesize_mindscape)
                logger.warning("Mindscape synthesis failed for '%s': %s", source_name, exc)
                mindscape = SourceMindscapeArtifact(
                    source_name=source_name,
                    summary="",
                    themes=[],
                    taxonomy_hints=[],
                    system_name=None,
                    confidence=0.0,
                )

        persist_mindscape_artifacts(
            pack_id=str(pack_id),
            chunk_summaries=chunk_summary_artifacts,
            section_summaries=section_summary_artifacts,
            mindscape=mindscape,
            mongo_client=None,
        )

        try:
            await self._project_mindscape_to_qdrant(
                source_name=source_name,
                chunk_summaries=chunk_summary_artifacts,
                section_summaries=section_summary_artifacts,
                mindscape=mindscape,
            )
        except AnalysisCancelledError:
            raise
        except Exception as exc:  # noqa: BLE001  # reason: boundary logs and degrades gracefully (in synthesize_mindscape)
            logger.warning("Qdrant mindscape projection failed for '%s': %s", source_name, exc)

        return mindscape

    async def _project_mindscape_to_qdrant(
        self,
        *,
        source_name: str,
        chunk_summaries: list[Any],
        section_summaries: list[Any],
        mindscape: Any | None,
        collection: str = "snippets",
    ) -> None:
        """Delegate to standalone mindscape projection function."""
        await project_mindscape_to_qdrant(
            source_name=source_name,
            chunk_summaries=chunk_summaries,
            section_summaries=section_summaries,
            mindscape=mindscape,
            collection=collection,
        )

    async def _detect_game_system(
        self,
        chunks: list[str],
        source_name: str,
        source_profile_context: str = "",
    ) -> tuple[bool, str | None]:
        """Return (is_game_system, system_name) using a flat sample of chunks."""
        if not chunks:
            return False, None

        sample = self._chunks_to_prompt(chunks[:_DETECTION_SAMPLE_SIZE])
        try:
            result = await self._call_module(
                self._game_detector,
                stage="game_detection",
                source_chunks=sample,
                source_name=source_name,
                source_profile_context=source_profile_context,
            )
        except TimeoutError:
            logger.warning("Game system detection timed out — assuming not a game system")
            return False, None
        reasoning = result.game_system_reasoning or ""

        is_game = "IS_GAME_SYSTEM:YES" in reasoning.upper()
        system_name: str | None = None
        m = re.search(r"SYSTEM_NAME:([^\|]+)", reasoning, re.IGNORECASE)
        if m:
            system_name = m.group(1).strip()
            if system_name.lower() in ("unknown", "n/a", "none", ""):
                system_name = None

        return is_game, system_name

    async def _extract_tone_profiles(
        self,
        sections: list[_SectionDigest],
        source_name: str,
    ) -> list[ExtractedToneProfile]:
        """Extract narrative tone profiles."""
        if not sections:
            return []

        sem = asyncio.Semaphore(_EXTRACTION_CONCURRENCY)

        async def _extract_one(section: _SectionDigest) -> list[ExtractedToneProfile]:
            context = self._format_section_context(section)
            async with sem:
                try:
                    result = await self._call_module(
                        self._tone_extractor,
                        stage="tone_extraction",
                        batch_id=section.section_path[:80],
                        section_context=context,
                        source_name=source_name,
                    )
                    return result.tone_profiles or []
                except Exception as exc:  # noqa: BLE001  # reason: boundary logs and degrades gracefully (in _extract_one)
                    logger.warning(
                        "Tone extraction failed for section '%s': %s",
                        section.section_path,
                        exc,
                    )
                    return []

        batches = await asyncio.gather(*[_extract_one(s) for s in sections])
        all_profiles: list[ExtractedToneProfile] = []
        for batch in batches:
            all_profiles.extend(batch)
        return dedupe_named_items(all_profiles)

    async def _extract_character_profiles(
        self,
        sections: list[_SectionDigest],
        source_name: str,
    ) -> list[ExtractedCharacterProfile]:
        """Extract character narrative profiles."""
        if not sections:
            return []

        sem = asyncio.Semaphore(_EXTRACTION_CONCURRENCY)

        async def _extract_one(section: _SectionDigest) -> list[ExtractedCharacterProfile]:
            context = self._format_section_context(section)
            async with sem:
                try:
                    result = await self._call_module(
                        self._character_profile_extractor,
                        stage="character_profile_extraction",
                        batch_id=section.section_path[:80],
                        section_context=context,
                        source_name=source_name,
                    )
                    return result.character_profiles or []
                except Exception as exc:  # noqa: BLE001  # reason: boundary logs and degrades gracefully (in _extract_one)
                    logger.warning(
                        "Character profile extraction failed for section '%s': %s",
                        section.section_path,
                        exc,
                    )
                    return []

        batches = await asyncio.gather(*[_extract_one(s) for s in sections])
        all_profiles: list[ExtractedCharacterProfile] = []
        for batch in batches:
            all_profiles.extend(batch)
        return dedupe_named_items(all_profiles)

    async def _extract_generation_templates(
        self,
        sections: list[_SectionDigest],
        source_name: str,
        known_entities: str = "",
    ) -> list[ExtractedGenerationTemplate]:
        """Extract NPC generation recipes."""
        if not sections:
            return []

        sem = asyncio.Semaphore(_EXTRACTION_CONCURRENCY)

        async def _extract_one(section: _SectionDigest) -> list[ExtractedGenerationTemplate]:
            context = self._format_section_context(section)
            async with sem:
                try:
                    result = await self._call_module(
                        self._generation_template_extractor,
                        stage="generation_template_extraction",
                        batch_id=section.section_path[:80],
                        section_context=context,
                        source_name=source_name,
                        known_entities=known_entities,
                    )
                    return result.generation_templates or []
                except Exception as exc:  # noqa: BLE001  # reason: boundary logs and degrades gracefully (in _extract_one)
                    logger.warning(
                        "Generation template extraction failed for section '%s': %s",
                        section.section_path,
                        exc,
                    )
                    return []

        batches = await asyncio.gather(*[_extract_one(s) for s in sections])
        all_templates: list[ExtractedGenerationTemplate] = []
        for batch in batches:
            all_templates.extend(batch)
        return dedupe_named_items(all_templates)

    async def _extract_plot_threads(
        self,
        sections: list[_SectionDigest],
        source_name: str,
    ) -> list[ExtractedPlotThread]:
        """Extract dangling plot threads (promises, threats, mysteries, etc.)."""
        if not sections:
            return []

        sem = asyncio.Semaphore(_EXTRACTION_CONCURRENCY)

        async def _extract_one(section: _SectionDigest) -> list[ExtractedPlotThread]:
            context = self._format_section_context(section)
            async with sem:
                try:
                    result = await self._call_module(
                        self._plot_thread_extractor,
                        stage="plot_thread_extraction",
                        batch_id=section.section_path[:80],
                        section_context=context,
                        source_name=source_name,
                    )
                    return result.plot_threads or []
                except Exception as exc:  # noqa: BLE001  # reason: boundary logs and degrades gracefully (in _extract_one)
                    logger.warning(
                        "Plot thread extraction failed for section '%s': %s",
                        section.section_path,
                        exc,
                    )
                    return []

        batches = await asyncio.gather(*[_extract_one(s) for s in sections])
        all_threads: list[ExtractedPlotThread] = []
        for batch in batches:
            all_threads.extend(batch)
        # Dedupe by title (plot threads use 'title' not 'name')
        seen_titles: set[str] = set()
        unique: list[ExtractedPlotThread] = []
        for t in all_threads:
            key = t.title.strip().lower()
            if key and key not in seen_titles:
                seen_titles.add(key)
                unique.append(t)
        return unique

    async def _extract_game_rules(
        self,
        sections: list[_SectionDigest],
        system_name: str,
        source_profile_context: str = "",
    ) -> list[dict[str, Any]]:
        """Extract game rules — parallel LLM calls bounded by _EXTRACTION_CONCURRENCY."""
        if not sections:
            return []

        sem = asyncio.Semaphore(_EXTRACTION_CONCURRENCY)

        async def _extract_one(section: _SectionDigest) -> list[dict[str, Any]]:
            context = self._format_section_context(section)
            async with sem:
                try:
                    result = await self._call_module(
                        self._rule_extractor,
                        stage="game_rule_extraction",
                        batch_id=section.section_path[:80],
                        section_context=context,
                        system_name=system_name,
                        source_profile_context=source_profile_context,
                    )
                    return result.rules or []
                except Exception as exc:  # noqa: BLE001  # reason: boundary logs and degrades gracefully (in _extract_one)
                    logger.warning(
                        "Rule extraction failed for section '%s': %s",
                        section.section_path,
                        exc,
                    )
                    if self._active_execution_summary is not None:
                        self._active_execution_summary.record_section_failure(
                            section_path=section.section_path,
                            stage="game_rule_extraction",
                            reason=f"{type(exc).__name__}: {exc}",
                        )
                    return []

        batches = await asyncio.gather(*[_extract_one(s) for s in sections])
        rules: list[dict[str, Any]] = []
        for batch in batches:
            rules.extend(batch)
        return rules

    @staticmethod
    def _system_section_score(section: _SectionDigest) -> int:
        """Heuristically rank sections that are likely to define the system schema."""
        return system_section_score(section)

    async def _extract_character_sheet(
        self,
        sections: list[_SectionDigest],
        system_name: str,
        source_profile_context: str = "",
    ) -> dict[str, Any]:
        """Extract character sheet structure using focused per-section and synthesis passes."""
        if not sections:
            logger.warning(
                "Character sheet extraction for '%s' got zero candidate sections — "
                "returning an all-empty result. This is a total miss, not a partial "
                "one; save_game_system will flag the resulting document needs_review.",
                system_name,
            )
            return {
                "attributes": [],
                "skills": [],
                "resources": [],
                "powers": [],
                "subsystems": [],
                "core_mechanic": {},
                "resolution_mechanics": [],
            }

        focus_sections = prioritize_schema_sections(
            sections,
            limit=max(_SYSTEM_SCHEMA_SECTION_LIMIT, 1),
        )

        sem = asyncio.Semaphore(_EXTRACTION_CONCURRENCY)

        async def _extract_one(section: _SectionDigest) -> dict[str, Any]:
            context = self._format_section_context(section)
            async with sem:
                try:
                    result = await self._call_module(
                        self._charsheet_extractor,
                        stage="character_sheet_extraction",
                        batch_id=section.section_path[:80],
                        section_context=context,
                        system_name=system_name,
                        source_profile_context=source_profile_context,
                    )
                    return {
                        "attributes": result.attributes or [],
                        "skills": result.skills or [],
                        "resources": result.resources or [],
                        "conditions": result.conditions or [],
                        "scenery_rules": result.scenery_rules or [],
                        "core_mechanic": result.core_mechanic,
                        "resolution_mechanics": result.resolution_mechanics or [],
                    }
                except Exception as exc:  # noqa: BLE001  # reason: boundary logs and degrades gracefully (in _extract_one)
                    logger.warning(
                        "Character sheet extraction failed for section '%s': %s",
                        section.section_path,
                        exc,
                    )
                    return {}

        parsed_results: list[dict[str, Any]] = [heuristic_extract_character_sheet_sections(focus_sections, system_name)]
        parsed_results.extend(await asyncio.gather(*[_extract_one(s) for s in focus_sections]))

        if len(focus_sections) > 1:
            combined_context = "\n\n---SECTION---\n\n".join(
                self._format_section_context(section) for section in focus_sections[:_SYSTEM_SCHEMA_SECTION_LIMIT]
            )
            try:
                synthesis_result = await self._call_module(
                    self._charsheet_extractor,
                    stage="character_sheet_synthesis",
                    batch_id="combined",
                    section_context=combined_context,
                    system_name=system_name,
                    source_profile_context=source_profile_context,
                )
                parsed_results.append(
                    {
                        "attributes": synthesis_result.attributes or [],
                        "skills": synthesis_result.skills or [],
                        "resources": synthesis_result.resources or [],
                        "conditions": synthesis_result.conditions or [],
                        "scenery_rules": synthesis_result.scenery_rules or [],
                        "core_mechanic": synthesis_result.core_mechanic,
                        "resolution_mechanics": synthesis_result.resolution_mechanics or [],
                    }
                )
            except Exception as exc:  # noqa: BLE001  # reason: boundary logs and degrades gracefully (in _extract_one)
                logger.warning(
                    "Character sheet synthesis pass failed for '%s': %s",
                    system_name,
                    exc,
                )

        all_attrs: list[dict[str, Any]] = []
        all_skills: list[dict[str, Any]] = []
        all_resources: list[dict[str, Any]] = []
        all_powers: list[dict[str, Any]] = []
        all_subsystems: list[dict[str, Any]] = []
        all_resolutions: list[dict[str, Any]] = []
        core_mechanic: dict[str, Any] = {}

        for parsed in parsed_results:
            if not parsed:
                continue
            all_attrs.extend(parsed.get("attributes", []))
            all_skills.extend(parsed.get("skills", []))
            all_resources.extend(parsed.get("resources", []))
            all_powers.extend(parsed.get("powers", []))
            all_subsystems.extend(parsed.get("subsystems", []))
            all_resolutions.extend(parsed.get("resolution_mechanics", []))
            if not core_mechanic and parsed.get("core_mechanic"):
                core_mechanic = parsed["core_mechanic"]

        return {
            "attributes": dedupe_named_items(all_attrs),
            "skills": dedupe_named_items(all_skills),
            "resources": dedupe_named_items(all_resources),
            "powers": dedupe_named_items(all_powers),
            "subsystems": dedupe_named_items(all_subsystems),
            "core_mechanic": core_mechanic,
            "resolution_mechanics": all_resolutions,
        }

    # ------------------------------------------------------------------
    # Character creation procedure extraction
    # ------------------------------------------------------------------

    async def _extract_creation_procedure(
        self,
        sections: list[_SectionDigest],
        system_name: str,
        source_profile_context: str = "",
    ) -> dict[str, Any]:
        """Extract character creation procedure (steps, ability gen, backgrounds, advancement)."""
        if not sections:
            return {}

        focus_sections = prioritize_schema_sections(
            sections,
            limit=max(_SYSTEM_SCHEMA_SECTION_LIMIT, 1),
        )

        combined_context = "\n\n---SECTION---\n\n".join(
            self._format_section_context(section) for section in focus_sections[:_SYSTEM_SCHEMA_SECTION_LIMIT]
        )

        try:
            result = await self._call_module(
                self._creation_proc_extractor,
                stage="creation_procedure_extraction",
                batch_id="combined",
                section_context=combined_context,
                system_name=system_name,
                source_profile_context=source_profile_context,
            )
            return {"steps": result.steps or []}
        except Exception as exc:  # noqa: BLE001  # reason: boundary logs and degrades gracefully (in _extract_creation_procedure)
            logger.warning(
                "Creation procedure extraction failed for '%s': %s",
                system_name,
                exc,
            )
            return {}

    # ------------------------------------------------------------------
    # NPC extraction
    # ------------------------------------------------------------------

    async def _extract_creation_logic(
        self,
        steps: list[dict[str, Any]],
        known_entities: str,
    ) -> list[CreationLogicStep]:
        """Synthesize actionable logic from text creation steps."""
        if not steps:
            return []

        # Convert steps to a readable prompt string. Production callers pass
        # DSPy CreationStep Pydantic models (attribute access); tests and
        # some legacy ingest paths pass plain dicts. Accept either shape.
        def _get(s: Any, key: str, default: str = "") -> str:
            if isinstance(s, dict):
                return s.get(key, default)  # type: ignore[no-any-return]
            return getattr(s, key, default)

        steps_str = "\n".join(
            f"STEP {_get(s, 'step_number', '?')}: {_get(s, 'title', '')} - {_get(s, 'instructions', '')}" for s in steps
        )

        try:
            result = await self._call_module(
                self._creation_logic_synthesizer,
                stage="creation_logic_synthesis",
                creation_steps=steps_str,
                known_entities=known_entities,
            )
            return result.logic_steps or []
        except Exception as exc:  # noqa: BLE001  # reason: boundary logs and degrades gracefully (in _get)
            logger.warning("Creation logic synthesis failed: %s", exc)
            return []

    async def _extract_npc_data(
        self,
        sections: list[_SectionDigest],
        system_name: str,
        core_mechanic_hint: dict[str, Any] | None = None,
        source_profile_context: str = "",
    ) -> dict[str, Any]:
        """Extract NPC stat blocks and NPC creation rules from bestiary/enemy sections."""
        if not sections:
            return {"stat_blocks": [], "creation_rules": None}

        focus_sections = prioritize_schema_sections(
            sections,
            limit=max(_SYSTEM_SCHEMA_SECTION_LIMIT, 1),
        )

        combined_context = "\n\n---SECTION---\n\n".join(
            self._format_section_context(section) for section in focus_sections[:_SYSTEM_SCHEMA_SECTION_LIMIT]
        )

        cm_hint = core_mechanic_hint or {}
        # CoreMechanic is a Pydantic model returned by DSPy, not a dict.
        cm_type = getattr(cm_hint, "type", None) or "unknown"
        cm_success = getattr(cm_hint, "success_type", None) or "unknown"
        system_context = f"Core mechanic type: {cm_type}, success_type: {cm_success}"

        try:
            result = await self._call_module(
                self._npc_extractor,
                stage="npc_extraction",
                batch_id="combined",
                system_name=system_name,
                system_context=system_context,
                source_profile_context=source_profile_context,
                text_chunks=combined_context,
            )
            return {
                "stat_blocks": result.stat_blocks or [],
                "creation_rules": result.creation_rules,
            }
        except Exception as exc:  # noqa: BLE001  # reason: boundary logs and degrades gracefully (in _extract_npc_data)
            logger.warning(
                "NPC extraction failed for '%s': %s",
                system_name,
                exc,
            )
            return {"stat_blocks": [], "creation_rules": None}

    # ------------------------------------------------------------------
    # Random table extraction
    # ------------------------------------------------------------------

    async def _extract_random_tables(
        self,
        sections: list[_SectionDigest],
        source_name: str,
    ) -> list[ExtractedRandomTable]:
        """Extract structured random tables from identified table sections."""
        if not sections:
            return []

        # Table extraction can be very token-intensive if many tables exist.
        # Batched by the same word budget as general extraction (I-17).
        sem = asyncio.Semaphore(_EXTRACTION_CONCURRENCY)

        async def _call(items: Sequence[_SectionDigest]) -> list[ExtractedRandomTable]:
            combined_context = "\n\n---SECTION---\n\n".join(self._format_section_context(s) for s in items)
            async with sem:
                result = await self._call_module(
                    self._table_extractor,
                    stage="random_table_extraction",
                    batch_id=f"{len(items)}-sections",
                    section_context=combined_context,
                    source_name=source_name,
                )
            return result.random_tables or []

        all_tables: list[ExtractedRandomTable] = []
        for batch in _plan_section_batches(sections):
            results = await self._recorded_section_batch(batch, _call, stage="random_table_extraction")
            for chunk in results or []:
                all_tables.extend(chunk)

        return dedupe_named_items(all_tables)

    async def _extract_agendas(
        self,
        sections: list[_SectionDigest],
        source_name: str,
    ) -> list[ExtractedAgenda]:
        """Extract faction agendas and clocks."""
        if not sections:
            return []

        sem = asyncio.Semaphore(_EXTRACTION_CONCURRENCY)

        async def _call(items: Sequence[_SectionDigest]) -> list[ExtractedAgenda]:
            combined_context = "\n\n---SECTION---\n\n".join(self._format_section_context(s) for s in items)
            async with sem:
                result = await self._call_module(
                    self._agenda_extractor,
                    stage="agenda_extraction",
                    batch_id=f"{len(items)}-sections",
                    section_context=combined_context,
                    source_name=source_name,
                )
            return result.agendas or []

        all_agendas: list[ExtractedAgenda] = []
        for batch in _plan_section_batches(sections):
            results = await self._recorded_section_batch(batch, _call, stage="agenda_extraction")
            for chunk in results or []:
                all_agendas.extend(chunk)

        return dedupe_named_items(all_agendas)

    async def _extract_topologies(
        self,
        sections: list[_SectionDigest],
        source_name: str,
    ) -> list[ExtractedTopology]:
        """Extract spatial topology connections."""
        if not sections:
            return []

        sem = asyncio.Semaphore(_EXTRACTION_CONCURRENCY)

        async def _call(items: Sequence[_SectionDigest]) -> list[ExtractedTopology]:
            combined_context = "\n\n---SECTION---\n\n".join(self._format_section_context(s) for s in items)
            async with sem:
                result = await self._call_module(
                    self._topology_extractor,
                    stage="topology_extraction",
                    batch_id=f"{len(items)}-sections",
                    section_context=combined_context,
                    source_name=source_name,
                )
            return result.topologies or []

        all_topologies: list[ExtractedTopology] = []
        for batch in _plan_section_batches(sections):
            results = await self._recorded_section_batch(batch, _call, stage="topology_extraction")
            for chunk in results or []:
                all_topologies.extend(chunk)

        # Deduplication for topologies (by from/to/type)
        seen = set()
        deduped = []
        for t in all_topologies:
            key = (
                t.from_location.lower().strip(),
                t.to_location.lower().strip(),
                t.connection_type.lower().strip(),
            )
            if key not in seen:
                seen.add(key)
                deduped.append(t)
        return deduped

    # ------------------------------------------------------------------
    # Entity evidence enrichment (using Qdrant MatchText full-text index)
    # ------------------------------------------------------------------

    async def _retrieve_entity_evidence(
        self,
        source_name: str,
        entity_names: list[str],
        collection: str = "snippets",
        snippets_per_entity: int = 4,
        universe_id: UUID | None = None,
    ) -> dict[str, list[str]]:
        """
        For each extracted entity name, retrieve chunks from Qdrant that literally
        mention that name using the MatchText full-text payload index.

        Runs lookups concurrently with bounded parallelism.

        Returns:
            Dict mapping entity_name → list of raw chunk texts (deduped).
        """
        client = get_qdrant_client()
        await client.ensure_collection(collection)
        qdrant = client.get_client()

        sem = asyncio.Semaphore(_EXTRACTION_CONCURRENCY)

        async def _lookup(name: str) -> tuple[str, list[str]]:
            async with sem:
                try:
                    evidence_must = [
                        FieldCondition(
                            key="source_name",
                            match=MatchValue(value=source_name),
                        ),
                        FieldCondition(
                            key="text",
                            match=MatchText(text=name.strip()),
                        ),
                    ]
                    if universe_id is not None:
                        # Tenant isolation: never pull another universe's chunks.
                        evidence_must.append(
                            FieldCondition(key="universe_id", match=MatchValue(value=str(universe_id)))
                        )
                    text_filter = Filter(must=evidence_must)
                    batch, _ = await qdrant.scroll(
                        collection_name=collection,
                        scroll_filter=text_filter,
                        limit=snippets_per_entity,
                        with_payload=True,
                        with_vectors=False,
                    )
                    texts: list[str] = []
                    seen: set[str] = set()
                    for pt in batch:
                        txt = (pt.payload or {}).get("text", "")
                        if txt and txt not in seen:
                            seen.add(txt)
                            texts.append(txt)
                    return name, texts
                except Exception as exc:  # noqa: BLE001  # reason: boundary logs and degrades gracefully (in _lookup)
                    logger.debug("Entity evidence lookup failed for '%s': %s", name, exc)
                    return name, []

        valid_names = [n for n in entity_names if n and n.strip()]
        results = await asyncio.gather(*[_lookup(n) for n in valid_names])

        evidence: dict[str, list[str]] = {}
        for name, texts in results:
            if texts:
                evidence[name] = texts
        return evidence

    def _enrich_entities_from_evidence(
        self,
        entities: list[ExtractedEntityArchetype],
        evidence: dict[str, list[str]],
    ) -> list[ExtractedEntityArchetype]:
        """Delegate to standalone enrichment function."""
        return enrich_entities_from_evidence(entities, evidence)

    # Max entities per relationship-inference batch.
    # At ~120 chars/entity line: 30 entities ≈ 3.6K chars ≈ ~900 tokens input
    # (plus prompt overhead) — well inside the HEAVY model's context window.
    _REL_BATCH_SIZE = 5

    def _build_entity_roster_line(self, e: ExtractedEntityArchetype) -> str:
        """Format one entity as a compact roster line for relationship inference."""
        type_label = e.entity_type
        if e.sub_type:
            type_label += f"/{e.sub_type}"
        parent_note = f", parent={e.parent_entity_name}" if e.parent_entity_name else ""
        desc_snippet = ""
        if e.description:
            raw = e.description.strip().replace("\n", " ")
            desc_snippet = raw[:80] + ("…" if len(raw) > 80 else "")
        traits_snippet = ""
        if e.properties:
            items = list(e.properties.items())[:5]
            traits_snippet = " | " + ", ".join(f"{k}:{v}" for k, v in items)
        line = f"{e.name} ({type_label}{parent_note})"
        if desc_snippet:
            line += f": {desc_snippet}"
        if traits_snippet:
            line += traits_snippet
        return line

    async def _mark_individuals(
        self, entities: list[ExtractedEntityArchetype], job_id: UUID
    ) -> list[ExtractedEntityArchetype]:
        """Mark the book's named individuals, so a world gets them and not templates (I-4).

        Containers (the kinds the book sorts things into) are never asked about.
        If the model fails, nothing is marked and the job says so.
        """
        asked = [e for e in entities if not e.is_container]
        if not asked:
            return entities
        listing = "\n".join(f"{e.name} | {e.entity_type} | {e.description}" for e in asked)
        try:
            result = await self._call_module(self._individuals, stage="individuals", entities=listing)
        except Exception as exc:  # noqa: BLE001  # reason: the pack still builds, with every entity a template (in _mark_individuals)
            logger.warning("Could not tell individuals from kinds: %s", exc)
            self._update_job(job_id, warnings=[f"Individuals pass failed: {type(exc).__name__}"])
            return entities
        named = {str(n).strip().casefold() for n in (result.individuals or [])}
        marked = [
            e.model_copy(update={"is_individual": True}) if not e.is_container and e.name.casefold() in named else e
            for e in entities
        ]
        self._update_job(
            job_id,
            activity_log=[f"Individuals pass: {sum(e.is_individual for e in marked)} of {len(asked)} are individuals"],
        )
        return marked

    async def _infer_relationships(
        self,
        entities: list[ExtractedEntityArchetype],
        source_name: str,
        source_profile_context: str = "",
    ) -> list[ExtractedRelationship]:
        """
        Post-extraction pass: infer entity-to-entity relationships.

        Batching strategy (four call types, all run concurrently):

        1. **Family batches** — one call per container *that has children*.
           Each call sees the container + its direct children.  Produces
           fine-grained hierarchy edges (subtype_of, part_of, instance_of).

        2. **Cross-family batch** — one call over all real containers + top
           factions/locations.  Produces inter-group edges (member_of,
           allied_with, enemy_of, controls, leads).

        3. **Orphan batches** — entities that have no parent AND no children,
           chunked at _REL_BATCH_SIZE.  Catches standalone characters and
           objects that relate to known groups.

        4. **Global neighborhood batch** (Sub-plan 2 Task 1) — for each
           real container, one call that includes the container + its
           `entity_type` siblings + entities of related types.  This
           gives the LLM the cross-cutting context it needs to infer
           edges like "Toreador → grants → Presence" (clan → discipline)
           that family batches miss because the family batch only sees
           the container and its direct children.

        Keeping each batch ≤ _GLOBAL_NEIGHBORHOOD_SIZE keeps token
        budgets predictable.
        """
        if not entities:
            return []

        # ── Classify entities ──────────────────────────────────────────────
        # "Real containers" = entities that appear as parent_entity_name for
        # at least one other entity.  More reliable than is_container flag.
        parent_names_in_use: set[str] = {e.parent_entity_name.lower().strip() for e in entities if e.parent_entity_name}
        children_by_parent: dict[str, list[ExtractedEntityArchetype]] = {}
        for e in entities:
            if e.parent_entity_name:
                children_by_parent.setdefault(e.parent_entity_name, []).append(e)

        real_containers: list[ExtractedEntityArchetype] = []
        orphans: list[ExtractedEntityArchetype] = []
        for e in entities:
            name_key = e.name.lower().strip()
            if name_key in parent_names_in_use:
                real_containers.append(e)
            elif not e.parent_entity_name:
                orphans.append(e)
            # entities WITH a parent go into children_by_parent only

        # ── Build family batches ───────────────────────────────────────────
        batches: list[list[ExtractedEntityArchetype]] = []
        for container in real_containers:
            family = [container] + children_by_parent.get(container.name, [])
            batches.extend(
                family[start : start + self._REL_BATCH_SIZE] for start in range(0, len(family), self._REL_BATCH_SIZE)
            )

        # ── Cross-family batch — top-level entities only ───────────────────
        # Containers (taxonomy roots) + top-level factions/locations that are
        # not children of anything.  Include diverse entity_types so the LLM
        # has enough context to discover cross-group edges.
        cross_family = [
            e for e in real_containers + orphans if e.entity_type in ("faction", "location", "organization", "concept")
        ]
        batches.extend(
            cross_family[start : start + self._REL_BATCH_SIZE]
            for start in range(0, len(cross_family), self._REL_BATCH_SIZE)
        )

        # ── Orphan batches — standalone characters, objects, etc. ─────────
        batches.extend(
            orphans[start : start + self._REL_BATCH_SIZE] for start in range(0, len(orphans), self._REL_BATCH_SIZE)
        )

        # ── Global neighborhood batches (Sub-plan 2 Task 1) ───────────────
        # For each real container, build a focused batch that includes
        # the container + its children + its entity_type siblings +
        # entities of related types. This is the structural fix for
        # "Toreador doesn't see Presence" — the family batch for "Clan"
        # only includes Clan children (Toreador, Ventrue, Brujah) and
        # doesn't see the disciplines (concepts) those clans grant.
        # The neighborhood batch gives the LLM the cross-cutting view
        # it needs to emit Toreador → grants → Presence.
        _GLOBAL_NEIGHBORHOOD_SIZE = 50
        for container in real_containers:
            container_type = container.entity_type
            # Children of this container (always included — they're the
            # entities most likely to have cross-cutting edges with
            # related-type entities).
            children = children_by_parent.get(container.name, [])
            # Siblings: entities of the same entity_type that are NOT
            # children of this container and NOT the container itself.
            children_names = {c.name.lower().strip() for c in children}
            siblings = [
                e
                for e in entities
                if e.entity_type == container_type
                and e.name.lower().strip() != container.name.lower().strip()
                and e.name.lower().strip() not in children_names
            ]
            # Related types: the entity_types that the LLM most often
            # needs to cross-link to. A Clan (organization) relates to
            # Discipline (concept) and Path (concept). We use a small
            # static map of "container_type → related_types" to keep
            # the batch size manageable.
            RELATED_TYPES_MAP: dict[str, list[str]] = {
                "organization": ["concept", "location"],
                "faction": ["concept", "location"],
                "concept": ["organization", "faction"],
                "location": ["organization", "faction"],
                "character": ["organization", "concept"],
            }
            related_types = RELATED_TYPES_MAP.get(container_type, [])
            related_entities = [
                e
                for e in entities
                if e.entity_type in related_types and e.name.lower().strip() != container.name.lower().strip()
            ]
            # Build the neighborhood: container + children + siblings +
            # related entities. Children come first so the LLM sees the
            # "Toreador, Brujah, ..." of the clan before the disciplines.
            # Cap at _GLOBAL_NEIGHBORHOOD_SIZE.
            neighborhood = [container] + children + siblings + related_entities
            if len(neighborhood) >= 2:
                batches.append(neighborhood[:_GLOBAL_NEIGHBORHOOD_SIZE])

        # Remove duplicate / single-entity batches (no rels can be inferred
        # from a single entity).
        seen_ids: set[frozenset[str]] = set()
        deduped_batches: list[list[ExtractedEntityArchetype]] = []
        for batch in batches:
            if len(batch) < 2:
                continue
            key = frozenset(e.name for e in batch)
            if key not in seen_ids:
                seen_ids.add(key)
                deduped_batches.append(batch)
        batches = deduped_batches

        if not batches:
            return []

        logger.info(
            "Relationship inference: %d entities (%d containers, %d orphans) → %d batches",
            len(entities),
            len(real_containers),
            len(orphans),
            len(batches),
        )

        all_entities_by_key = {e.name.lower().strip(): e for e in entities}
        known_snapshot = self._build_graph_snapshot(all_entities_by_key, [])

        sem = asyncio.Semaphore(_EXTRACTION_CONCURRENCY)

        async def _run_batch(batch: list[ExtractedEntityArchetype]) -> list[ExtractedRelationship]:
            roster_lines = [self._build_entity_roster_line(e) for e in batch]
            entity_roster = "\n".join(roster_lines)
            # The neighborhood batch is focused on a single container —
            # label the prompt so the LLM knows the focus.
            if any(e in real_containers for e in batch) and len(batch) < _GLOBAL_NEIGHBORHOOD_SIZE:
                # Likely a neighborhood batch (small, has a container).
                focus = next((e for e in batch if e in real_containers), None)
                if focus is not None:
                    entity_roster = (
                        f"# Focus entity: {focus.name} ({focus.entity_type})\n"
                        f"# Infer ALL meaningful relationships between "
                        f"{focus.name} and the entities below. "
                        f"Pay particular attention to group membership, "
                        f"place containment, and power relationships.\n\n"
                        f"{entity_roster}"
                    )
            full_roster = (
                f"# Known structure (do not re-emit these as REL lines):\n{known_snapshot}\n\n"
                f"# Entities to analyse:\n{entity_roster}"
                if known_snapshot
                else entity_roster
            )
            async with sem:
                try:
                    result = await self._call_module(
                        self._rel_inferer,
                        stage="relationship_inference",
                        batch_id=f"{len(batch)}-entities",
                        entity_roster=full_roster,
                        source_name=source_name,
                        source_profile_context=source_profile_context,
                    )
                    return result.relationships or []
                except Exception as exc:  # noqa: BLE001  # reason: boundary logs and degrades gracefully (in _run_batch)
                    logger.warning("Relationship inference batch failed for '%s': %s", source_name, exc)
                    return []

        batch_results = await asyncio.gather(*[_run_batch(b) for b in batches])
        all_rels: list[ExtractedRelationship] = []
        for rels in batch_results:
            all_rels.extend(rels)

        # === Sub-plan 2 Task 2: Orphan rescue pass =====================
        # After the main batches, identify entities that have no outgoing
        # edges and aren't top-level containers / taxonomy roots. These
        # are "orphans" — concepts that should relate to other entities
        # but the main batches didn't catch. The main batches miss them
        # because they focus on containers (family, cross-family,
        # neighborhood) and the orphan batch only handles root nodes
        # with no parent. A concept that's deeply nested but should
        # have outgoing edges (e.g. a discipline that should "be
        # practiced by" certain clans) doesn't get its outgoing edges
        # in any batch.
        #
        # Build one rescue batch with all orphans + the full roster as
        # context. The LLM is told these entities have no edges and is
        # asked to infer what they should relate to. Cap at 30 entities
        # to keep the prompt focused.
        all_rels_keys = {(r.from_entity, r.to_entity) for r in all_rels}
        outgoing_keys = {r.from_entity for r in all_rels}
        container_names = {c.name.lower().strip() for c in real_containers}
        children_names_all = {n for c in children_by_parent.values() for n in {x.name.lower().strip() for x in c}}
        rescue: list[ExtractedEntityArchetype] = []
        for e in entities:
            if e.name in outgoing_keys:
                continue
            if e.name.lower().strip() in container_names:
                continue  # top-level container, no outgoing expected
            if e.name.lower().strip() in children_names_all:
                continue  # already handled by family/neighborhood batches
            rescue.append(e)
        if len(rescue) >= 1:
            rescue_names = {e.name for e in rescue}
            rescue_context = entities  # Full roster as context
            rescue_lines = [self._build_entity_roster_line(e) for e in rescue]
            rescue_roster = "\n".join(rescue_lines)
            full_rescue_roster = (
                f"# Orphan rescue: these entities have NO outgoing edges "
                f"after the main inference pass.\n"
                f"# The entities below may be a discipline, path, location, "
                f"or concept that should relate to other entities in the "
                f"known roster (see the context roster). Infer ONLY meaningful "
                f"outgoing relationships FROM each orphan — i.e. where the "
                f"orphan is the `from_entity`. Skip self-references and "
                f"placeholder targets like 'none' or 'unknown'.\n\n"
                f"# Orphan entities to analyse:\n{rescue_roster}"
            )
            # Use the full roster as context but cap at 200 entities
            # to keep the prompt size reasonable.
            context_roster = "\n".join(self._build_entity_roster_line(e) for e in rescue_context[:200])
            full_rescue_roster += f"\n\n# Context roster (full universe, capped at 200):\n{context_roster}"
            logger.info(
                "Orphan rescue pass: %d entities with no outgoing edges",
                len(rescue),
            )
            try:
                rescue_result = await self._call_module(
                    self._rel_inferer,
                    stage="relationship_inference_orphan_rescue",
                    batch_id=f"{len(rescue)}-orphans",
                    entity_roster=full_rescue_roster,
                    source_name=source_name,
                    source_profile_context=source_profile_context,
                )
                rescued = rescue_result.relationships or []
                # Deduplicate against the main batch results.
                for r in rescued:
                    rel_key = (r.from_entity, r.to_entity)
                    if rel_key not in all_rels_keys and r.from_entity in rescue_names:
                        all_rels.append(r)
                        all_rels_keys.add(rel_key)
            except Exception as exc:  # noqa: BLE001  # reason: boundary logs and degrades gracefully (in _run_batch)
                logger.warning("Orphan rescue pass failed for '%s': %s", source_name, exc)

        return all_rels

    async def _save_game_system(
        self,
        system_name: str,
        game_rules: list[dict[str, Any]],
        source_name: str,
        charsheet_data: dict[str, Any] | None = None,
        creation_procedure_data: dict[str, Any] | None = None,
        npc_data: dict[str, Any] | None = None,
        random_tables: list[ExtractedRandomTable] | None = None,
        agendas: list[ExtractedAgenda] | None = None,
        topologies: list[ExtractedTopology] | None = None,
        character_profiles: list[ExtractedCharacterProfile] | None = None,
        generation_templates: list[ExtractedGenerationTemplate] | None = None,
        resolution_mechanics: list[dict[str, Any]] | None = None,
        source_document_id: UUID | None = None,
    ) -> tuple[UUID | None, EmbeddedGameSystem]:
        """Delegate to standalone game system persistence function."""
        return await save_game_system(
            system_name=system_name,
            game_rules=game_rules,
            source_name=source_name,
            charsheet_data=charsheet_data,
            creation_procedure_data=creation_procedure_data,
            npc_data=npc_data,
            random_tables=random_tables,
            agendas=agendas,
            topologies=topologies,
            character_profiles=character_profiles,
            generation_templates=generation_templates,
            resolution_mechanics=resolution_mechanics,
            source_document_id=source_document_id,
        )

    # ------------------------------------------------------------------
    # Utilities
    # ------------------------------------------------------------------

    @staticmethod
    async def _search_qdrant_points(
        qdrant: Any,
        collection: str,
        vector: list[float],
        query_filter: Filter,
        limit: int,
    ) -> list[Any]:
        """Compatibility wrapper for mixed Qdrant client/server versions."""
        if hasattr(qdrant, "search"):
            return cast(
                list[Any],
                await qdrant.search(
                    collection_name=collection,
                    query_vector=vector,
                    limit=limit,
                    query_filter=query_filter,
                ),
            )

        # Before the raw HTTP API: that one skips RoutedQdrantClient, so it looks for
        # the logical name instead of the active embedding model's collection.
        if hasattr(qdrant, "query_points"):
            response = await qdrant.query_points(
                collection_name=collection,
                query=vector,
                limit=limit,
                with_payload=True,
                with_vectors=False,
                query_filter=query_filter,
            )
            return list(getattr(response, "points", []) or getattr(response, "result", []) or [])

        search_api = getattr(getattr(qdrant, "http", None), "search_api", None)
        if search_api is not None and hasattr(search_api, "search_points"):
            response = await search_api.search_points(
                collection_name=collection,
                search_request=SearchRequest(
                    vector=vector,
                    limit=limit,
                    with_payload=True,
                    with_vector=False,
                    filter=query_filter,
                ),
            )
            return list(getattr(response, "result", []) or [])

        raise AttributeError("No supported Qdrant search method found")

    @staticmethod
    def _chunks_to_prompt(chunks: list[str]) -> str:
        """Join text chunks with a separator for the DSPy prompt."""
        return "\n---\n".join(chunks)

    def _update_job(self, job_id: UUID, **kwargs: Any) -> None:
        """Update ingestion job progress fields (fire-and-forget; ignores errors)."""
        try:
            mongodb_update_ingestion_job(job_id, IngestionJobUpdate(**kwargs))
        except Exception as exc:  # noqa: BLE001  # reason: intentional boundary: documented failure tolerance (in _update_job)
            # Log at WARNING for status transitions (critical state changes),
            # DEBUG for routine progress increments.
            if "status" in kwargs:
                logger.warning("Failed to update job %s status to %s: %s", job_id, kwargs["status"], exc)
            else:
                logger.debug("Job progress update failed for %s: %s", job_id, exc)
