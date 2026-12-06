"""WP-8203c: schema validation + schema-sync for the `how_index` JSON data.

The static reference entries behind `pedacito how` were moved out of
`pedacito/how_index.py` into schema-validated JSON files under
`pedacito/data/how/`.  These tests guard that conversion:

* every JSON file strictly conforms to `schema.json` (required fields, types,
  unique ids, non-empty EN/ES content where required);
* the entries `how_index` loads are value-identical to the raw files (zero
  drift), keeping the original tuple/list/dict shapes;
* the Spanish tables stay in sync with the English cards they translate;
* loading is lazy (cold import touches no data file) and the public API
  surface is unchanged.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import how_index


DATA_DIR = Path(how_index.__file__).resolve().parent / "data" / "how"

# attribute -> data file (mirror of how_index._DATA_FILES; asserted in sync).
ATTR_FILES = {
    "COMMON_FLAGS": "common_flags.json",
    "CLI_COMMANDS": "cli_commands.json",
    "GUI_TOPICS": "gui_topics.json",
    "TOPICS": "topics.json",
    "_SETTING_GUI": "setting_gui.json",
    "_SETTING_KEYWORDS": "setting_keywords.json",
    "_ES_SUMMARIES": "es_summaries.json",
    "_ES_CARD_TEXT": "es_card_text.json",
    "_ES_UI_TERMS": "es_ui_terms.json",
}
TUPLE_ATTRS = {"TOPICS", "_ES_UI_TERMS"}
RECORD_FILES = {
    "common_flags.json": "flag",
    "cli_commands.json": "name",
    "gui_topics.json": "id",
}


def _raw(filename: str):
    return json.loads((DATA_DIR / filename).read_text(encoding="utf-8"))


def _schema() -> dict:
    return json.loads((DATA_DIR / "schema.json").read_text(encoding="utf-8"))


def _expected(attr: str, raw):
    """The raw JSON shaped exactly as the original module attribute was."""
    if attr in TUPLE_ATTRS:
        pairs = [tuple(pair) for pair in raw]
        return tuple(pairs) if attr == "_ES_UI_TERMS" else pairs
    return raw


# --------------------------------------------------------------- schema files

def test_data_directory_and_schema_exist():
    assert DATA_DIR.is_dir(), DATA_DIR
    assert (DATA_DIR / "schema.json").is_file()
    schema = _schema()
    assert isinstance(schema, dict) and "files" in schema


def test_schema_covers_exactly_the_shipped_data_files():
    schema_files = set(_schema()["files"])
    shipped = {p.name for p in DATA_DIR.glob("*.json")} - {"schema.json"}
    assert schema_files == shipped == set(ATTR_FILES.values())
    # the loader's own mapping must agree with the schema and this test.
    assert how_index._DATA_FILES == ATTR_FILES


def test_every_file_passes_the_module_validator():
    specs = _schema()["files"]
    for filename, spec in specs.items():
        how_index._validate_payload(filename, _raw(filename), spec)


def test_validate_data_files_returns_every_raw_payload():
    payloads = how_index.validate_data_files()
    assert set(payloads) == set(ATTR_FILES.values())
    for filename, payload in payloads.items():
        assert payload == _raw(filename), filename


@pytest.mark.parametrize("filename", sorted(ATTR_FILES.values()))
def test_raw_file_top_level_type_matches_schema_kind(filename):
    spec = _schema()["files"][filename]
    payload = _raw(filename)
    if spec["kind"] in ("records", "pairs"):
        assert isinstance(payload, list)
    else:  # str_map / str_list_map
        assert isinstance(payload, dict)


# ------------------------------------------- independent strict structural checks

@pytest.mark.parametrize("filename,id_field", sorted(RECORD_FILES.items()))
def test_record_ids_are_unique_and_nonempty(filename, id_field):
    entries = _raw(filename)
    ids = [e[id_field] for e in entries]
    assert all(isinstance(i, str) and i.strip() for i in ids)
    assert len(ids) == len(set(ids)), f"duplicate {id_field} in {filename}"


def test_cli_commands_required_fields_and_content():
    for card in _raw("cli_commands.json"):
        for field in ("name", "usage", "summary", "keywords", "examples", "flags"):
            assert field in card, (card.get("name"), field)
        assert card["name"].strip() and card["usage"].strip() and card["summary"].strip()
        for field in ("keywords", "examples"):
            assert isinstance(card[field], list) and card[field]
            assert all(isinstance(x, str) and x.strip() for x in card[field])
        assert isinstance(card["flags"], list)
        for flag in card["flags"]:
            assert set(flag) == {"flag", "help"}
            assert flag["flag"].strip() and flag["help"].strip()
        if "common" in card:
            assert isinstance(card["common"], bool)
        if "notes" in card:
            assert isinstance(card["notes"], list)
            assert all(isinstance(n, str) and n.strip() for n in card["notes"])


def test_gui_topics_required_fields_and_content():
    for topic in _raw("gui_topics.json"):
        for field in ("id", "title", "summary", "steps", "keywords"):
            assert field in topic, (topic.get("id"), field)
        assert topic["id"].strip() and topic["title"].strip() and topic["summary"].strip()
        for field in ("steps", "keywords"):
            assert isinstance(topic[field], list) and topic[field]
            assert all(isinstance(x, str) and x.strip() for x in topic[field])
        for field in ("settings", "cli"):
            if field in topic:
                assert isinstance(topic[field], list)
                assert all(isinstance(x, str) and x.strip() for x in topic[field])
        if "flags" in topic:
            for flag in topic["flags"]:
                assert set(flag) == {"flag", "help"}
                assert flag["flag"].strip() and flag["help"].strip()


def test_common_flags_content():
    for flag in _raw("common_flags.json"):
        assert set(flag) == {"flag", "help"}
        assert flag["flag"].strip() and flag["help"].strip()


def test_setting_maps_nonempty():
    gui = _raw("setting_gui.json")
    assert gui and all(k.strip() and isinstance(v, str) and v.strip()
                       for k, v in gui.items())
    keywords = _raw("setting_keywords.json")
    assert keywords
    for key, words in keywords.items():
        assert key.strip() and isinstance(words, list) and words
        assert all(isinstance(w, str) and w.strip() for w in words)


def test_topics_and_ui_terms_are_nonempty_pairs():
    for filename in ("topics.json", "es_ui_terms.json"):
        pairs = _raw(filename)
        assert pairs
        for pair in pairs:
            assert isinstance(pair, list) and len(pair) == 2
            assert all(isinstance(x, str) and x.strip() for x in pair)


# ------------------------------------------------------- EN/ES parity & content

def test_es_summaries_nonempty_and_reference_real_entries():
    summaries = _raw("es_summaries.json")
    assert summaries
    gui_ids = {t["id"] for t in _raw("gui_topics.json")}
    cli_names = {c["name"] for c in _raw("cli_commands.json")}
    for key, text in summaries.items():
        assert isinstance(text, str) and text.strip(), key
        assert key.startswith(("gui:", "cli:")), key
        kind, _, ident = key.partition(":")
        if kind == "gui":
            assert ident in gui_ids, f"orphan ES summary {key}"
        else:
            assert ident in cli_names, f"orphan ES summary {key}"


def test_es_card_text_nonempty_en_and_es():
    table = _raw("es_card_text.json")
    assert table
    for en, es in table.items():
        assert isinstance(en, str) and en.strip()
        assert isinstance(es, str) and es.strip()


def test_es_ui_terms_nonempty_en_and_es():
    for en, es in _raw("es_ui_terms.json"):
        assert en.strip() and es.strip()


# ------------------------------------------------------------- schema-sync (drift)

@pytest.mark.parametrize("attr,filename", sorted(ATTR_FILES.items()))
def test_loaded_entries_match_raw_json_zero_drift(attr, filename):
    loaded = getattr(how_index, attr)
    assert loaded == _expected(attr, _raw(filename)), f"drift in {attr}"


def test_loaded_shapes_match_original_types():
    assert isinstance(how_index.COMMON_FLAGS, list)
    assert isinstance(how_index.CLI_COMMANDS, list)
    assert isinstance(how_index.GUI_TOPICS, list)
    assert isinstance(how_index.TOPICS, list)
    assert all(type(t) is tuple and len(t) == 2 for t in how_index.TOPICS)
    assert type(how_index._ES_UI_TERMS) is tuple
    assert all(type(t) is tuple and len(t) == 2 for t in how_index._ES_UI_TERMS)
    for attr in ("_SETTING_GUI", "_SETTING_KEYWORDS", "_ES_SUMMARIES", "_ES_CARD_TEXT"):
        assert isinstance(getattr(how_index, attr), dict)


def test_topics_function_matches_topics_data():
    assert how_index.topics() == [
        {"label": label, "query": query} for label, query in how_index.TOPICS
    ]


def test_settings_dictionary_consumes_the_json_maps():
    entries = {e["key"]: e for e in how_index.settings_dictionary()}
    gui_map = how_index._SETTING_GUI
    keyword_map = how_index._SETTING_KEYWORDS
    # every exact GUI path in the map is honoured for a known setting.
    checked = 0
    for key, path in gui_map.items():
        if key in entries:
            assert entries[key]["gui"] == path, key
            checked += 1
    assert checked, "no setting_gui keys matched the dictionary"
    # extra keywords from the map appear in the searchable record.
    for key, words in keyword_map.items():
        if key in entries:
            for word in words:
                assert word in entries[key]["keywords"], (key, word)


# ----------------------------------------------------------------- lazy loading

def test_cold_import_loads_no_data_until_first_access():
    code = (
        "import sys;"
        f"sys.path.insert(0, {str(Path(how_index.__file__).resolve().parents[1])!r});"
        "from pedacito import how_index as hi;"
        f"names = {sorted(ATTR_FILES)!r};"
        "loaded = [n for n in names if n in vars(hi)];"
        "assert not loaded, loaded;"
        "assert len(hi.CLI_COMMANDS) > 0;"
        "assert 'CLI_COMMANDS' in vars(hi);"
        "assert hi.CLI_COMMANDS is hi.CLI_COMMANDS;"
        "print('ok')"
    )
    out = subprocess.run([sys.executable, "-c", code],
                         capture_output=True, text=True, encoding="utf-8")
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "ok"


def test_from_import_and_unknown_attribute():
    root = str(Path(how_index.__file__).resolve().parents[1])
    code = (
        "import sys\n"
        f"sys.path.insert(0, {root!r})\n"
        "from pedacito.how_index import CLI_COMMANDS, GUI_TOPICS, COMMON_FLAGS, TOPICS\n"
        "assert CLI_COMMANDS and GUI_TOPICS and COMMON_FLAGS and TOPICS\n"
        "import pedacito.how_index as hi\n"
        "try:\n"
        "    hi.does_not_exist\n"
        "except AttributeError:\n"
        "    pass\n"
        "else:\n"
        "    raise AssertionError('expected AttributeError')\n"
        "print('ok')\n"
    )
    out = subprocess.run([sys.executable, "-c", code],
                         capture_output=True, text=True, encoding="utf-8")
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "ok"


def test_public_api_surface_unchanged():
    for func in ("search", "render_answer", "model_context", "localize_matches",
                 "settings_dictionary", "setting_schema", "setting_help",
                 "es_card_text", "topics", "validate_data_files"):
        assert callable(getattr(how_index, func)), func
    for attr in ATTR_FILES:
        assert getattr(how_index, attr) is not None, attr


# ------------------------------------------- validator strictness (negative cases)

def _flag_spec():
    return _schema()["files"]["common_flags.json"]


@pytest.mark.parametrize("payload", [
    [{"flag": "--x", "help": "h"}, {"flag": "--x", "help": "h2"}],  # duplicate id
    [{"flag": "--x"}],                                            # missing required
    [{"flag": "--x", "help": "   "}],                             # empty string
    [{"flag": 123, "help": "h"}],                                 # wrong type
    [{"flag": "--x", "help": "h", "extra": 1}],                   # unknown field
    {"flag": "--x", "help": "h"},                                 # not a list
    [{"flag": "--x", "help": ["h"]}],                             # help not str
])
def test_validator_rejects_bad_records(payload):
    with pytest.raises(ValueError):
        how_index._validate_payload("common_flags.json", payload, _flag_spec())


@pytest.mark.parametrize("filename,payload", [
    ("topics.json", [["only-one"]]),
    ("topics.json", [["a", ""]]),
    ("topics.json", "not-a-list"),
    ("setting_gui.json", {"k": ""}),
    ("setting_gui.json", {"k": 1}),
    ("setting_gui.json", []),
    ("setting_keywords.json", {"k": []}),
    ("setting_keywords.json", {"k": [""]}),
    ("setting_keywords.json", {"k": "x"}),
    ("es_summaries.json", {"bad:key": "v"}),
    ("es_summaries.json", {"gui:x": ""}),
])
def test_validator_rejects_bad_maps_and_pairs(filename, payload):
    spec = _schema()["files"][filename]
    with pytest.raises(ValueError):
        how_index._validate_payload(filename, payload, spec)


def test_validator_rejects_duplicate_gui_and_cli_ids():
    for filename, id_field in (("gui_topics.json", "id"), ("cli_commands.json", "name")):
        spec = _schema()["files"][filename]
        entries = _raw(filename)
        dup = [entries[0], dict(entries[0])]
        with pytest.raises(ValueError):
            how_index._validate_payload(filename, dup, spec)
