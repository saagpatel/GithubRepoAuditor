"""A source the registry counts from is read completely, in part, or not at all.

Each case spoils one made-up input and publishes through the same function the
publisher uses. Anything not proven complete has to say so.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock

import pytest

from github_repo_auditor import portfolio_truth_publish as publish
from github_repo_auditor import project_registry as registry_module

COMPLETE, IN_PART, NOT_READ, NOT_ASKED = (
    "read completely",
    "read in part",
    "not read",
    "not asked",
)
NOTION = [
    "projection_only.notion_local",
    "unmatched.notion_local",
    "unmatched.notion_local_ambiguous",
]
EVERY = sorted(["unmatched.bridge", "unmatched.memory", *NOTION])
OCTOBER = datetime(2026, 10, 13, 12, tzinfo=timezone.utc)
needs_permissions = pytest.mark.skipif(
    not hasattr(os, "geteuid") or os.geteuid() == 0, reason="needs file permissions"
)


def _policy() -> dict:
    return {
        "registry": {
            "overrides": {},
            "supplementary": [],
            "memory_meta": {},
            "notion_projection_policy_schema_version": "notion_projection_policy.v2",
            "notion_title_aliases": {},
            "notion_projection_only_rows": {},
            "notion_truth_shadow_rows": {},
        },
        "projects": {},
    }


class World:
    """One readable copy of every source, and the settings file that names them."""

    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.monkeypatch = monkeypatch
        self.bridge = root / "bridge.db"
        with sqlite3.connect(self.bridge) as db:
            db.execute("CREATE TABLE activity_log(project_name TEXT)")
            db.execute("CREATE TABLE pending_handoffs(project_name TEXT)")
            db.executemany(
                "INSERT INTO activity_log VALUES(?)",
                [(f"nobody-{n}",) for n in range(400)],
            )
        self.memory = root / "memory"
        self.memory.mkdir()
        (self.memory / "project_nobody.md").write_text("made up\n")
        self.notion = root / "notion.json"
        self.write_notion([{"title": "Nobody Row"}])
        config = root / "config"
        config.mkdir()
        self.settings = config / "project-registry-overrides.json"
        self.settings.write_text(
            json.dumps(
                {
                    "sources": {
                        "bridge_db": str(self.bridge),
                        "notion_snapshot": str(self.notion),
                        "memory_dir": str(self.memory),
                    }
                }
            )
        )
        monkeypatch.setattr(publish, "_CONFIG_DIR", config)
        monkeypatch.setattr(publish, "private_identity", lambda: None)
        # The built-in locations must point into the made-up folder too.
        monkeypatch.setitem(
            registry_module.DEFAULT_SOURCES, "notion_snapshot", str(root / "no.json")
        )
        monkeypatch.setitem(
            registry_module.DEFAULT_SOURCES, "memory_dir", str(root / "no-memory")
        )
        monkeypatch.setitem(
            registry_module.DEFAULT_SOURCES, "scoring_data_source_id", ""
        )

    def write_notion(
        self,
        projects: list,
        *,
        generated_at: datetime | None = None,
        project_count: int | None = None,
    ) -> None:
        stamp = generated_at or datetime.now(timezone.utc)
        count = len(projects) if project_count is None else project_count
        digest = hashlib.sha256(
            json.dumps(projects, separators=(",", ":"), ensure_ascii=False).encode()
        ).hexdigest()
        self.notion.write_text(
            json.dumps(
                {
                    "schema_version": "2.0.0",
                    "generated_at": stamp.isoformat(),
                    "project_count": count,
                    "projects": projects,
                    "content_sha256": digest,
                    "live_read_receipt": {"state": "verified", "page_count": count},
                    "attention_authority_receipt": {"state": "verified"},
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

    def private_policy(self) -> None:
        self.monkeypatch.setattr(publish, "private_identity", _policy)

    def publish(self, *, include_notion: bool = True) -> dict:
        snapshot = Mock()
        snapshot.generated_at = datetime.now(timezone.utc)
        snapshot.to_dict.return_value = {"projects": []}
        return json.loads(
            publish._build_project_registry_json(
                snapshot, include_notion=include_notion
            )
        )


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    return World(tmp_path, monkeypatch)


def _cut(path: Path) -> None:
    raw = path.read_bytes()
    path.write_bytes(raw[: len(raw) // 2])


def _age(path: Path) -> None:
    os.utime(path, (OCTOBER.timestamp(), OCTOBER.timestamp()))


def _states(registry: dict) -> dict[str, str]:
    return {name: source["state"] for name, source in registry["sources"].items()}


def _assert_not_proven(registry: dict, source: str, counts: list[str]) -> None:
    assert _states(registry)[source] in {IN_PART, NOT_READ}
    assert registry["warnings"]["partial_counts"] == counts
    assert any("can't tell" in line for line in registry["warnings"]["cant_tell"])


def test_everything_read_completely(world: World) -> None:
    registry = world.publish()

    assert _states(registry) == {
        "settings": COMPLETE,
        "bridge_db": COMPLETE,
        "memory_dir": COMPLETE,
        "notion_snapshot": COMPLETE,
        "notion_scoring": NOT_ASKED,
    }
    assert registry["warnings"]["cant_tell"] == []
    assert registry["warnings"]["partial_counts"] == []
    assert registry["warnings"]["old_sources"] == []
    assert len(registry["unmatched"]["bridge"]) == 400


def test_a_source_that_was_not_wanted_is_not_called_unread(world: World) -> None:
    registry = world.publish(include_notion=False)

    assert _states(registry)["notion_snapshot"] == NOT_ASKED
    assert registry["warnings"]["cant_tell"] == []


# ---- missing, locked, cut in half, damaged settings, months old

SOURCES = [
    ("bridge", "bridge_db", ["unmatched.bridge"]),
    ("notion", "notion_snapshot", NOTION),
    ("memory", "memory_dir", ["unmatched.memory"]),
]


@pytest.mark.parametrize(("name", "source", "counts"), SOURCES)
def test_missing_source(
    world: World, name: str, source: str, counts: list[str]
) -> None:
    target = getattr(world, name)
    if target.is_dir():
        (target / "project_nobody.md").unlink()
        target.rmdir()
    else:
        target.unlink()

    _assert_not_proven(world.publish(), source, counts)


def test_missing_settings(world: World) -> None:
    world.settings.unlink()

    registry = world.publish()

    _assert_not_proven(registry, "settings", sorted([*EVERY, "entry_count"]))


@needs_permissions
@pytest.mark.parametrize(("name", "source", "counts"), SOURCES)
def test_locked_source(world: World, name: str, source: str, counts: list[str]) -> None:
    target = getattr(world, name)
    mode = target.stat().st_mode
    target.chmod(0)
    try:
        registry = world.publish()
    finally:
        target.chmod(mode)

    _assert_not_proven(registry, source, counts)


@needs_permissions
def test_locked_settings_stop_the_publication(world: World) -> None:
    world.settings.chmod(0)
    try:
        with pytest.raises(PermissionError):
            world.publish()
    finally:
        world.settings.chmod(0o600)


@pytest.mark.parametrize(("name", "source", "counts"), SOURCES[:2])
def test_source_cut_in_half(
    world: World, name: str, source: str, counts: list[str]
) -> None:
    _cut(getattr(world, name))

    _assert_not_proven(world.publish(), source, counts)


def test_settings_cut_in_half_stop_the_publication(world: World) -> None:
    _cut(world.settings)

    with pytest.raises(json.JSONDecodeError):
        world.publish()


def test_damaged_settings_under_a_private_policy(world: World) -> None:
    world.private_policy()
    _cut(world.settings)

    _assert_not_proven(world.publish(), "settings", EVERY)


def test_months_old_notion_list(world: World) -> None:
    world.write_notion([{"title": "Nobody Row"}], generated_at=OCTOBER)

    registry = world.publish()

    _assert_not_proven(registry, "notion_snapshot", NOTION)
    assert "dated 2026-10-13" in registry["warnings"]["cant_tell"][0]


def test_months_old_list_and_damaged_settings(world: World) -> None:
    world.private_policy()
    world.write_notion([{"title": "Nobody Row"}], generated_at=OCTOBER)
    _cut(world.settings)

    _assert_not_proven(world.publish(), "settings", EVERY)


@pytest.mark.parametrize(
    ("name", "file"), [("bridge", "bridge.db"), ("memory", "memory")]
)
def test_months_old_source_that_still_reads(world: World, name: str, file: str) -> None:
    target = getattr(world, name)
    for path in [target] if target.is_file() else list(target.iterdir()):
        _age(path)

    registry = world.publish()

    assert registry["warnings"]["old_sources"][0].endswith(
        f"{file} last changed 2026-10-13"
    )
    assert registry["warnings"]["partial_counts"] == []


# ---- found by review


def test_settings_that_fail_once_are_not_forgiven_by_a_later_read(
    world: World,
) -> None:
    world.private_policy()
    real, calls = Path.read_text, []

    def flaky(path: Path, *args, **kwargs):
        if path == world.settings:
            calls.append(path)
            if len(calls) == 1:
                raise OSError("fixture")
        return real(path, *args, **kwargs)

    world.monkeypatch.setattr(Path, "read_text", flaky)

    _assert_not_proven(world.publish(), "settings", EVERY)
    assert len(calls) == 1, "one read decides; there is no second opinion"


def test_settings_of_the_wrong_shape(world: World) -> None:
    world.private_policy()
    world.settings.write_text("[]")

    _assert_not_proven(world.publish(), "settings", EVERY)


def test_source_locations_of_the_wrong_shape(world: World) -> None:
    world.private_policy()
    world.settings.write_text('{"sources": []}')

    registry = world.publish()

    assert registry["warnings"]["partial_counts"] == EVERY
    assert _states(registry)["memory_dir"] == NOT_READ


@pytest.mark.parametrize(
    ("projects", "count"),
    [([], 1), ([None], 1), ([{"title": ""}, 7], 2), ([{"title": "Row"}], 3)],
)
def test_notion_list_that_is_not_whole(
    world: World, projects: list, count: int
) -> None:
    world.write_notion(projects, project_count=count)

    _assert_not_proven(world.publish(), "notion_snapshot", NOTION)


def test_notion_list_that_cannot_be_verified_keeps_its_titles(world: World) -> None:
    world.notion.write_text(json.dumps({"projects": [{"title": "Nobody Row"}]}))

    registry = world.publish()

    assert registry["unmatched"]["notion_local"] == ["Nobody Row"]
    _assert_not_proven(registry, "notion_snapshot", NOTION)


def test_notion_list_cut_inside_a_character(world: World) -> None:
    world.write_notion([{"title": "Caf\u00e9"}])
    raw = world.notion.read_bytes()
    world.notion.write_bytes(raw[: raw.index("\u00e9".encode()) + 1])

    _assert_not_proven(world.publish(), "notion_snapshot", NOTION)


def test_old_damaged_store_is_not_listed_as_read(world: World) -> None:
    _cut(world.bridge)
    _age(world.bridge)

    registry = world.publish()

    _assert_not_proven(registry, "bridge_db", ["unmatched.bridge"])
    assert registry["warnings"]["old_sources"] == []


def test_rows_without_a_name_leave_the_store_read_in_part(world: World) -> None:
    with sqlite3.connect(world.bridge) as db:
        db.execute("INSERT INTO activity_log VALUES(NULL)")

    registry = world.publish()

    assert _states(registry)["bridge_db"] == IN_PART
    _assert_not_proven(registry, "bridge_db", ["unmatched.bridge"])


@pytest.mark.parametrize("failure", ["http", "shape", "raises", "no token"])
def test_scoring_pages_that_did_not_arrive(world: World, failure: str) -> None:
    from github_repo_auditor import notion_client

    def query(*args, **kwargs):
        if failure == "raises":
            raise OSError("fixture")
        response = Mock(status_code=503 if failure == "http" else 200)
        response.json.return_value = {"results": None, "has_more": False}
        return response

    world.monkeypatch.setitem(
        registry_module.DEFAULT_SOURCES, "scoring_data_source_id", "made-up"
    )
    world.monkeypatch.setattr(
        notion_client,
        "get_notion_token",
        lambda: None if failure == "no token" else "fixture",
    )
    world.monkeypatch.setattr(notion_client, "query_notion_collection", query)

    registry = world.publish()

    assert _states(registry)["notion_scoring"] == NOT_READ
    assert any("scoring pages" in line for line in registry["warnings"]["cant_tell"])


@pytest.mark.parametrize(
    "value",
    ["nul\u0000path", "~no-such-user-at-all/x", "lone\ud800", 5, None, "", "  "],
)
@pytest.mark.parametrize(
    ("key", "counts"),
    [
        ("bridge_db", ["unmatched.bridge"]),
        ("memory_dir", ["unmatched.memory"]),
        ("notion_snapshot", NOTION),
    ],
)
def test_one_unusable_location_marks_only_what_depends_on_it(
    world: World, key: str, counts: list[str], value: object
) -> None:
    configured = json.loads(world.settings.read_text())
    configured["sources"][key] = value
    world.settings.write_text(json.dumps(configured))

    registry = world.publish()

    _assert_not_proven(registry, key, counts)
    assert _states(registry)["settings"] == COMPLETE


def test_an_unusable_location_that_is_not_wanted_says_nothing(world: World) -> None:
    configured = json.loads(world.settings.read_text())
    configured["sources"]["notion_snapshot"] = 5
    world.settings.write_text(json.dumps(configured))

    registry = world.publish(include_notion=False)

    assert registry["warnings"]["partial_counts"] == []


def test_a_blank_name_in_the_store_is_not_a_project(world: World) -> None:
    with sqlite3.connect(world.bridge) as db:
        db.execute("INSERT INTO activity_log VALUES('   ')")

    registry = world.publish()

    assert "   " not in registry["unmatched"]["bridge"]
    _assert_not_proven(registry, "bridge_db", ["unmatched.bridge"])


@pytest.mark.parametrize(
    ("names", "state"), [([""], NOT_READ), (["  ", "Row"], IN_PART)]
)
def test_scoring_pages_without_a_name(
    world: World, names: list[str], state: str
) -> None:
    from github_repo_auditor import notion_client

    response = Mock(status_code=200)
    response.json.return_value = {
        "results": [
            {
                "id": f"{n}" * 8 + "-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
                "properties": {"Project Name": {"title": [{"plain_text": name}]}},
            }
            for n, name in enumerate(names, start=1)
        ],
        "has_more": False,
        "next_cursor": None,
    }
    world.monkeypatch.setitem(
        registry_module.DEFAULT_SOURCES, "scoring_data_source_id", "made-up"
    )
    world.monkeypatch.setattr(notion_client, "get_notion_token", lambda: "fixture")
    world.monkeypatch.setattr(
        notion_client, "query_notion_collection", lambda *a, **kw: response
    )

    registry = world.publish()

    assert _states(registry)["notion_scoring"] == state
    assert any("scoring pages" in line for line in registry["warnings"]["cant_tell"])


@pytest.mark.parametrize("sources", [None, [], "nowhere", {"notion_snapshot": 5}])
def test_an_unusable_location_is_not_replaced_by_the_built_in_one(
    world: World, sources: object
) -> None:
    # A readable list sits at the built-in location, with a page id to bind.
    world.write_notion([{"title": "Widget", "page_id": "built-in-page"}])
    world.monkeypatch.setitem(
        registry_module.DEFAULT_SOURCES, "notion_snapshot", str(world.notion)
    )
    world.settings.write_text(json.dumps({"sources": sources}))
    world.private_policy()

    registry = world.publish()

    assert _states(registry)["notion_snapshot"] == NOT_READ
    assert "built-in-page" not in json.dumps(registry)
    assert set(NOTION) <= set(registry["warnings"]["partial_counts"])


def test_an_unusable_scoring_location_queries_nothing(world: World) -> None:
    from github_repo_auditor import notion_client

    query = Mock()
    world.monkeypatch.setitem(
        registry_module.DEFAULT_SOURCES, "scoring_data_source_id", "built-in"
    )
    world.monkeypatch.setattr(notion_client, "get_notion_token", lambda: "fixture")
    world.monkeypatch.setattr(notion_client, "query_notion_collection", query)
    configured = json.loads(world.settings.read_text())
    configured["sources"]["scoring_data_source_id"] = 5
    world.settings.write_text(json.dumps(configured))

    registry = world.publish()

    assert _states(registry)["notion_scoring"] == NOT_READ
    query.assert_not_called()


def test_malformed_locations_leave_a_read_policy_whole(world: World) -> None:
    configured = {"sources": [], "supplementary": [{"canonical_key": "supp:made-up"}]}
    world.settings.write_text(json.dumps(configured))

    registry = world.publish()

    assert registry["entry_count"] == 1
    assert "entry_count" not in registry["warnings"]["partial_counts"]


def _built_in_pages(world: World) -> Mock:
    """A verified list and a scoring answer at the built-in locations, ready to bind."""
    from github_repo_auditor import notion_client

    world.write_notion([{"title": "Widget", "page_id": "built-in-page"}])
    world.monkeypatch.setitem(
        registry_module.DEFAULT_SOURCES, "notion_snapshot", str(world.notion)
    )
    world.monkeypatch.setitem(
        registry_module.DEFAULT_SOURCES, "scoring_data_source_id", "built-in"
    )
    world.monkeypatch.setattr(notion_client, "get_notion_token", lambda: "fixture")
    query = Mock()
    world.monkeypatch.setattr(notion_client, "query_notion_collection", query)
    return query


@pytest.mark.parametrize("raw", [b'{"sources": ', b'{"sources": "\xff"}', None])
def test_settings_that_fail_to_load_send_nothing_to_the_built_in_places(
    world: World, raw: bytes | None
) -> None:
    query = _built_in_pages(world)
    world.private_policy()
    if raw is None:
        real = Path.read_text

        def refuse(path: Path, *args, **kwargs):
            if path == world.settings:
                raise PermissionError("fixture")
            return real(path, *args, **kwargs)

        world.monkeypatch.setattr(Path, "read_text", refuse)
    else:
        world.settings.write_bytes(raw)

    registry = world.publish()

    _assert_not_proven(registry, "settings", EVERY)
    assert "built-in-page" not in json.dumps(registry)
    query.assert_not_called()


def test_a_settings_error_stops_the_public_policy_before_any_query(
    world: World,
) -> None:
    query = _built_in_pages(world)
    world.settings.write_bytes(b'{"sources": "\xff"}')

    with pytest.raises(UnicodeDecodeError):
        world.publish()
    query.assert_not_called()


def test_places_the_caller_named_are_not_overruled_by_the_settings(
    world: World,
) -> None:
    configured = json.loads(world.settings.read_text())
    configured["sources"]["memory_dir"] = 5
    world.settings.write_text(json.dumps(configured))

    registry = registry_module.build_project_registry(
        {"projects": []},
        memory_dir=world.memory,
        scoring_pageids={},
        overrides_config_path=world.settings,
    )

    assert _states(registry)["memory_dir"] == COMPLETE
    assert _states(registry)["notion_scoring"] == COMPLETE
    assert registry["warnings"]["partial_counts"] == []


def test_a_store_name_with_uri_characters_reads_that_file(world: World) -> None:
    named = world.bridge.with_name("bridge%41#1?.db")
    named.write_bytes(world.bridge.read_bytes())
    with sqlite3.connect(named.absolute().as_uri(), uri=True) as db:
        db.execute("DELETE FROM activity_log")
        db.execute("INSERT INTO activity_log VALUES('only-here')")
    configured = json.loads(world.settings.read_text())
    configured["sources"]["bridge_db"] = str(named)
    world.settings.write_text(json.dumps(configured))

    registry = world.publish()

    assert registry["unmatched"]["bridge"] == ["only-here"]
    assert _states(registry)["bridge_db"] == COMPLETE


def test_a_missing_public_policy_leaves_the_matching_unproven(world: World) -> None:
    registry = registry_module.build_project_registry(
        {"projects": []},
        memory_dir=world.memory,
        overrides_config_path=world.settings.with_name("gone.json"),
    )

    assert registry["warnings"]["partial_counts"] == sorted([*EVERY, "entry_count"])


@pytest.mark.parametrize("name", ["project_.md", "project_  .md"])
def test_a_memory_note_without_a_name_is_not_a_project(world: World, name: str) -> None:
    (world.memory / name).write_text("made up\n")

    registry = world.publish()

    assert [row["slug"] for row in registry["unmatched"]["memory"]] == ["nobody"]
    assert _states(registry)["memory_dir"] == IN_PART
    _assert_not_proven(registry, "memory_dir", ["unmatched.memory"])


def test_the_age_comes_from_the_listing_that_was_read(world: World) -> None:
    _age(world.memory / "project_nobody.md")
    real, calls = os.listdir, []

    def then_one_more(path):
        names = real(path)
        if Path(path) == world.memory and not calls:
            calls.append(path)
            (world.memory / "project_fresh.md").write_text("made up\n")
        return names

    world.monkeypatch.setattr(os, "listdir", then_one_more)

    registry = world.publish()

    assert registry["warnings"]["old_sources"][0].endswith(
        "memory last changed 2026-10-13"
    )


# ---- only a file that was never made is absent


def _holds(raw: bytes):
    return lambda path: path.write_bytes(raw)


def _link_to_nowhere(path: Path) -> None:
    path.unlink()
    path.symlink_to(path.with_name("gone.json"))


def _folder_in_its_place(path: Path) -> None:
    path.unlink()
    path.mkdir()


def _folder_is_a_file(path: Path) -> None:
    shutil.rmtree(path.parent)
    path.parent.write_text("made up\n")


def _folder_link_to_nowhere(path: Path) -> None:
    shutil.rmtree(path.parent)
    path.parent.symlink_to(path.parent.with_name("gone"))


DAMAGED = {
    "a link that leads nowhere": _link_to_nowhere,
    "a folder in its place": _folder_in_its_place,
    "its folder is a file": _folder_is_a_file,
    "its folder link leads nowhere": _folder_link_to_nowhere,
    "empty": _holds(b""),
    "a byte order mark": _holds(b'\xef\xbb\xbf{"sources": {}}'),
    "another encoding": _holds('{"sources": {}}'.encode("utf-16")),
    "a list": _holds(b"[]"),
    "null": _holds(b"null"),
    "two source blocks": _holds(
        b'{"sources": {"scoring_data_source_id": ""}, "sources": {}}'
    ),
    "one source named twice": _holds(
        b'{"sources": {"scoring_data_source_id": "", '
        b'"scoring_data_source_id": "built-in"}}'
    ),
    "one alias named twice": _holds(b'{"notion_title_aliases": {"a": "b", "a": "c"}}'),
}


def _assert_nothing_built_in(world: World) -> None:
    chosen = registry_module.load_source_paths(world.settings)
    assert chosen["notion_snapshot"] is None
    assert chosen["memory_dir"] is None
    assert chosen["scoring_data_source_id"] is None


@pytest.mark.parametrize("spoil", DAMAGED.values(), ids=DAMAGED)
def test_damaged_settings_choose_no_built_in_place(world: World, spoil) -> None:
    query = _built_in_pages(world)
    world.private_policy()
    spoil(world.settings)

    registry = world.publish()

    _assert_not_proven(registry, "settings", EVERY)
    for name in ("memory_dir", "notion_snapshot", "notion_scoring"):
        assert _states(registry)[name] == NOT_READ
    assert "built-in-page" not in json.dumps(registry)
    query.assert_not_called()
    _assert_nothing_built_in(world)


@pytest.mark.parametrize("spoil", DAMAGED.values(), ids=DAMAGED)
def test_damaged_settings_never_fall_back_to_the_public_policy(
    world: World, spoil
) -> None:
    query = _built_in_pages(world)
    spoil(world.settings)

    with pytest.raises((OSError, ValueError)):
        world.publish()
    with pytest.raises((OSError, ValueError)):
        registry_module.load_overrides_config(world.settings)
    query.assert_not_called()


@needs_permissions
def test_a_settings_folder_that_cannot_be_looked_into_is_not_an_absent_file(
    world: World,
) -> None:
    query = _built_in_pages(world)
    world.private_policy()
    world.settings.unlink()
    world.settings.parent.chmod(0)
    try:
        registry = world.publish()
        _assert_nothing_built_in(world)
    finally:
        world.settings.parent.chmod(0o700)

    _assert_not_proven(registry, "settings", EVERY)
    query.assert_not_called()


@pytest.mark.parametrize(
    "remove",
    [Path.unlink, lambda path: shutil.rmtree(path.parent)],
    ids=["no file", "no folder"],
)
def test_a_settings_file_that_was_never_made_names_nothing(
    world: World, remove
) -> None:
    remove(world.settings)

    chosen = registry_module.load_source_paths(world.settings)

    assert chosen["settings"].reason == "not there"
    assert chosen["notion_snapshot"] is not None
    assert registry_module.load_overrides_config(world.settings)[0] == (
        registry_module.DEFAULT_OVERRIDES
    )
