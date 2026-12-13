"""Phase 1 fixture. Never used to authorize execution targets."""
import json
from pathlib import Path

from ..models import CandidateTest


def default_test_catalog():
    return [CandidateTest.model_validate(t) for t in
            json.loads(Path(__file__).with_suffix(".json").read_text())]
