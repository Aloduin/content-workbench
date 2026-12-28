"""Reference checks between assets, shared by doctor and review."""

from collections import defaultdict

from ..core.exceptions import VaultAccessError
from ..core.models import FOLDERS, HistoryAsset, RecipeAsset
from ..core.vault import Binding, checked_path
from .indexer import history_link_error, sources


def check_asset_graph(
    binding: Binding,
    known: dict,
    histories: list[HistoryAsset],
    recipes: list[tuple[str, RecipeAsset]],
    add,
) -> None:
    """Check references against either an on-disk or a projected asset inventory."""
    active_histories = defaultdict(list)
    for history in histories:
        if history.status == "active":
            active_histories[history.project].append(history.id)
    for project, ids in sorted(active_histories.items()):
        if len(ids) > 1:
            add(
                "error",
                "multiple_active_history",
                f"project '{project}' has {len(ids)} active histories: "
                + ", ".join(sorted(ids)),
            )
    for history in histories:
        previous = history.previous_snapshot_id
        if previous is not None:
            error = history_link_error(history, known.get((binding.vault, previous)))
            if error:
                add(
                    "error",
                    error,
                    f"history '{history.id}' has invalid previous_snapshot_id '{previous}'",
                )
    _check_recipes(binding, recipes, known, add)


def _check_recipes(binding, recipes, known, add) -> None:
    documents: set[str] | None = None
    for _owner, recipe in recipes:
        for group, items in recipe.l1_assets:
            for item in items:
                try:
                    target = binding.parse_asset_ref(
                        item.id, allow_shared=group == "skills"
                    )
                except VaultAccessError:
                    add(
                        "error",
                        "recipe_reference_denied",
                        f"recipe '{recipe.id}' references a denied asset '{item.id}'",
                    )
                    continue
                if target not in known:
                    add(
                        "error",
                        "recipe_asset_missing",
                        f"recipe '{recipe.id}' asset '{item.id}' is missing"
                        + (" (required)" if item.required else ""),
                    )
                elif known[target][0] != FOLDERS[group]:
                    add(
                        "error",
                        "recipe_asset_type_mismatch",
                        f"recipe '{recipe.id}' expects {FOLDERS[group]} '{item.id}', found {known[target][0]}",
                    )
        if recipe.l2_sources and documents is None:
            documents = _document_ids(binding, add)
        for doc in recipe.l2_sources:
            if documents is not None and doc.doc_id not in documents:
                add(
                    "error",
                    "recipe_source_missing",
                    f"recipe '{recipe.id}' document '{doc.doc_id}' is missing"
                    + (" (required)" if doc.required else ""),
                )


def _document_ids(binding: Binding, add) -> set[str] | None:
    found: set[str] = set()
    for scope in sorted(binding.scopes):
        try:
            root = checked_path(binding.home, f"sources/{scope}")
            found.update(row[0] for row in sources(binding, scope, root))
        except FileNotFoundError:
            add("error", "directory_missing", f"sources/{scope} is missing")
            return None
    return found
