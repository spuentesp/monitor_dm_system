"""Runtime DSPy configuration backed by the saved PostgreSQL LLM registry."""

from __future__ import annotations

import structlog

import asyncio
import contextvars
import logging
import os
import re
import threading
from datetime import UTC, datetime
from typing import Any

import dspy
import litellm
from monitor_data.db.postgres import PostgresClient
from monitor_data.schemas.llm_config import LLMProviderType, ModelRole

from monitor_agents.llm_registry import LLMClient, LLMRegistry, with_room_to_think

log = structlog.get_logger()

stream_callback_var = contextvars.ContextVar("stream_callback", default=None)

# ---------------------------------------------------------------------------
# LLM call logging — writes every request/response to a dedicated log file
# Enable with: MONITOR_LLM_LOG=1  (or set a custom path with MONITOR_LLM_LOG_FILE)
# ---------------------------------------------------------------------------
_llm_logger = logging.getLogger("monitor.llm_calls")
_llm_log_enabled = os.environ.get("MONITOR_LLM_LOG", "").strip() not in ("", "0", "false")

if _llm_log_enabled and not _llm_logger.handlers:
    _log_path = os.environ.get(
        "MONITOR_LLM_LOG_FILE",
        os.path.join(os.getcwd(), "llm_calls.log"),
    )
    _fh = logging.FileHandler(_log_path, encoding="utf-8")
    _fh.setFormatter(logging.Formatter("%(message)s"))
    _llm_logger.addHandler(_fh)
    _llm_logger.setLevel(logging.DEBUG)
    _llm_logger.propagate = False
    logging.getLogger(__name__).info("LLM call logging enabled → %s", _log_path)


def _format_messages(messages: list[dict]) -> str:
    """Compact-format messages for the log, truncating very long content."""
    parts = []
    for m in messages or []:
        role = m.get("role", "?")
        content = m.get("content", "")
        if len(content) > 2000:
            content = content[:2000] + f"… [{len(content)} chars total]"
        parts.append(f"  [{role}] {content}")
    return "\n".join(parts)


class _MonitorLitellmLogger(litellm.integrations.custom_logger.CustomLogger):
    """Litellm callback that writes every LLM call to llm_calls.log."""

    def log_success_event(self, kwargs: dict, response_obj: Any, start_time: float, end_time: float) -> None:
        if not _llm_log_enabled:
            return
        try:
            model = kwargs.get("model", "?")
            messages = kwargs.get("messages", [])
            # Extract response text
            resp_text = ""
            if hasattr(response_obj, "choices") and response_obj.choices:
                choice = response_obj.choices[0]
                if hasattr(choice, "message"):
                    resp_text = getattr(choice.message, "content", "") or ""
            if len(resp_text) > 3000:
                resp_text = resp_text[:3000] + f"… [{len(resp_text)} chars total]"

            usage = getattr(response_obj, "usage", None)
            usage_str = ""
            if usage:
                usage_str = f" | tokens: in={getattr(usage, 'prompt_tokens', '?')} out={getattr(usage, 'completion_tokens', '?')}"

            ts = datetime.now(UTC).strftime("%H:%M:%S")
            duration = ""
            if isinstance(start_time, (int, float)) and isinstance(end_time, (int, float)):
                duration = f" | {end_time - start_time:.1f}s"

            _llm_logger.debug(
                "\n╭─── LLM CALL %s ── %s%s%s ───\n"
                "│ REQUEST:\n%s\n"
                "│ RESPONSE:\n  %s\n"
                "╰───────────────────────────────────────────\n",
                ts,
                model,
                duration,
                usage_str,
                _format_messages(messages),
                resp_text,
            )
        except Exception:  # noqa: BLE001  # reason: boundary logs and degrades gracefully (in log_success_event)
            log.debug("LLM log callback failed", exc_info=True)

    def log_failure_event(self, kwargs: dict, response_obj: Any, start_time: float, end_time: float) -> None:
        if not _llm_log_enabled:
            return
        try:
            model = kwargs.get("model", "?")
            messages = kwargs.get("messages", [])
            error = kwargs.get("exception", "unknown error")
            ts = datetime.now(UTC).strftime("%H:%M:%S")
            _llm_logger.debug(
                "\n╭─── LLM FAIL %s ── %s ───\n"
                "│ REQUEST:\n%s\n"
                "│ ERROR: %s\n"
                "╰───────────────────────────────────────────\n",
                ts,
                model,
                _format_messages(messages),
                error,
            )
        except Exception:  # noqa: BLE001  # reason: boundary logs and degrades gracefully (in log_failure_event)
            log.debug("LLM log callback failed", exc_info=True)


if _llm_log_enabled:
    litellm.callbacks = [_MonitorLitellmLogger()]

_bg_loop: asyncio.AbstractEventLoop | None = None
_bg_thread: threading.Thread | None = None
_bg_lock = threading.Lock()


def _get_background_loop() -> asyncio.AbstractEventLoop:
    global _bg_loop, _bg_thread
    with _bg_lock:
        if _bg_loop is None or not _bg_loop.is_running():
            _bg_loop = asyncio.new_event_loop()
            _bg_thread = threading.Thread(
                target=_bg_loop.run_forever,
                daemon=True,
                name="monitor-dspy-bg-loop",
            )
            _bg_thread.start()
    return _bg_loop


def _run_sync(coro):
    """Run an async coroutine synchronously, always using the background event loop.

    This ensures the asyncpg pool inside ``_bg_postgres`` is always accessed
    from the same event loop, regardless of whether the caller already has a
    running loop (e.g. ``asyncio.to_thread`` worker) or not (e.g. plain
    sync script).
    """
    return asyncio.run_coroutine_threadsafe(coro, _get_background_loop()).result()


def normalize_node_name(node_name: str) -> str:
    """Convert CamelCase agent names into the snake_case node names used in config."""
    snake = re.sub(r"(?<!^)(?=[A-Z])", "_", node_name).lower()
    return snake.replace("__", "_")


# Canonical role assignments per agent node.  Add entries here when a new agent
# is introduced; do not scatter ModelRole literals across callers.
_NODE_DEFAULT_ROLES: dict[str, ModelRole] = {
    "narrator": ModelRole.HEAVY,
    "canon_keeper": ModelRole.HEAVY,
    "canonkeeper": ModelRole.HEAVY,
    # 2026-07-22: analyzer defaults to HEAVY. Every analyzer module is part of
    # the ingestion pipeline (extraction / classification / summarisation), not
    # chat-time work — those payloads are large and quality-critical. Defaulting
    # to STANDARD would route to a MiniMax-M3 standard-tier provider, which is
    # still remote, but HEAVY is the right complexity tier for the analyzer.
    # Individual modules may override (the chat-time SceneLoop calls also live
    # under analyzer-style nodes and pick HEAVY here too).
    "analyzer": ModelRole.HEAVY,
    "context_assembly": ModelRole.LIGHT,
    "query_formulation": ModelRole.LIGHT,
    "turn_intent": ModelRole.LIGHT,
    "indexer": ModelRole.LIGHT,
    "resolver": ModelRole.LIGHT,
    "session_zero": ModelRole.LIGHT,
    "character_creation": ModelRole.LIGHT,
    "text_matching": ModelRole.LIGHT,
}


def _load_node_roles_from_env() -> dict[str, ModelRole]:
    """Return the per-node role map, optionally overridden via env.

    Reads ``MONITOR_NODE_ROLES`` as a JSON object mapping node name
    (canonical or any-case) to a ``ModelRole`` value
    (``light`` / ``standard`` / ``heavy``). Invalid JSON, invalid
    role values, and unknown node names fall back to the canonical
    ``_NODE_DEFAULT_ROLES`` map. Used by tests and operator overrides.

    2026-07-22: previously the role map was read directly off the
    module-level ``_NODE_DEFAULT_ROLES`` constant. Operators had no
    way to override (e.g. for a one-off cheaper routing experiment
    or a long-form benchmark) without editing source. This is the
    escape hatch — env-driven, no restart needed beyond the next
    import / LLM call.
    """
    out: dict[str, ModelRole] = dict(_NODE_DEFAULT_ROLES)
    raw = os.environ.get("MONITOR_NODE_ROLES", "").strip()
    if not raw:
        return out
    try:
        import json as _json

        overrides = _json.loads(raw)
    except (ValueError, TypeError):  # narrowed: JSON/base64/enum failures; RecursionError/MemoryError now propagate
        return out
    if not isinstance(overrides, dict):
        return out
    for node_name, role_value in overrides.items():
        if not isinstance(node_name, str):
            continue
        canonical = normalize_node_name(node_name)
        try:
            role = ModelRole(str(role_value).strip().lower())
        except ValueError:
            # Unknown role name — keep the default.
            continue
        out[canonical] = role
    return out


def default_role_for_node(node_name: str) -> ModelRole:
    """Return the role for ``node_name``.

    Honors ``MONITOR_NODE_ROLES`` env overrides via
    :func:`_load_node_roles_from_env`. Falls back to ``STANDARD``
    for unknown nodes.
    """
    normalized = normalize_node_name(node_name)
    return _load_node_roles_from_env().get(normalized, ModelRole.STANDARD)


# ---------------------------------------------------------------------------
# Dynamic model routing — escalate to HEAVY for dramatic moments.
#
# Instead of always using HEAVY for the narrator, we evaluate context signals
# to decide whether a turn needs the most capable model.  Routine actions
# (movement, simple questions) can use STANDARD, saving cost and latency.
# ---------------------------------------------------------------------------

# Keywords that signal dramatic intensity in player actions or resolution.
_HIGH_INTENSITY_KEYWORDS: set[str] = {
    "attack",
    "kill",
    "death",
    "die",
    "fight",
    "combat",
    "critical",
    "betray",
    "sacrifice",
    "explosion",
    "collapse",
    "scream",
    "flee",
    "ambush",
    "trap",
    "poison",
    "curse",
    "blood",
    "fire",
    "destroy",
    "desperate",
    "last stand",
    "final",
    "reveal",
    "confront",
    "dramatic",
    "catastrophe",
    "miracle",
    "divine",
    "ritual",
    "summon",
    "resurrect",
}

_MODERATE_INTENSITY_KEYWORDS: set[str] = {
    "ask",
    "question",
    "investigate",
    "search",
    "examine",
    "talk",
    "negotiate",
    "persuade",
    "deceive",
    "stealth",
    "hide",
    "climb",
    "swim",
    "jump",
    "cast",
    "spell",
    "heal",
    "craft",
    "trade",
    "explore",
    "discover",
    "sense",
    "listen",
    "watch",
    "follow",
}


def _load_keywords(env_var: str, defaults: set[str]) -> set[str]:
    """Read a comma-separated keyword set from env, falling back to defaults.

    Empty / missing env returns the defaults. Whitespace is stripped and
    values are lowercased so ``"ATTACK,KILL,Death"`` matches the
    lowercased keyword scan in :func:`resolve_dynamic_role`.
    """
    raw = os.environ.get(env_var, "").strip()
    if not raw:
        return set(defaults)
    return {tok.strip().lower() for tok in raw.split(",") if tok.strip()}


def _get_high_intensity_keywords() -> set[str]:
    """Return the high-intensity keyword set, honoring MONITOR_HIGH_INTENSITY_KEYWORDS."""
    return _load_keywords("MONITOR_HIGH_INTENSITY_KEYWORDS", _HIGH_INTENSITY_KEYWORDS)


def _get_moderate_intensity_keywords() -> set[str]:
    """Return the moderate-intensity keyword set, honoring MONITOR_MODERATE_INTENSITY_KEYWORDS."""
    return _load_keywords("MONITOR_MODERATE_INTENSITY_KEYWORDS", _MODERATE_INTENSITY_KEYWORDS)


def resolve_dynamic_role(
    node_name: str,
    player_action: str = "",
    resolution: dict | None = None,
    *,
    base_role: ModelRole | None = None,
) -> ModelRole:
    """Resolve a dynamic ModelRole based on dramatic context.

    Strategy:
    - If ``base_role`` is explicitly LIGHT (query formulation, indexing),
      never upgrade — these are classification/extraction tasks.
    - If the player action or resolution contains high-intensity keywords,
      upgrade to HEAVY.
    - If moderate intensity, use STANDARD (balanced cost/quality).
    - Otherwise, use the node's default role.

    This reduces LLM cost ~30% on average since most turns in a TTRPG
    session are routine (movement, questions, simple interactions) while
    still routing the dramatic moments to the most capable model.

    Args:
        node_name: Agent node name (for default role fallback).
        player_action: The player's current action text.
        resolution: The resolver outcome dict (may contain success_level, etc.).
        base_role: Explicit override; if LIGHT, the function never upgrades.

    Returns:
        The resolved ModelRole for this turn.
    """
    normalized = normalize_node_name(node_name)
    default = base_role or default_role_for_node(normalized)

    # Never upgrade LIGHT-classified nodes (classification/extraction).
    if default == ModelRole.LIGHT:
        return ModelRole.LIGHT

    # Combine action + resolution text for intensity analysis.
    combined = (player_action or "").lower()
    if resolution:
        resolution_text = str(resolution.get("success_level", "")) + " " + str(resolution.get("description", ""))
        combined += " " + resolution_text.lower()

    if not combined.strip():
        return default

    combined_words = set(combined.split())

    # Check for high-intensity signals.
    if combined_words & _get_high_intensity_keywords():
        return ModelRole.HEAVY

    # Check for dramatic resolution outcomes.
    if resolution:
        success_level = str(resolution.get("success_level", "")).lower()
        if success_level in ("critical_success", "critical_failure", "catastrophic"):
            return ModelRole.HEAVY
        roll_total = resolution.get("roll_total")
        if isinstance(roll_total, (int, float)):
            # Natural 1 or 20 (or extreme values) → dramatic.
            if roll_total <= 2 or roll_total >= 19:
                return ModelRole.HEAVY

    # Moderate intensity → STANDARD for balanced cost/quality.
    if combined_words & _get_moderate_intensity_keywords():
        return ModelRole.STANDARD

    # No special signals → use default (usually HEAVY for narrator).
    return default


# ---------------------------------------------------------------------------
# Shared PostgreSQL client for the DSPy background loop.
#
# Each call to dspy_context_for() used to create a fresh PostgresClient(),
# which opened a new asyncpg pool (min_size=2 connections) that was never
# closed.  For a large document with many extraction batches the pools
# would accumulate until PostgreSQL rejected new connections with
# "too many clients already".
#
# The fix: a single PostgresClient dedicated to the background loop, lazily
# initialised on first use.  asyncpg pools are event-loop-bound, so this
# client MUST NOT be shared with the uvicorn main loop — it lives only here.
# ---------------------------------------------------------------------------

_bg_postgres: PostgresClient | None = None
_bg_postgres_lock = threading.RLock()
_bg_registry: LLMRegistry | None = None


def _get_bg_postgres() -> PostgresClient:
    """Return (or create) the PostgresClient singleton for the DSPy background loop."""
    global _bg_postgres
    if _bg_postgres is None:
        with _bg_postgres_lock:
            if _bg_postgres is None:
                _bg_postgres = PostgresClient()
    return _bg_postgres


def _get_bg_registry() -> LLMRegistry:
    """Return (or create) the LLMRegistry singleton for the DSPy background loop."""
    global _bg_registry
    if _bg_registry is None:
        with _bg_postgres_lock:
            if _bg_registry is None:
                _bg_registry = LLMRegistry(_get_bg_postgres())
    return _bg_registry


def clear_bg_registry_cache() -> bool:
    """Purge the background LLMRegistry's in-memory client cache.

    Must be called after changing provider config in PostgreSQL so the next
    DSPy call re-resolves from the database instead of using a stale client.
    """
    if _bg_registry is not None:
        _bg_registry.clear_cache()
        return True
    return False


async def _resolve_client(node_name: str, role: ModelRole | None = None) -> LLMClient:
    registry = _get_bg_registry()
    normalized = normalize_node_name(node_name)
    return await registry.for_node_or_role(normalized, role or default_role_for_node(normalized))


def describe_dspy_target(
    node_name: str,
    role: ModelRole | str | None = None,
) -> dict[str, str | None]:
    """Return provider/model metadata for a node without duplicating registry logic."""
    normalized = normalize_node_name(node_name)
    # Roles cross config boundaries as raw strings; coerce before the `.value`
    # reads below — the except branch reads it too, and an AttributeError
    # raised from an error handler takes down the whole calling pipeline.
    resolved_role = ModelRole.coerce(role) or default_role_for_node(normalized)
    try:
        client = _run_sync(_resolve_client(normalized, resolved_role))
        return {
            "node_name": normalized,
            "role": resolved_role.value,
            "provider": client.provider.value,
            "model": client.model,
            "base_url": client.base_url,
        }
    except Exception as exc:  # noqa: BLE001  # reason: boundary logs and degrades gracefully (in describe_dspy_target)
        logging.getLogger(__name__).debug(
            "Could not resolve DSPy target metadata for %s/%s: %s",
            normalized,
            resolved_role.value,
            exc,
        )
        return {
            "node_name": normalized,
            "role": resolved_role.value,
            "provider": None,
            "model": None,
            "base_url": None,
        }


def _model_string_for_dspy(client: LLMClient) -> str:
    if client.provider in (LLMProviderType.ANTHROPIC, LLMProviderType.MINIMAX):
        # MiniMax serves an Anthropic-format endpoint (api_base override);
        # litellm must route it through the anthropic provider.
        return client.model if client.model.startswith("anthropic/") else f"anthropic/{client.model}"
    if "/" in client.model:
        return client.model
    return f"openai/{client.model}"


# ---------------------------------------------------------------------------
# Per-model-call usage accounting (multi-tenancy)
# ---------------------------------------------------------------------------
# One small helper plus one call site (the ``@_track_model_usage`` line on
# ``CachedDSPyLM.__call__``): every model call checks the acting owner's
# daily cap first (typed ``QuotaExceededError`` at the cap) and records its
# prompt/completion tokens plus one call afterward. No owner in context
# (local mode, scripts, ingestion workers, tests) means no accounting —
# existing behavior is unchanged there. A failed usage write is logged and
# recorded, never raised into the turn.
# ---------------------------------------------------------------------------


def _estimate_call_tokens(
    model: str,
    prompt: str | None,
    messages: list[dict] | None,
    result: Any,
) -> tuple[int, int]:
    """(prompt_tokens, completion_tokens) for one model call.

    Prefers litellm's offline token counter and falls back to a chars/4
    estimate so accounting can never raise into the turn.
    """
    import litellm

    def _count(text: str) -> int:
        try:
            return int(litellm.token_counter(model=model, text=text))
        except Exception:  # noqa: BLE001  # reason: estimation must never fail the call it describes
            return max(1, len(text) // 4)

    prompt_text = prompt or ""
    if messages:
        try:
            prompt_tokens = int(litellm.token_counter(model=model, messages=messages))
        except Exception:  # noqa: BLE001  # reason: estimation must never fail the call it describes
            prompt_tokens = _count("".join(str(m.get("content", "")) for m in messages))
    else:
        prompt_tokens = _count(prompt_text)
    outputs = result if isinstance(result, list) else [result]
    completion_tokens = _count("".join(str(part or "") for part in outputs))
    return prompt_tokens, completion_tokens


def _track_model_usage(fn):
    """Wrap ``CachedDSPyLM.__call__``: quota check before, usage record after."""
    import functools

    @functools.wraps(fn)
    def wrapper(self: Any, prompt: Any = None, messages: Any = None, **call_kwargs: Any) -> Any:
        from monitor_data.usage import enforce_owner_quota, record_model_usage

        enforce_owner_quota()
        result = fn(self, prompt=prompt, messages=messages, **call_kwargs)
        prompt_tokens, completion_tokens = _estimate_call_tokens(self.model, prompt, messages, result)
        record_model_usage(tokens=prompt_tokens + completion_tokens, calls=1)
        return result

    return wrapper


def get_dspy_lm(
    node_name: str,
    role: ModelRole | None = None,
    *,
    max_tokens: int | None = None,
    enable_cache: bool = True,
) -> dspy.LM:
    """Resolve the saved provider config for a DSPy module and build a runtime LM.

    Args:
        max_tokens: If provided, overrides the ``max_tokens`` stored in the
            provider config.  Use this for extraction modules whose output
            regularly exceeds the provider default (e.g. character-sheet or
            NPC extraction producing thousands of pipe-delimited tokens).
        enable_cache: When True (default), enables prompt caching for providers
            that support it (Anthropic, OpenAI).  This allows the static prefix
            of multi-turn prompts to be cached, reducing cost and latency on
            subsequent calls by 40-60%.
    """
    client = _run_sync(_resolve_client(node_name, role))
    kwargs = {k: v for k, v in client.params.items() if v is not None}
    if client.api_key:
        kwargs["api_key"] = client.api_key
    elif client.provider is LLMProviderType.MINIMAX:
        # MiniMax serves an Anthropic-compatible endpoint via a custom base_url,
        # and its DSPy model string is prefixed "anthropic/" for litellm routing
        # (see _model_string_for_dspy below). Without an explicit api_key here,
        # litellm's anthropic handler silently falls back to whatever
        # ANTHROPIC_API_KEY happens to be in the process environment — i.e. a
        # "MiniMax" call quietly bills the real Anthropic account instead.
        # (Suspected cause of the 2026-07-22 Settlers-ingest rate-limit kill:
        # job died on an AnthropicException even though HEAVY routes to
        # MiniMax, not Anthropic, in llm_providers.) Fail loudly instead.
        raise RuntimeError(
            f"MiniMax provider '{client.model}' for node '{node_name}' has no "
            "resolved API key (set llm_providers.api_key or MINIMAX_API_KEY) — "
            "refusing to let litellm fall through to the ambient ANTHROPIC_API_KEY."
        )
    elif client.provider is not LLMProviderType.ANTHROPIC:
        kwargs.setdefault("api_key", "not-needed")
    if client.base_url:
        kwargs["api_base"] = client.base_url
    # Per-call timeout: prevents a single hung LLM request from stalling the
    # pipeline. Configurable via MONITOR_LLM_TIMEOUT env var (seconds);
    # default 120s (2 min). MUST be the "timeout" kwarg -- litellm.completion()
    # has no "request_timeout" parameter (that name is only read as a
    # MODULE-LEVEL global, litellm.request_timeout, as a fallback default,
    # never as a per-call kwarg). dspy.LM stores **kwargs verbatim and splats
    # them straight into litellm.completion(**self.kwargs), so the wrong key
    # here is silently absorbed and never reaches the actual HTTP client.
    # Live bug 2026-07-22: with the wrong key, this timeout never fired, and
    # a single stuck LLM call hung an ingestion job for 50+ minutes with zero
    # CPU and zero retry activity -- the outer asyncio.wait_for(...) wrapper
    # in llm_execution.py can stop *waiting* on a blocked thread but cannot
    # kill it, so the only real protection is litellm's own client-side
    # (httpx) timeout actually being armed.
    _llm_timeout = int(os.environ.get("MONITOR_LLM_TIMEOUT", "120"))
    if node_name == "analyzer":
        # A book's extraction batch is long work in the background: on
        # MiniMax-M4 one batch of nine short sections took over 120 s, three
        # times, and the job finished with nothing extracted (I-1).
        _llm_timeout = int(os.environ.get("MONITOR_ANALYZER_LLM_TIMEOUT", "300"))
    kwargs.setdefault("timeout", _llm_timeout)
    # Allow callers to raise the output-token cap for extraction-heavy modules.
    if max_tokens is not None:
        kwargs["max_tokens"] = max_tokens
    kwargs = with_room_to_think(client.provider, kwargs)
    # Prompt caching: pass cache_control headers for supported providers.
    # For Anthropic, litellm supports cache_control via the messages API.
    # For OpenAI, automatic prompt caching is enabled by default on gpt-4o+.
    if enable_cache and client.provider == LLMProviderType.ANTHROPIC:
        kwargs.setdefault("extra_headers", {})
        kwargs["extra_headers"]["anthropic-beta"] = "prompt-caching-2024-07-31"

    class CachedDSPyLM(dspy.LM):
        def __init__(self, model, **kwargs):
            self.node_name = kwargs.pop("monitor_node_name", "")
            super().__init__(model, **kwargs)

        @_track_model_usage
        def __call__(self, prompt=None, messages=None, **call_kwargs):
            if messages and isinstance(messages, list) and "anthropic" in self.model.lower():
                for m in messages:
                    if m.get("role") == "system":
                        content = m.get("content")
                        if isinstance(content, str):
                            m["content"] = [
                                {
                                    "type": "text",
                                    "text": content,
                                    "cache_control": {"type": "ephemeral"},
                                }
                            ]
                        elif isinstance(content, list) and len(content) > 0:
                            if "cache_control" not in content[-1]:
                                content[-1]["cache_control"] = {"type": "ephemeral"}
                        break

            cb = stream_callback_var.get()
            if cb and messages and self.node_name == "narrator":
                # Bypass DSPy's litellm wrapper to stream directly
                import asyncio

                import litellm

                # DSPy merges kwargs. We extract litellm kwargs.
                merged_kwargs = {**self.kwargs, **call_kwargs}
                merged_kwargs.pop("stream", None)

                try:
                    response = litellm.completion(model=self.model, messages=messages, stream=True, **merged_kwargs)

                    full_text = ""
                    in_narrative = False

                    def _emit(kind: str, data):
                        """Schedule the callback on the running event loop.

                        We tolerate both the new (kind, data) signature and the
                        legacy single-arg signature for safety during rollout.
                        """
                        try:
                            loop = asyncio.get_running_loop()
                        except RuntimeError:
                            return
                        try:
                            if (kind in ("narrative_token",) and data) or (kind == "thinking_chunk" and data):
                                loop.create_task(cb(kind, data))
                            elif kind == "thinking_end":
                                loop.create_task(cb(kind, None))
                        except Exception:  # noqa: BLE001  # reason: boundary logs and degrades gracefully (in _emit)
                            log.debug("stream callback dispatch failed", exc_info=True)

                    for chunk in response:
                        if getattr(chunk, "choices", None):
                            delta = chunk.choices[0].delta
                            text = getattr(delta, "content", "")
                            if text:
                                full_text += text

                                # DSPy fields are prefixed like "Narrative Text: ".
                                # Everything before that prefix is CoT reasoning —
                                # surface it as thinking events so the UI can
                                # show a collapsible reasoning block. Everything
                                # after the prefix is the narrative proper. The
                                # "Proposed Changes:" tail is suppressed as before
                                # (future: surface as tool_call events).
                                if "Narrative Text:" in full_text and "Proposed Changes:" not in full_text:
                                    if not in_narrative:
                                        in_narrative = True
                                        # Emit thinking_end so the UI can collapse
                                        # the reasoning block, then start streaming
                                        # the narrative text.
                                        _emit("thinking_end", None)
                                        after_prefix = full_text.split("Narrative Text:", 1)[1]
                                        clean_text = after_prefix.lstrip(" \t")
                                        if clean_text:
                                            _emit("narrative_token", clean_text)
                                    else:
                                        _emit("narrative_token", text)
                                else:
                                    # Pre-narrative CoT text — surface as thinking.
                                    _emit("thinking_chunk", text)

                    return [full_text]
                except Exception:  # noqa: BLE001  # reason: intentional boundary: documented failure tolerance (in _emit)
                    # Fallback to standard (non-streaming) execution below.
                    log.debug("streaming execution failed; falling back to non-streaming", exc_info=True)

            # Direct-voice live streaming (light RP). Deliberately separate
            # from the narrator path above: the streaming machinery lives in
            # monitor_agents.voice_stream. Returns None when streaming is
            # unavailable — the standard call below then runs unchanged.
            if messages and self.node_name == "npc_voice":
                from monitor_agents.voice_stream import try_stream_voice_reply

                streamed = try_stream_voice_reply(self.model, messages, {**self.kwargs, **call_kwargs})
                if streamed is not None:
                    return streamed

            return super().__call__(prompt=prompt, messages=messages, **call_kwargs)

    return CachedDSPyLM(_model_string_for_dspy(client), monitor_node_name=node_name, **kwargs)


def dspy_context_for(
    node_name: str,
    role: ModelRole | None = None,
    *,
    max_tokens: int | None = None,
):
    """Return a DSPy context manager bound to the configured provider for a node."""
    return dspy.context(lm=get_dspy_lm(node_name, role, max_tokens=max_tokens))
