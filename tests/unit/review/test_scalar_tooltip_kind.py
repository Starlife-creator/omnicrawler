"""Tooltips can distinguish typed values without returning their content."""
from omnicrawler.core.field_display import scalar_tooltip_kind


def test_scalar_tooltip_kind_only_classifies_supported_exact_values() -> None:
    class DerivedInt(int):
        pass

    for value, kind in (
        (None, "null"),
        (False, "boolean"),
        (True, "boolean"),
        (0, "integer"),
        (0.0, "number"),
        (-0.0, "number"),
        ("", "empty-text"),
    ):
        assert scalar_tooltip_kind(value) == kind

    for value in ("null", "False", "0", "0.0", " ", [], {}, float("nan"), float("inf"), DerivedInt(0)):
        assert scalar_tooltip_kind(value) is None
