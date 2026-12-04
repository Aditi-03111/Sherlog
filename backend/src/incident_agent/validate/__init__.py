"""Aegis Validate package: ML-based test selection and isolated validation."""

from __future__ import annotations

from .catalog import (
    append_validation_history,
    default_test_catalog,
    load_persisted_test_history,
    parse_junit_history,
)
from .features import FEATURE_NAMES, HistoryIndex, extract_feature_vector, is_ui_relevant_change
from .pipeline import generate_proposed_fix, run_fix_validation
from .runner import IsolatedTestRunner
from .selector import (
    DeterministicTestSelector,
    TestSelectionService,
    build_selection_request_from_report,
    build_synthetic_training_history,
)

__all__ = [
    "FEATURE_NAMES",
    "HistoryIndex",
    "DeterministicTestSelector",
    "IsolatedTestRunner",
    "TestSelectionService",
    "append_validation_history",
    "build_selection_request_from_report",
    "build_synthetic_training_history",
    "default_test_catalog",
    "extract_feature_vector",
    "generate_proposed_fix",
    "is_ui_relevant_change",
    "load_persisted_test_history",
    "parse_junit_history",
    "run_fix_validation",
]
