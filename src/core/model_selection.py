"""Dynamic Antigravity & Codex model/thinking-level discovery and task-tier selection."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from adapters.antigravity_acp import AntigravityAcpAdapter
from adapters.codex_app_server import CodexAppServerAdapter

VALID_TASK_TIERS = frozenset({"quick", "standard", "complex", "critical_review"})


class ModelSelectionError(ValueError):
    """Raised when an explicit model or thinking level is unsupported or unavailable."""

    def __init__(self, error_code: str, message: str):
        super().__init__(message)
        self.error_code = error_code


# Antigravity Desktop Agent API accepts composite `<model>-<effort>` Gemini IDs.
# Live catalogs are dynamically derived via official `agy acp` on refresh; this tuple is the offline baseline.
DESKTOP_MODELS = (
    {"id": "gemini-4-neon-high", "displayName": "Gemini Neon (High)", "baseModel": "gemini-4-neon",
     "aliases": ["Neon", "Neon High", "Gemini Neon", "Gemini 4 Neon", "Gemini 4 Neon High"], "effort": "high"},
    {"id": "gemini-4-neon-xhigh", "displayName": "Gemini Neon (XHigh)", "baseModel": "gemini-4-neon",
     "aliases": ["Neon XHigh", "Neon Extra", "Gemini Neon Extra", "Gemini 4 Neon XHigh"], "effort": "xhigh"},
    {"id": "gemini-4-neon-medium", "displayName": "Gemini Neon (Medium)", "baseModel": "gemini-4-neon",
     "aliases": ["Neon Medium", "Gemini Neon Medium", "Gemini 4 Neon Medium"], "effort": "medium"},
    {"id": "gemini-4-neon-low", "displayName": "Gemini Neon (Low)", "baseModel": "gemini-4-neon",
     "aliases": ["Neon Low", "Gemini Neon Low", "Gemini 4 Neon Low"], "effort": "low"},
    {"id": "gemini-4-carbon-high", "displayName": "Gemini Carbon (High)", "baseModel": "gemini-4-carbon",
     "aliases": ["Carbon", "Carbon High", "Gemini Carbon", "Gemini 4 Carbon", "Gemini 4 Carbon High"], "effort": "high"},
    {"id": "gemini-4-carbon-medium", "displayName": "Gemini Carbon (Medium)", "baseModel": "gemini-4-carbon",
     "aliases": ["Carbon Medium", "Gemini Carbon Medium", "Gemini 4 Carbon Medium"], "effort": "medium"},
    {"id": "gemini-4-carbon-low", "displayName": "Gemini Carbon (Low)", "baseModel": "gemini-4-carbon",
     "aliases": ["Carbon Low", "Gemini Carbon Low", "Gemini 4 Carbon Low"], "effort": "low"},
    {"id": "gemini-helium-high", "displayName": "Gemini Helium (High)", "baseModel": "gemini-helium",
     "aliases": ["Helium High", "Gemini Helium High"], "effort": "high"},
    {"id": "gemini-helium-xhigh", "displayName": "Gemini Helium (XHigh)", "baseModel": "gemini-helium",
     "aliases": ["Helium XHigh", "Helium Extra", "Gemini Helium Extra"], "effort": "xhigh"},
    {"id": "gemini-helium-medium", "displayName": "Gemini Helium (Medium)", "baseModel": "gemini-helium",
     "aliases": ["Helium", "Helium Medium", "Gemini Helium", "Gemini Helium Medium"], "effort": "medium"},
    {"id": "gemini-helium-low", "displayName": "Gemini Helium (Low)", "baseModel": "gemini-helium",
     "aliases": ["Helium Low", "Gemini Helium Low"], "effort": "low"},
    {"id": "gemini-4-hydrogen-high", "displayName": "Gemini Hydrogen (High)", "baseModel": "gemini-4-hydrogen",
     "aliases": ["Hydrogen", "Hydrogen High", "Gemini Hydrogen", "Gemini 4 Hydrogen", "Gemini 4 Hydrogen High"], "effort": "high"},
    {"id": "gemini-4-hydrogen-xhigh", "displayName": "Gemini Hydrogen (XHigh)", "baseModel": "gemini-4-hydrogen",
     "aliases": ["Hydrogen XHigh", "Hydrogen Extra", "Gemini Hydrogen Extra", "Gemini 4 Hydrogen XHigh"], "effort": "xhigh"},
    {"id": "gemini-4-hydrogen-medium", "displayName": "Gemini Hydrogen (Medium)", "baseModel": "gemini-4-hydrogen",
     "aliases": ["Hydrogen Medium", "Gemini Hydrogen Medium", "Gemini 4 Hydrogen Medium"], "effort": "medium"},
    {"id": "gemini-4-hydrogen-low", "displayName": "Gemini Hydrogen (Low)", "baseModel": "gemini-4-hydrogen",
     "aliases": ["Hydrogen Low", "Gemini Hydrogen Low", "Gemini 4 Hydrogen Low"], "effort": "low"},
    {"id": "gemini-pro-orchestrator-neon", "displayName": "Orchestrator (Neon)", "baseModel": "gemini-pro-orchestrator-neon",
     "aliases": ["Orchestrator Neon", "Orchestrator (Neon)"], "effort": None},
    {"id": "gemini-pro-orchestrator", "displayName": "Orchestrator (Carbon)", "baseModel": "gemini-pro-orchestrator",
     "aliases": ["Orchestrator", "Orchestrator Carbon", "Orchestrator (Carbon)"], "effort": None},
    {"id": "gemini-3.8-flash-low", "displayName": "Gemini 3.8 Flash (Low)", "baseModel": "gemini-3.8-flash",
     "aliases": ["Flash", "Flash Low", "Gemini 3.8 Flash"], "effort": "low"},
)

_EFFORT_SUFFIX_RE = re.compile(r"^(?P<base>.+)-(?P<effort>low|medium|high|xhigh)$")
_KNOWN_DESKTOP_BY_ID = {entry["id"]: entry for entry in DESKTOP_MODELS}


def desktop_models_from_available(available_models: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """Convert official ACP `models.availableModels` into Gemini-only desktop composite entries."""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in available_models or []:
        if not isinstance(raw, dict):
            continue
        mid = str(raw.get("modelId") or raw.get("id") or "").strip()
        if not mid or not mid.startswith("gemini-") or mid in seen:
            continue
        seen.add(mid)
        known = _KNOWN_DESKTOP_BY_ID.get(mid)
        display_name = str(raw.get("name") or raw.get("displayName") or (known["displayName"] if known else mid))
        match = _EFFORT_SUFFIX_RE.match(mid)
        base_model = match.group("base") if match else mid
        effort = match.group("effort") if match else (known.get("effort") if known else None)
        aliases: list[str] = list(known["aliases"]) if known else []
        cleaned = re.sub(r"[()]", "", display_name).strip()
        if cleaned and cleaned not in aliases:
            aliases.append(cleaned)
        if cleaned.lower().startswith("gemini "):
            short = cleaned[7:].strip()
            if short and short not in aliases:
                aliases.append(short)
        out.append({
            "id": mid,
            "displayName": display_name,
            "baseModel": base_model,
            "effort": effort,
            "aliases": aliases,
            "source": "acp_available_models",
        })
    return out


def desktop_model_matches(
    query: str,
    catalog: list[dict[str, Any]] | tuple[dict[str, Any], ...] | None = None,
) -> list[dict[str, Any]]:
    name = " ".join(re.sub(r"[()]", " ", query).casefold().split())
    models = list(catalog) if catalog else list(DESKTOP_MODELS)
    matches = []
    for model in models:
        candidates = [model.get("id") or "", model.get("displayName") or "", *(model.get("aliases") or [])]
        normalized = {" ".join(re.sub(r"[()]", " ", str(value)).casefold().split()) for value in candidates if value}
        if name in normalized:
            matches.append(model)
    return matches


def resolve_desktop_model(
    query: str,
    catalog: list[dict[str, Any]] | tuple[dict[str, Any], ...] | None = None,
) -> str:
    matches = desktop_model_matches(query, catalog=catalog)
    if len(matches) == 1:
        return matches[0]["id"]
    if len(matches) > 1:
        raise ModelSelectionError("ambiguous_model", ", ".join(model["displayName"] for model in matches))
    if re.fullmatch(r"gemini-[a-z0-9.-]+", query):
        return query
    raise ModelSelectionError(
        "desktop_model_unresolved",
        "No known Gemini desktop model matches this name. Run collab_refresh_models or pass an exact `gemini-*` ID.",
    )


@dataclass(frozen=True)
class ModelCandidateSpec:
    model_id: str
    pool: str
    tier: str
    supported_efforts: tuple[str, ...]
    default_effort: str | None


VERIFIED_ACP_SPECS: dict[str, ModelCandidateSpec] = {
    "gemini-4-neon": ModelCandidateSpec("gemini-4-neon", "gemini", "flagship", ("low", "medium", "high", "xhigh"), "high"),
    "gemini-4-carbon": ModelCandidateSpec("gemini-4-carbon", "gemini", "strong", ("low", "medium", "high"), "high"),
    "gemini-helium": ModelCandidateSpec("gemini-helium", "gemini", "balanced", ("low", "medium", "high", "xhigh"), "medium"),
    "gemini-4-hydrogen": ModelCandidateSpec("gemini-4-hydrogen", "gemini", "standard", ("low", "medium", "high", "xhigh"), "high"),
    "gemini-pro-orchestrator-neon": ModelCandidateSpec("gemini-pro-orchestrator-neon", "gemini", "orchestrator", (), None),
    "gemini-pro-orchestrator": ModelCandidateSpec("gemini-pro-orchestrator", "gemini", "orchestrator", (), None),
    "gemini-3.8-flash": ModelCandidateSpec("gemini-3.8-flash", "gemini", "fast", ("low", "medium", "high"), "low"),
}


def channel_capabilities(channel: str) -> dict[str, Any]:
    if channel == "codex_app_server":
        return {
            "supports_model_override": True,
            "supports_effort_override": True,
            "supports_resume_model_override": True,
            "supports_readonly_sandbox": True,
        }
    if channel == "antigravity_acp":
        return {
            "supports_model_override": True,
            "supports_effort_override": True,
            "supports_resume_model_override": True,
            "supports_readonly_mode": True,
            "requires_isolated_snapshot_for_reviewer": True,
        }
    if channel == "antigravity_desktop_sidecar":
        return {
            "supports_model_override_on_new_chat": True,
            "supports_as_user_model_override": True,
            "allowed_new_chat_prefix": "gemini-",
            "supports_resume_model_override": False,
            "requires_verified_readonly_for_review": True,
        }
    raise ValueError(f"Unsupported channel: {channel}")


@dataclass(frozen=True)
class ModelSelectionPlan:
    channel: str
    selection_mode: str
    requested_model: str | None
    requested_effort: str | None
    selection_reason: str
    capabilities: dict[str, Any]
    pool_used: str | None = None
    verified_candidates: list[str] = field(default_factory=list)


def discover_channel_options(
    channel: str,
    workspace_path: str | Path,
    *,
    codex_adapter: CodexAppServerAdapter | None = None,
    acp_adapter: AntigravityAcpAdapter | None = None,
) -> dict[str, Any]:
    caps = channel_capabilities(channel)
    if channel == "codex_app_server":
        adapter = codex_adapter or CodexAppServerAdapter()
        raw_models = adapter.list_models(workspace_path)
        models = [
            {
                "id": m.get("id"),
                "displayName": m.get("displayName"),
                "isDefault": bool(m.get("isDefault")),
                "defaultReasoningEffort": m.get("defaultReasoningEffort"),
                "supportedReasoningEfforts": [
                    e.get("reasoningEffort")
                    for e in (m.get("supportedReasoningEfforts") or [])
                    if isinstance(e, dict) and e.get("reasoningEffort")
                ],
                "hidden": bool(m.get("hidden", False)),
            }
            for m in raw_models
            if m.get("id")
        ]
        return {"channel": channel, "probed": True, "capabilities": caps, "models": models}

    if channel == "antigravity_acp":
        adapter = acp_adapter or AntigravityAcpAdapter()
        info = adapter.probe_options(workspace_path)
        config_options = list(info.get("configOptions") or [])
        model_opt = next((o for o in config_options if o.get("id") == "model" or o.get("category") == "model"), {})
        effort_opt = next(
            (o for o in config_options if o.get("id") == "thought_level" or o.get("category") == "thought_level"),
            {},
        )
        raw_available = (info.get("models") or {}).get("availableModels") if isinstance(info.get("models"), dict) else None
        desktop_models = desktop_models_from_available(raw_available)
        models = [
            {
                "id": opt.get("value"),
                "displayName": opt.get("name"),
                "verified_acp": opt.get("value") in VERIFIED_ACP_SPECS,
                "pool": VERIFIED_ACP_SPECS[opt["value"]].pool if opt.get("value") in VERIFIED_ACP_SPECS else None,
                "supportedReasoningEfforts": (
                    list(VERIFIED_ACP_SPECS[opt["value"]].supported_efforts)
                    if opt.get("value") in VERIFIED_ACP_SPECS
                    else []
                ),
            }
            for opt in (model_opt.get("options") or [])
            if isinstance(opt, dict) and opt.get("value") and str(opt.get("value")).startswith("gemini-")
        ]
        efforts = [
            opt.get("value")
            for opt in (effort_opt.get("options") or [])
            if isinstance(opt, dict) and opt.get("value")
        ]
        return {
            "channel": channel,
            "probed": True,
            "capabilities": caps,
            "agentInfo": info.get("agentInfo"),
            "sessionId": info.get("sessionId"),
            "currentModel": model_opt.get("currentValue"),
            "currentEffort": effort_opt.get("currentValue"),
            "models": models,
            "desktop_models": desktop_models,
            "efforts": efforts,
        }

    if channel == "antigravity_desktop_sidecar":
        if acp_adapter is not None:
            try:
                info = acp_adapter.probe_options(workspace_path)
                raw_available = (info.get("models") or {}).get("availableModels") if isinstance(info.get("models"), dict) else None
                live_desktop = desktop_models_from_available(raw_available)
                if live_desktop:
                    efforts = sorted({str(m["effort"]) for m in live_desktop if m.get("effort")})
                    return {
                        "channel": channel,
                        "probed": True,
                        "capabilities": caps,
                        "agentInfo": info.get("agentInfo"),
                        "models": live_desktop,
                        "efforts": efforts,
                        "catalog_status": "derived_from_acp",
                        "source": "antigravity_acp_composite_catalog",
                        "catalog_message": "Composite Gemini desktop IDs derived live from official `agy acp`.",
                    }
            except Exception:
                pass
        return {
            "channel": channel,
            "probed": False,
            "capabilities": caps,
            "models": list(DESKTOP_MODELS),
            "efforts": ["low", "medium", "high", "xhigh"],
            "catalog_status": "fallback_verified_baseline",
            "source": "verified_desktop_baseline",
            "catalog_message": "Using baseline Gemini desktop catalog. Run collab_refresh_models to sync live options from official `agy acp`.",
        }

    raise ValueError(f"Unsupported channel: {channel}")


def recommend_model_selection(
    *,
    channel: str,
    task_tier: str = "standard",
    discovered: dict[str, Any] | None = None,
    explicit_model: str | None = None,
    explicit_effort: str | None = None,
    existing_session_id: str | None = None,
    existing_session_model: str | None = None,
) -> ModelSelectionPlan:
    if task_tier not in VALID_TASK_TIERS:
        raise ModelSelectionError("invalid_task_tier", f"Unsupported task_tier: {task_tier!r}")

    caps = channel_capabilities(channel)
    probed = bool(discovered is not None and discovered.get("probed", True))
    models_list = list((discovered or {}).get("models") or [])
    by_id = {m["id"]: m for m in models_list if m.get("id")}

    if channel == "antigravity_desktop_sidecar":
        if explicit_effort:
            raise ModelSelectionError(
                "capability_unsupported",
                f"Desktop Sidecar encodes thinking level in the composite Gemini ID (e.g. gemini-4-neon-high), not separate effort '{explicit_effort}'.",
            )
        catalog_entries = models_list or list(DESKTOP_MODELS)
        catalog_ids = [m["id"] for m in catalog_entries if str(m.get("id") or "").startswith("gemini-")]

        if existing_session_id:
            if explicit_model and (not existing_session_model or explicit_model != existing_session_model):
                raise ModelSelectionError(
                    "capability_unsupported",
                    "Existing Sidecar conversation keeps its model by default; use allow_model_switch=true on collab_desktop_send to switch explicitly.",
                )
            return ModelSelectionPlan(
                channel=channel,
                selection_mode="existing_session_continue",
                requested_model=explicit_model,
                requested_effort=None,
                selection_reason=(
                    f"Existing Sidecar conversation '{existing_session_id}' continues on its active model."
                    if explicit_model is None
                    else f"Existing Sidecar conversation '{existing_session_id}' keeps explicit '{explicit_model}'."
                ),
                capabilities=caps,
                pool_used="gemini",
                verified_candidates=catalog_ids,
            )

        if explicit_model:
            if explicit_model.startswith("gemini-"):
                resolved_id = explicit_model
            else:
                matches = desktop_model_matches(explicit_model, catalog=catalog_entries)
                if len(matches) == 1:
                    resolved_id = matches[0]["id"]
                elif len(matches) > 1:
                    raise ModelSelectionError("ambiguous_model", ", ".join(m["displayName"] for m in matches))
                else:
                    raise ModelSelectionError(
                        "capability_unsupported",
                        f"Desktop Sidecar only allows Gemini models or aliases, got '{explicit_model}'.",
                    )
            return ModelSelectionPlan(
                channel=channel,
                selection_mode="explicit",
                requested_model=resolved_id,
                requested_effort=None,
                selection_reason=f"Explicit Gemini desktop model '{resolved_id}'.",
                capabilities=caps,
                pool_used="gemini",
                verified_candidates=catalog_ids,
            )

        tier_prefs = {
            "quick": ["gemini-4-hydrogen-low", "gemini-3.8-flash-low", "gemini-4-hydrogen-medium"],
            "standard": ["gemini-4-hydrogen-medium", "gemini-4-hydrogen-high", "gemini-4-carbon-medium"],
            "complex": ["gemini-4-neon-high", "gemini-4-carbon-high", "gemini-4-hydrogen-high"],
            "critical_review": ["gemini-4-neon-xhigh", "gemini-4-neon-high", "gemini-4-carbon-high", "gemini-4-hydrogen-high"],
        }[task_tier]
        available_set = set(catalog_ids)
        chosen_id = next((cid for cid in tier_prefs if cid in available_set), catalog_ids[0] if catalog_ids else "gemini-4-hydrogen-medium")
        return ModelSelectionPlan(
            channel=channel,
            selection_mode="recommended",
            requested_model=chosen_id,
            requested_effort=None,
            selection_reason=f"Desktop Sidecar selected '{chosen_id}' for task_tier='{task_tier}'.",
            capabilities=caps,
            pool_used="gemini",
            verified_candidates=catalog_ids,
        )

    if explicit_model:
        if probed and not by_id:
            raise ModelSelectionError("model_unavailable", f"Discovery for {channel} returned no available models.")
        if probed and explicit_model not in by_id:
            raise ModelSelectionError(
                "model_unavailable",
                f"Requested model '{explicit_model}' is not in discovered options for {channel}.",
            )
        spec = VERIFIED_ACP_SPECS.get(explicit_model) if channel == "antigravity_acp" else None
        if explicit_effort:
            if spec is not None and (not spec.supported_efforts or explicit_effort not in spec.supported_efforts):
                raise ModelSelectionError(
                    "effort_unavailable",
                    f"Effort '{explicit_effort}' unsupported by '{explicit_model}' ({list(spec.supported_efforts)}).",
                )
            disc_efforts = (by_id.get(explicit_model) or {}).get("supportedReasoningEfforts") or []
            if disc_efforts and explicit_effort not in disc_efforts:
                raise ModelSelectionError(
                    "effort_unavailable",
                    f"Effort '{explicit_effort}' unsupported by '{explicit_model}' ({disc_efforts}).",
                )
        return ModelSelectionPlan(
            channel=channel,
            selection_mode="explicit",
            requested_model=explicit_model,
            requested_effort=explicit_effort,
            selection_reason=f"Explicit caller model '{explicit_model}' (effort={explicit_effort}).",
            capabilities=caps,
            pool_used=spec.pool if spec else None,
            verified_candidates=list(by_id.keys()),
        )

    if channel == "antigravity_acp":
        if probed and not by_id:
            raise ModelSelectionError("model_unavailable", "Antigravity ACP discovery returned no available models.")
        available_ids = [
            mid for mid, spec in VERIFIED_ACP_SPECS.items()
            if spec.pool == "gemini" and (not probed or mid in by_id)
        ]
        if not available_ids:
            raise ModelSelectionError("model_unavailable", "No Gemini Antigravity ACP models available.")

        if existing_session_id and existing_session_model and existing_session_model in available_ids:
            spec = VERIFIED_ACP_SPECS[existing_session_model]
            eff = explicit_effort or (spec.default_effort if task_tier != "quick" else ("low" if "low" in spec.supported_efforts else spec.default_effort))
            if explicit_effort and (not spec.supported_efforts or explicit_effort not in spec.supported_efforts):
                raise ModelSelectionError("effort_unavailable", f"Effort '{explicit_effort}' unsupported by '{spec.model_id}'.")
            return ModelSelectionPlan(
                channel=channel,
                selection_mode="existing_session_preferred",
                requested_model=spec.model_id,
                requested_effort=eff,
                selection_reason=f"Continuing ACP session '{existing_session_id}' with '{spec.model_id}'.",
                capabilities=caps,
                pool_used="gemini",
                verified_candidates=available_ids,
            )

        if probed and task_tier == "critical_review":
            pref = [("gemini-4-neon", "xhigh"), ("gemini-4-neon", "high"), ("gemini-4-carbon", "high"), ("gemini-4-hydrogen", "high")]
        elif probed and task_tier == "complex":
            pref = [("gemini-4-neon", "high"), ("gemini-4-carbon", "high"), ("gemini-4-hydrogen", "high")]
        elif task_tier == "quick":
            pref = [("gemini-4-hydrogen", "low"), ("gemini-3.8-flash", "low")]
        else:
            pref = [("gemini-4-hydrogen", "medium"), ("gemini-4-hydrogen", "high"), ("gemini-3.8-flash", "medium")]

        chosen_id, chosen_effort = next(
            ((mid, eff) for mid, eff in pref if mid in available_ids),
            (available_ids[0], VERIFIED_ACP_SPECS[available_ids[0]].default_effort),
        )
        return ModelSelectionPlan(
            channel=channel,
            selection_mode="recommended",
            requested_model=chosen_id,
            requested_effort=explicit_effort or chosen_effort,
            selection_reason=f"Recommended ACP Gemini model '{chosen_id}' (effort={explicit_effort or chosen_effort}) for tier='{task_tier}'.",
            capabilities=caps,
            pool_used="gemini",
            verified_candidates=available_ids,
        )

    if channel == "codex_app_server":
        if probed and not by_id:
            raise ModelSelectionError("model_unavailable", "Codex App Server discovery returned no available models.")
        if existing_session_id and existing_session_model and (not by_id or existing_session_model in by_id):
            chosen_id = existing_session_model
            mode = "existing_session_preferred"
        elif by_id:
            visible = [m for m in models_list if not m.get("hidden")]
            candidates = visible or models_list
            preferred = next((m["id"] for m in candidates if m.get("isDefault")), None)
            chosen_id = preferred or candidates[0]["id"]
            mode = "recommended"
        else:
            chosen_id = None
            mode = "recommended"

        eff_target = {"quick": "low", "standard": "medium", "complex": "high", "critical_review": "high"}[task_tier]
        supported = (by_id.get(chosen_id) or {}).get("supportedReasoningEfforts") or []
        if explicit_effort:
            if supported and explicit_effort not in supported:
                raise ModelSelectionError("effort_unavailable", f"Effort '{explicit_effort}' unsupported by '{chosen_id}'.")
            chosen_effort = explicit_effort
        elif supported:
            chosen_effort = eff_target if eff_target in supported else ((by_id.get(chosen_id) or {}).get("defaultReasoningEffort") or supported[0])
        else:
            chosen_effort = eff_target

        return ModelSelectionPlan(
            channel=channel,
            selection_mode=mode,
            requested_model=chosen_id,
            requested_effort=chosen_effort,
            selection_reason=f"Selected Codex model '{chosen_id}' (effort={chosen_effort}) for tier='{task_tier}'.",
            capabilities=caps,
            verified_candidates=list(by_id.keys()),
        )

    raise ValueError(f"Unsupported channel: {channel}")


def plan_to_dict(plan: ModelSelectionPlan) -> dict[str, Any]:
    return asdict(plan)
