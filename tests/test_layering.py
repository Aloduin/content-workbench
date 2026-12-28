"""Packages import downwards only, so that one area can change without the others.

Lowest first: core, llm, config, content, work, context, then the entry points
(cli, mcp_server, clients, doctor). Imports inside functions count too.
"""

import ast
from pathlib import Path

SRC = Path(__file__).parents[1] / "src"
LAYERS = {
    "core": 0,
    "llm": 1,
    "config": 2,
    "content": 3,
    "work": 4,
    "context": 5,
    "cli": 6,
    "mcp_server": 6,
    "clients": 6,
    "doctor": 6,
}


def modules():
    found = {}
    for path in (SRC / "cw").rglob("*.py"):
        parts = list(path.relative_to(SRC).with_suffix("").parts)
        if parts[-1] == "__init__":
            parts.pop()
        found[".".join(parts)] = path
    return found


def type_only(tree):
    """Nodes under ``if TYPE_CHECKING:``, which never run."""
    return {
        id(child)
        for node in ast.walk(tree)
        if isinstance(node, ast.If) and getattr(node.test, "id", "") == "TYPE_CHECKING"
        for child in ast.walk(node)
    }


def targets(tree, package, known):
    """The internal modules that the source of a module in ``package`` imports."""
    skipped = type_only(tree)
    found = set()
    for node in ast.walk(tree):
        if id(node) in skipped:
            continue
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = package[: len(package) - node.level + 1] if node.level else []
            target = ".".join(base + ([node.module] if node.module else []))
            for alias in node.names:
                submodule = f"{target}.{alias.name}"
                found.add(submodule if submodule in known else target)
    return {name for name in found if name == "cw" or name.startswith("cw.")}


def imports():
    """Each module with the internal modules it imports."""
    known = modules()
    return {
        name: targets(
            ast.parse(path.read_text("utf-8")),
            list(path.relative_to(SRC).parts[:-1]),
            known,
        )
        for name, path in known.items()
    }


def layer(module):
    return 0 if module == "cw" else LAYERS[module.split(".")[1]]


def test_every_form_of_import_is_seen():
    known = {"cw", "cw.context.compiler", "cw.core.models", "cw.llm.policy"}
    source = """
import os
import cw.context.compiler
from .models import parse_yaml

def later():
    from cw.llm import policy
"""
    assert targets(ast.parse(source), ["cw", "core"], known) == {
        "cw.context.compiler",
        "cw.core.models",
        "cw.llm.policy",
    }


def test_no_module_imports_from_a_higher_layer():
    upward = sorted(
        f"{module} imports {target}"
        for module, targets in imports().items()
        for target in targets
        if layer(target) > layer(module)
    )
    assert not upward


def test_modules_do_not_import_each_other():
    graph, finished = imports(), set()

    def visit(module, path):
        assert module not in path, " -> ".join([*path[path.index(module) :], module])
        if module in finished:
            return
        for target in sorted(graph[module]):
            visit(target, [*path, module])
        finished.add(module)

    for module in sorted(graph):
        visit(module, [])
