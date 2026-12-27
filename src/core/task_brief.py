"""Structured Task Brief v2 validation and rendering for Codex -> Antigravity delegation."""

from __future__ import annotations

import re
from typing import Any


class TaskBriefValidationError(ValueError):
    """Raised when a delegated task brief omits required context, definitions, or boundaries."""

    def __init__(self, missing_fields: list[str], message: str):
        super().__init__(message)
        self.missing_fields = missing_fields


REQUIRED_BRIEF_FIELDS: tuple[tuple[str, str], ...] = (
    ("goal_and_context", "背景与目标（Why & What）"),
    ("sources_and_anchors", "必读依据与精确锚点（文献/数据/代码路径与位置）"),
    ("definitions_and_facts", "口径、定义与已确认事实（含单位、纳入排除标准、已排除误区）"),
    ("scope_and_constraints", "范围边界与禁止事项（允许/严禁改动范围及约束）"),
)

ERROR_BOUNDARY_AND_RECEIPT_CONTRACT = """
## 反脑补硬规则（Error Boundary）
- 严禁凭常识或记忆补全原文/代码中未明确给出的数值、公式、结论、参数或实验条件。
- 遇到原文缺失、图表不清、口径冲突或数据前后矛盾时，严禁自行假设或插值补全，必须显式标记为 `MISSING` / `UNCERTAIN` / `CONFLICT`，并附原文位置与原句摘录。
- 本任务**不设自检放行门禁**：不要自行宣布“验收通过”，必须如实提供原始依据与不确定项，交由 Codex 独立核验。

## 回执格式要求（完整正文 + 顶部回执说明）
- **请保留完整分析与推导正文，不要为了简短而删减关键细节**，避免信息丢失导致误解。
- 请在回复最开头附加一段清晰的「回执说明（Receipt Manifest）」，然后再给出完整正文：
  1. **状态**：`COMPLETED` / `PARTIAL` / `BLOCKED`
  2. **产出与改动清单**：涉及的文件路径（若为只读分析写“无”）
  3. **核心结论索引**：3~5 条核心结论或数据项，每条注明正文对应小节
  4. **证据溯源清单（Provenance）**：关键数据/判断对应的原文位置（文件名 + 页码/表号/原句摘录，或代码文件 + 行号 + 实际命令输出）
  5. **前提假设与不确定项（Assumptions & Flags）**：显式列出所有 `MISSING` / `UNCERTAIN` / `CONFLICT` 或需 Codex/用户确认的歧义点（无则明确写“无”）
""".strip()

_RAW_SECTION_RULES: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    (
        "goal_and_context",
        "背景与目标（Why & What）",
        re.compile(r"(背景|目标|目的|任务|需求|goal|objective|context|why)", re.I),
    ),
    (
        "sources_and_anchors",
        "必读依据与精确锚点（文件路径/文献位置）",
        re.compile(r"(依据|锚点|必读|路径|文件|文献|资料|章节|表格|行号|source|anchor|path|file|reference)", re.I),
    ),
    (
        "definitions_and_facts",
        "口径、定义与已确认事实（防走偏）",
        re.compile(r"(口径|定义|事实|单位|标准|指标|前提|已知|排除|definition|criteria|verified|fact|assumption|metric)", re.I),
    ),
    (
        "scope_and_constraints",
        "范围边界与禁止事项（Do / Don't）",
        re.compile(r"(范围|边界|禁止|严禁|不要|约束|只读|不得|scope|constraint|boundary|do not|don't|forbid|read-only)", re.I),
    ),
)

MIN_RAW_PROMPT_CHARS = 80


def _clean_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        parts = [str(item).strip() for item in value if str(item).strip()]
        return "\n".join(f"- {p}" if not p.startswith(("-", "*")) else p for p in parts)
    return str(value).strip()


def render_task_brief(task_brief: dict[str, Any], *, extra_prompt: str | None = None) -> str:
    """Validate required Task Brief v2 fields and render a deterministic full prompt."""
    if not isinstance(task_brief, dict):
        raise TaskBriefValidationError(
            [k for k, _ in REQUIRED_BRIEF_FIELDS],
            "task_brief must be an object containing goal_and_context, sources_and_anchors, definitions_and_facts, and scope_and_constraints.",
        )

    missing: list[str] = []
    cleaned: dict[str, str] = {}
    for key, label in REQUIRED_BRIEF_FIELDS:
        val = _clean_text(task_brief.get(key))
        if len(val) < 6:
            missing.append(f"{key}（{label}）")
        else:
            cleaned[key] = val

    if missing:
        raise TaskBriefValidationError(
            missing,
            "任务包缺少必要字段，已拦截派发以防理解走偏。请补齐以下字段后重试："
            + "；".join(missing),
        )

    title = _clean_text(task_brief.get("title")) or "Antigravity 委派任务"
    deliverables = _clean_text(task_brief.get("deliverables"))
    verification_focus = _clean_text(task_brief.get("verification_focus"))
    extra = _clean_text(extra_prompt)

    sections = [
        f"# 任务包 | {title}",
        f"## 1. 背景与目标（Why & What）\n{cleaned['goal_and_context']}",
        f"## 2. 必读依据与精确锚点（Ground Truth & Sources）\n{cleaned['sources_and_anchors']}",
        f"## 3. 口径、定义与已确认事实（Definitions & Verified State）\n{cleaned['definitions_and_facts']}",
        f"## 4. 范围边界与禁止事项（Scope & Hard Constraints）\n{cleaned['scope_and_constraints']}",
    ]
    if deliverables:
        sections.append(f"## 5. 预期交付物（Deliverables）\n{deliverables}")
    if verification_focus:
        sections.append(
            "## 6. Codex 独立验收关注点（仅供对齐证据粒度，非自检放行门禁）\n"
            f"{verification_focus}"
        )
    if extra:
        sections.append(f"## 补充说明\n{extra}")
    sections.append(ERROR_BOUNDARY_AND_RECEIPT_CONTRACT)
    return "\n\n".join(sections)


def validate_and_prepare_desktop_prompt(
    *,
    prompt: str | None = None,
    task_brief: dict[str, Any] | None = None,
) -> str:
    """Validate structured task_brief or raw prompt (Option A hard gate) and append receipt/error-boundary contract."""
    if task_brief is not None:
        return render_task_brief(task_brief, extra_prompt=prompt)

    raw = (prompt or "").strip()
    missing: list[str] = []
    if len(raw) < MIN_RAW_PROMPT_CHARS:
        missing.append(f"prompt_too_short（当前仅 {len(raw)} 字符，至少需要 {MIN_RAW_PROMPT_CHARS} 字符并交代完整背景、依据、口径与边界）")
    for key, label, pattern in _RAW_SECTION_RULES:
        if not pattern.search(raw):
            missing.append(f"{key}（{label}）")

    if missing:
        raise TaskBriefValidationError(
            missing,
            "任务说明不完整，已拦截派发以防 Antigravity 理解或数据走偏。建议直接传入结构化 `task_brief` 参数"
            "（goal_and_context / sources_and_anchors / definitions_and_facts / scope_and_constraints / deliverables / verification_focus），"
            "或在 prompt 中补齐以下缺失项：" + "；".join(missing),
        )

    has_contract = ("Receipt Manifest" in raw or "回执说明" in raw) and ("UNCERTAIN" in raw or "反脑补" in raw)
    if has_contract:
        return raw
    return f"{raw}\n\n{ERROR_BOUNDARY_AND_RECEIPT_CONTRACT}"
