"""What DA Toolkit saves says which shape it is in, and a file a newer DA Toolkit saved is never
saved over by this one. Until Dec 2026 config.toml, a case's case.json and its state.json were read
keeping only the fields this version knew, and the first save wrote back only those: going back to an
older version after a newer one lost, silently, everything only the newer one kept.

The fingerprints at the end keep the format numbers honest: when the shape of a file changes, its
number must be raised (and the new shape recorded in tests/data/file_formats.json), or an older version
would take the new file for one it knows."""

import hashlib
import json
from dataclasses import fields
from pathlib import Path

import pytest

from datoolkit import case as case_mod
from datoolkit import config as config_mod
from datoolkit.case import Case
from datoolkit.config import Config, Provider
from datoolkit.engine import UserError
from datoolkit.queue import Proposal

from test_engine import env  # noqa: F401

RECORD = Path(__file__).parent / "data" / "file_formats.json"
NEWER_CONFIG = """format_version = 99
active_provider = "Local"
active_model = "m1"
added_by_a_newer_version = "kept"

[settings]
font_size = 17
a_newer_setting = true

[[providers]]
name = "Local"
base_url = "http://localhost:11434/v1"
"""


# ---------------------------------------------------------------- config.toml

def test_a_newer_config_is_read_as_far_as_it_goes_and_never_saved_over(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text(NEWER_CONFIG)
    cfg = config_mod.load(path)
    assert (cfg.active_model, cfg.settings.font_size, [p.name for p in cfg.providers]) == ("m1", 17, ["Local"])
    cfg.settings.font_size = 20
    with pytest.raises(config_mod.ChangedElsewhere, match="saved by a newer DA Toolkit"):
        config_mod.save(cfg, path)
    assert path.read_text() == NEWER_CONFIG


async def test_the_engine_says_so_and_keeps_a_choice_made_with_a_newer_config_unwritten(tmp_path):
    from datoolkit.engine import Engine

    path = config_mod.config_dir() / "config.toml"
    path.parent.mkdir(parents=True)
    path.write_text(NEWER_CONFIG)
    events = []
    engine = Engine(config_mod.load(), events.append, tmp_path / "rt")
    try:
        with pytest.raises(UserError, match="saved by a newer DA Toolkit.*nothing was saved"):
            engine.save_settings({"font_size": 20})
        with pytest.raises(UserError, match="saved by a newer DA Toolkit"):
            engine.add_client("Acme")
        engine.save_layout({"chat_w": 500})             # held here, silently
        engine.select_model("Local", "m2")              # used, not remembered, and said once
        assert engine.cfg.active_model == "m2"
        told = [e["text"] for e in events if e["type"] == "toast"]
        assert len(told) == 1 and "saved by a newer DA Toolkit" in told[0]
    finally:
        await engine.stop()
    assert path.read_text() == NEWER_CONFIG


def test_a_config_is_written_with_its_format_and_one_without_is_todays(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('active_model = "x"\n')              # every file before Dec 2026
    cfg = config_mod.load(path)
    assert cfg.newer_format is None
    config_mod.save(cfg, path)
    assert path.read_text().startswith(f"format_version = {config_mod.CONFIG_FORMAT}\n")
    assert config_mod.load(path) == cfg
    path.write_text('format_version = "two"\n')
    with pytest.raises(ValueError, match="format_version"):
        config_mod.load(path)


# ---------------------------------------------------------------- a case's files

def _newer(case: Case, file: str) -> bytes:
    """Make `file` of the case one a newer DA Toolkit saved, with something only it knows; its bytes."""
    path = case.dir / file
    data = json.loads(path.read_text())
    data["format" if file == "case.json" else "version"] = 99
    data["kept_by_a_newer_version"] = {"anything": [1, 2]}
    raw = json.dumps(data).encode()
    path.write_bytes(raw)
    return raw


async def test_a_case_a_newer_version_saved_is_not_opened_nor_rewritten(env):  # noqa: F811
    engine, _, _ = env
    engine.new_case("Acme ticket", "open")
    engine.chat.append({"kind": "user", "text": "hello"})
    engine._persist()
    newer = engine.case
    engine.new_case("other", "open")
    assert newer.state_writer.idle(5)
    for file in ("state.json", "case.json"):
        raw = _newer(newer, file)
        before = {f.name: f.read_bytes() for f in newer.dir.iterdir() if f.is_file()}
        with pytest.raises(UserError, match="saved by a newer DA Toolkit"):
            engine.open_case(newer.id)
        assert engine.case.name == "other"
        if file == "case.json":
            with pytest.raises(UserError, match="saved by a newer DA Toolkit"):
                engine.edit_case(newer.id, "renamed")
        after = {f.name: f.read_bytes() for f in newer.dir.iterdir() if f.is_file()}
        assert after == before and (newer.dir / file).read_bytes() == raw, \
            "nothing written into it, and its backup not opened in its place"
    assert newer.id in [c["id"] for c in engine.list_cases()]           # listed still, and deleted if asked
    assert engine.delete_cases([newer.id])["deleted"] == [newer.id]


async def test_a_newer_case_keeps_its_client_when_the_client_is_renamed(env):  # noqa: F811
    engine, _, _ = env
    engine.add_client("Acme")
    engine.new_case("Acme ticket", "open", client="Acme")
    newer = engine.case
    engine.new_case("other", "open")
    raw = _newer(newer, "case.json")
    with pytest.raises(UserError, match="saved by a newer DA Toolkit: change its client there. Nothing was changed"):
        engine.rename_client("Acme", "Acme Pty Ltd")
    assert engine.cfg.clients == ["Acme"] and (newer.dir / "case.json").read_bytes() == raw


def test_a_cases_files_are_written_with_their_formats_and_ones_without_are_todays(tmp_path):
    c = Case.create("job", "open", root=tmp_path)
    c.save_state([], [{"kind": "user", "text": "hi"}], [])
    assert json.loads((c.dir / "case.json").read_text())["format"] == case_mod.CASE_FORMAT
    assert json.loads((c.dir / "state.json").read_text())["version"] == case_mod.STATE_FORMAT
    for file, key in (("case.json", "format"), ("state.json", "version")):     # every case before Dec 2026
        data = json.loads((c.dir / file).read_text())
        del data[key]
        (c.dir / file).write_text(json.dumps(data))
    again = Case.load(c.id, root=tmp_path)
    assert again.load_state()["chat"] == [{"kind": "user", "text": "hi"}]


# ---------------------------------------------------------------- the shapes, fingerprinted

def _dataclass_shape(*classes) -> list:
    return [[cls.__name__, [[f.name, str(f.type)] for f in fields(cls)]] for cls in classes]


def _shapes(tmp_path) -> dict[str, tuple[int, object]]:
    """Each file's format number as the code has it, and what its shape is made of."""
    c = Case.create("job", "open", root=tmp_path)
    case_keys = sorted(json.loads((c.dir / "case.json").read_text()))
    state_keys = sorted(json.loads(Case.state_bytes([], [], [])))
    return {
        "config.toml": (config_mod.CONFIG_FORMAT, _dataclass_shape(Config, Provider, config_mod.Host,
                                                                   config_mod.Settings)),
        "case.json": (case_mod.CASE_FORMAT, case_keys),
        "state.json": (case_mod.STATE_FORMAT, [state_keys, _dataclass_shape(Proposal)]),
    }


def _fingerprint(shape) -> str:
    return hashlib.sha256(json.dumps(shape, sort_keys=True).encode()).hexdigest()


def test_a_file_whose_shape_changes_gets_a_new_format_number(tmp_path):
    recorded = json.loads(RECORD.read_text())
    wrong = []
    for name, (number, shape) in _shapes(tmp_path).items():
        seen = recorded.get(name, {})
        now = {"format": number, "fingerprint": _fingerprint(shape)}
        if seen == now:
            continue
        if seen.get("format") == number:
            wrong.append(f"{name}'s shape changed but its format number ({number}) didn't: raise it (config.CONFIG_FORMAT, "
                         f"case.CASE_FORMAT or case.STATE_FORMAT), then record {json.dumps(now)}")
        else:
            wrong.append(f"{name} is format {number} now: record {json.dumps(now)} in {RECORD.name}")
    assert not wrong, "\n".join(wrong)
