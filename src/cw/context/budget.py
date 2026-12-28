"""Fitting the loaded items into the token budget (V1.2 item 05)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from ..content.cache import L3DigestResult
from ..content.manifest import DocumentManifest
from ..core.exceptions import TokenBudgetError
from ..core.models import (
    Budget,
    RecipeAsset,
    Reserve,
)
from ..core.tokenizer import estimate_tokens
from ..work.handoff import StoredNote
from ..work.rendering import render_handoff_item, render_work_state
from .loading import LoadedL1, LoadedL2, Trace, note_item, skill_audit_fields
from .renderer import (
    render_context_package,
    render_current_task,
    render_empty_wrapper,
    render_security_notice,
)
from .schema import CompileRequest, DebuggerItem


@dataclass(frozen=True)
class Overhead:
    security_notice: int
    current_task: int
    xml: int
    charged: int  # what counts against the budget: each part or its reserve


@dataclass
class Selection:
    """What goes into the package, with the tokens used by each layer."""

    available: int  # budget left after the fixed overhead
    l1: list[LoadedL1]
    l2: list[LoadedL2]
    used_l1: int
    used_l2: int
    used_l3: int = 0
    used_work_state: int = 0
    notes: list[StoredNote] = field(default_factory=list)
    # Optional items in the order they were taken; the last one is dropped first.
    optional: list[LoadedL1 | LoadedL2 | StoredNote] = field(default_factory=list)

    @property
    def spare(self) -> int:
        used = self.used_l1 + self.used_l2 + self.used_l3 + self.used_work_state
        return self.available - used


def _default_budget(total: int) -> Budget:
    return Budget(
        total=total,
        l1_max=4500,
        l2_manifest_max=1000,
        l3_digest_max=2500,
        reserve=Reserve(security_notice=150, current_task=800, xml_overhead=250),
    )


def resolve_budget(
    request: CompileRequest, recipe: RecipeAsset | None, default_total: int
) -> Budget:
    budget = (
        recipe.token_budget.model_copy(deep=True)
        if recipe is not None
        else _default_budget(default_total)
    )
    if request.token_budget is not None:
        budget.total = request.token_budget
    return budget


def measure_overhead(
    budget: Budget,
    task_prompt: str,
    output_requirements: list[str],
    *,
    use_l2: bool,
    use_l3: bool,
    tokenizer_id: str,
) -> Overhead:
    """Tokens spent before any content, honouring the reserves (V1.2 item 05)."""
    security_notice = estimate_tokens(render_security_notice(), tokenizer_id)
    current_task = estimate_tokens(
        render_current_task(task_prompt, output_requirements), tokenizer_id
    )
    xml = estimate_tokens(
        render_empty_wrapper(include_l2=use_l2, include_l3=use_l3), tokenizer_id
    )
    charged = (
        max(budget.reserve.security_notice, security_notice)
        + max(budget.reserve.current_task, current_task)
        + max(budget.reserve.xml_overhead, xml)
    )
    if charged > budget.total:
        raise TokenBudgetError(
            f"Fixed overhead ({charged} tokens) exceeds total budget ({budget.total}).",
            layer="FIXED",
            required_tokens=charged,
            available_tokens=budget.total,
            related_ids=["security_notice", "current_task", "xml_overhead"],
        )
    return Overhead(security_notice, current_task, xml, charged)


def check_required(
    required_l1: list[LoadedL1],
    required_l2: list[LoadedL2],
    budget: Budget,
    overhead: Overhead,
    *,
    use_l2: bool,
) -> tuple[int, int]:
    """Required L1, then required L2, must fit whole; nothing is ever truncated."""
    available = budget.total - overhead.charged
    l1_tokens = sum(item.tokens for item in required_l1)
    l1_ids = [f"{i.vault}:{i.asset_id}" for i in required_l1]
    if l1_tokens > budget.l1_max:
        raise TokenBudgetError(
            f"Required L1 assets ({l1_tokens} tokens) exceed l1_max ({budget.l1_max}).",
            layer="L1",
            required_tokens=l1_tokens,
            available_tokens=budget.l1_max,
            related_ids=l1_ids,
        )
    if l1_tokens > available:
        raise TokenBudgetError(
            f"Required L1 assets ({l1_tokens} tokens) exceed available budget "
            f"({available} after fixed overhead {overhead.charged}).",
            layer="L1",
            required_tokens=l1_tokens,
            available_tokens=available,
            related_ids=l1_ids,
        )

    l2_tokens = sum(item.tokens for item in required_l2)
    if use_l2:
        l2_available = min(budget.l2_manifest_max, available - l1_tokens)
        l2_ids = [i.doc_id for i in required_l2]
        if l2_tokens > budget.l2_manifest_max:
            raise TokenBudgetError(
                f"Required L2 manifests ({l2_tokens} tokens) exceed l2_manifest_max "
                f"({budget.l2_manifest_max}).",
                layer="L2",
                required_tokens=l2_tokens,
                available_tokens=budget.l2_manifest_max,
                related_ids=l2_ids,
            )
        if l2_tokens > l2_available:
            raise TokenBudgetError(
                f"Required L2 manifests ({l2_tokens} tokens) exceed remaining budget "
                f"({l2_available}).",
                layer="L2",
                required_tokens=l2_tokens,
                available_tokens=l2_available,
                related_ids=l2_ids,
            )
    return l1_tokens, l2_tokens


def _work_state_tokens(notes: list[StoredNote], tokenizer_id: str) -> int:
    """Size of the whole work state layer, outer XML included."""
    if not notes:
        return 0
    blocks = [render_handoff_item(s.note) for s in notes]
    return estimate_tokens(render_work_state(blocks), tokenizer_id)


def _left_out_l1(item: LoadedL1, reason: str) -> DebuggerItem:
    return DebuggerItem(
        id=item.asset_id,
        vault=item.vault,
        title=item.title,
        layer="L1",
        included=False,
        reason=reason,
        token_count=item.tokens,
        content_hash=item.content_hash,
        **skill_audit_fields(item.vault, item.asset),
    )


def _left_out_l2(item: LoadedL2, reason: str) -> DebuggerItem:
    return DebuggerItem(
        id=item.doc_id,
        title=item.manifest.relative_path,
        layer="L2",
        included=False,
        reason=reason,
        token_count=item.tokens,
        content_hash=item.manifest.content_hash,
    )


def take_notes(
    selection: Selection,
    notes: list[StoredNote],
    layer_max: int,
    tokenizer_id: str,
    trace: Trace,
) -> None:
    """Whole notes, newest first, ahead of every other optional item."""
    for stored in notes:
        tokens = _work_state_tokens([*selection.notes, stored], tokenizer_id)
        # The layer is re-measured as a whole, so its current size is not deducted.
        if (
            tokens <= layer_max
            and tokens <= selection.spare + selection.used_work_state
        ):
            selection.notes.append(stored)
            selection.used_work_state = tokens
            selection.optional.append(stored)
        else:
            trace.excluded.append(
                note_item(stored, included=False, reason="budget_exceeded")
            )
            trace.note_diagnostics.append("budget_exceeded")


def take_optional(
    selection: Selection,
    candidates: list[LoadedL1 | LoadedL2],
    budget: Budget,
    excluded: list[DebuggerItem],
) -> None:
    """High priority first, L1 before L2 on a tie, then declaration order."""
    for item in sorted(
        candidates,
        key=lambda i: (
            i.priority != "high",
            isinstance(i, LoadedL2),
            i.declaration_index,
        ),
    ):
        if isinstance(item, LoadedL1):
            if (
                selection.used_l1 + item.tokens <= budget.l1_max
                and item.tokens <= selection.spare
            ):
                selection.l1.append(item)
                selection.used_l1 += item.tokens
                selection.optional.append(item)
            else:
                excluded.append(_left_out_l1(item, "budget_exceeded"))
        elif (
            selection.used_l2 + item.tokens <= budget.l2_manifest_max
            and item.tokens <= selection.spare
        ):
            selection.l2.append(item)
            selection.used_l2 += item.tokens
            selection.optional.append(item)
        else:
            excluded.append(_left_out_l2(item, "budget_exceeded"))


def _drop_last_optional(selection: Selection, tokenizer_id: str, trace: Trace) -> None:
    item = selection.optional.pop()
    if isinstance(item, StoredNote):
        selection.notes.remove(item)
        selection.used_work_state = _work_state_tokens(selection.notes, tokenizer_id)
        trace.excluded.append(note_item(item, included=False, reason="budget_exceeded"))
        trace.note_diagnostics.append("budget_exceeded")
    elif isinstance(item, LoadedL1):
        selection.l1.remove(item)
        selection.used_l1 -= item.tokens
        trace.excluded.append(_left_out_l1(item, "budget_exceeded_final_render"))
    else:
        selection.l2.remove(item)
        selection.used_l2 -= item.tokens
        trace.excluded.append(_left_out_l2(item, "budget_exceeded_final_render"))


def render_selection(
    selection: Selection,
    task_prompt: str,
    output_requirements: list[str],
    l3_result: L3DigestResult | None,
) -> str:
    l1 = sorted(selection.l1, key=lambda i: i.declaration_index)
    l2 = sorted(selection.l2, key=lambda i: i.declaration_index)
    return render_context_package(
        background_blocks=[i.rendered for i in l1 if i.kind == "background"],
        history_blocks=[i.rendered for i in l1 if i.kind == "history"],
        manifest_blocks=[i.rendered for i in l2],
        digest_block=l3_result.digest_markdown if l3_result is not None else None,
        task_prompt=task_prompt,
        output_requirements=output_requirements,
        skill_blocks=[i.rendered for i in l1 if i.kind == "skill"],
        work_state_blocks=[render_handoff_item(s.note) for s in selection.notes],
    )


def render_within(
    selection: Selection,
    limit: int,
    render: Callable[[], str],
    digested: list[DocumentManifest],
    tokenizer_id: str,
    trace: Trace,
) -> tuple[str, int]:
    """Re-estimate the finished text and drop optional items until it fits."""
    text = render()
    tokens = estimate_tokens(text, tokenizer_id)
    while tokens > limit and selection.optional:
        _drop_last_optional(selection, tokenizer_id, trace)
        text = render()
        tokens = estimate_tokens(text, tokenizer_id)
    if tokens > limit:
        raise TokenBudgetError(
            f"Final rendered context ({tokens} tokens) exceeds total budget ({limit}).",
            layer="TOTAL",
            required_tokens=tokens,
            available_tokens=limit,
            related_ids=[f"{i.vault}:{i.asset_id}" for i in selection.l1]
            + [i.doc_id for i in selection.l2]
            + [m.doc_id for m in digested],
        )
    return text, tokens
