"""Import boundaries between features (see docs/ARCHITECTURE.md).

Parsed, not imported: these checks must pass without booting the app, and
must keep passing when a boundary is crossed accidentally in application
code or a function-local import.
"""
import ast
from pathlib import Path

APP = Path("app")


def imported_components(path):
    """Every runtime-imported dotted path in the file, split into components.

    Imports under `if TYPE_CHECKING:` are excluded: they create no runtime
    dependency (booking_flow imports Chat from conversation that way)."""
    source = path.read_text()
    tree = ast.parse(source)
    type_only = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.If) and "TYPE_CHECKING" in (ast.get_source_segment(source, node.test) or ""):
            for sub in ast.walk(node):
                type_only.add(id(sub))
    components = set()
    for node in ast.walk(tree):
        if id(node) in type_only:
            continue
        if isinstance(node, ast.Import):
            for alias in node.names:
                components.update(alias.name.split("."))
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                components.update(node.module.split("."))
            for alias in node.names:
                components.add(alias.name)
    return components


def test_core_routing_and_booking_do_not_import_glance_directly():
    for name in ("conversation.py", "booking_flow.py"):
        offenders = {c for c in imported_components(APP / name) if c.startswith("glance_")}
        assert not offenders, f"{name} imports Glance modules directly: {sorted(offenders)}"


def test_glance_api_does_not_import_routing_or_booking():
    forbidden = {"conversation", "booking_flow", "onboarding_chat", "onboarding_agent", "owner"}
    offenders = imported_components(APP / "glance_api.py") & forbidden
    assert not offenders, f"glance_api.py imports routing/booking modules: {sorted(offenders)}"


def test_booking_flow_does_not_import_routing_or_onboarding():
    forbidden = {"conversation", "onboarding_chat", "onboarding_agent"}
    offenders = imported_components(APP / "booking_flow.py") & forbidden
    assert not offenders, f"booking_flow.py imports routing/onboarding: {sorted(offenders)}"


def test_worker_does_not_import_main():
    assert "main" not in imported_components(APP / "worker.py")


def test_conversation_uses_public_booking_flow_names():
    offenders = imported_components(APP / "conversation.py") & {
        "_book", "_catalog", "_cancel", "_late_tap", "_pay", "_reply", "_save", "_till_claim", "_visit_tap",
    }
    assert not offenders, f"conversation.py still imports booking_flow privates: {sorted(offenders)}"
