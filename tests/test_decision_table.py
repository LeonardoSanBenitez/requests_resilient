"""docs/decision-table.md is generated from the code; this fails when the two disagree."""

from __future__ import annotations

import importlib.util
import pathlib
import sys
from types import ModuleType

ROOT = pathlib.Path(__file__).resolve().parent.parent


def load_generator() -> ModuleType:
    spec = importlib.util.spec_from_file_location("decision_table", ROOT / "scripts" / "decision_table.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["decision_table"] = module
    spec.loader.exec_module(module)
    return module


def test_the_committed_table_matches_the_code() -> None:
    generator = load_generator()
    committed = (ROOT / "docs" / "decision-table.md").read_text(encoding="utf-8")
    assert committed == generator.render(), "docs/decision-table.md is out of date: run python scripts/decision_table.py"


def test_every_case_consumed_only_what_the_server_was_asked_for() -> None:
    # A row whose script ran out would raise inside the fake transport; one that left steps
    # unused is fine (the session stopped first), but at least one step must have been sent.
    generator = load_generator()
    for case in generator.CASES:
        _, record = generator.run(case)
        assert record.sent, case.situation
        assert record.sent == case.steps[: len(record.sent)], case.situation
