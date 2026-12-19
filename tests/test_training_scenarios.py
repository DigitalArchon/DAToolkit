"""The built-in training scenarios say of their commands what DA Toolkit's own rules say.

A scenario's scripted "AI" labels each command it proposes and talks about them, and the queue
shows the higher of that label and the local rules' rating (safety/risk.py, `effective`). When
the rules come to rate a command higher than its scenario does, the badge and the scenario's
words disagree: in Dec 2026 the disk-full case said only the rsyslog restart was flagged
disruptive, beside a journal vacuum the rules had come to rate disruptive too ("deletes data").
These tests fail on such drift, so a change to the rules shows which scenario to reword."""

from __future__ import annotations

import re
import tomllib

import pytest

from datoolkit.llm.training import SCENARIO_DIR
from datoolkit.safety import risk

# how a turn's text names each level
WORDS = {"read_only": r"\bread-only\b", "modifying": r"\bmodif(y|ies|ying)\b", "disruptive": r"\bdisruptive\b"}


def turns():
    paths = sorted(SCENARIO_DIR.glob("*.toml"))
    assert paths, f"no training scenarios in {SCENARIO_DIR}"
    for path in paths:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
        for n, turn in enumerate(data["turn"], 1):
            yield pytest.param(turn, id=f"{path.stem}-turn{n}")


@pytest.mark.parametrize("turn", list(turns()))
def test_each_command_is_labelled_as_the_rules_rate_it(turn):
    for p in turn.get("propose", []):
        rated, why = risk.effective(p["risk"], p["command"])
        assert rated == p["risk"], f"{p['command']!r} is labelled {p['risk']} but rated {rated} ({why})"


@pytest.mark.parametrize("turn", list(turns()))
def test_what_a_turn_says_of_its_commands_agrees_with_their_ratings(turn):
    rated = [risk.effective(p["risk"], p["command"])[0] for p in turn.get("propose", [])]
    say = turn["say"].lower()
    # a level the text names is one of the turn's commands'
    for level, word in WORDS.items():
        if re.search(word, say):
            assert level in rated, f"the turn speaks of {level} commands, and its commands are {rated}: {say!r}"
    # a disruptive command is never proposed without the text saying so
    if "disruptive" in rated:
        assert re.search(WORDS["disruptive"], say), f"a disruptive command, and the text doesn't say so: {say!r}"
