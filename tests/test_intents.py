from datetime import datetime
from types import SimpleNamespace

from dailywallpaper.app import RealPipeline
from dailywallpaper.db import connect, migrate
from dailywallpaper.recommend import intents


def _db(tmp_path):
    conn = connect(tmp_path / "app.db")
    migrate(conn)
    return conn


def _search_intent(**overrides):
    base = {
        "kind": "search",
        "polarity": 1,
        "tags": [],
        "query_zh": "C罗",
        "query_en": "cristiano ronaldo",
        "confidence": 0.9,
    }
    base.update(overrides)
    return base


def test_validate_search_requires_a_query():
    assert intents._validate({"kind": "search", "tags": []}) is None


def test_validate_normalises_tags_and_polarity():
    intent = intents._validate(
        {"kind": "preference", "polarity": -1, "tags": ["Anime", "Neon"],
         "confidence": 0.9}
    )

    assert intent["kind"] == "preference"
    assert intent["polarity"] == -1
    assert intent["tags"] == ["anime", "neon"]


def test_validate_rejects_unknown_kinds():
    assert intents._validate({"kind": "nonsense", "tags": []}) is None


def test_store_list_and_remove(tmp_path):
    conn = _db(tmp_path)
    intent_id = intents.store(conn, _search_intent(), None, "想看C罗")

    listed = intents.list_intents(conn)
    assert listed[0]["id"] == intent_id
    assert intents.search_queries(conn)[0]["query_zh"] == "C罗"

    intents.remove_intent(conn, intent_id)
    assert intents.list_intents(conn) == []


def test_adding_or_removing_an_intent_marks_the_pool_stale(tmp_path):
    conn = _db(tmp_path)
    intent_id = intents.store(conn, _search_intent(), None, "想看C罗")
    assert conn.execute("select 1 from state where key='pool_dirty'").fetchone()
    conn.execute("delete from state where key='pool_dirty'")
    conn.commit()

    intents.remove_intent(conn, intent_id)

    assert conn.execute("select 1 from state where key='pool_dirty'").fetchone()


def test_a_changed_intent_reopens_today_and_drops_the_parked_pick(tmp_path):
    """2026-10-28 17:41 "想看c罗": six clicks of local stock, searched at midnight.

    The day was marked prepared and a pick was parked, both under the old
    intents; only the in-memory shortlist used to be cleared.
    """
    import json

    from dailywallpaper.state.machine import PREPARED_KEY

    conn = _db(tmp_path)
    conn.execute("insert into wallpapers(source,source_id,created_at) values('t','1','x')")
    conn.execute(
        "insert into decisions(decision_date,wallpaper_id,explore_score,"
        "personalize_score,final_score,reason,status,created_at)"
        " values('2026-10-28',1,0,0,0,'','shortlisted','x')"
    )
    decision_id = conn.execute("select max(id) from decisions").fetchone()[0]
    for key, value in (
        ("prepared_2026-10-28", "1"),
        ("prepare_retry_at_2026-10-28", "0"),
        (PREPARED_KEY, json.dumps({"wallpaper_id": 1, "decision_id": decision_id})),
    ):
        conn.execute("insert into state(key,value) values(?,?)", (key, value))
    # A taste verdict ("formulaic") gives way to a search; a quality one stays.
    from dailywallpaper.analysis.prompts import PROMPT_VERSION

    conn.execute("insert into wallpapers(source,source_id,created_at) values('t','2','x')")
    for wid, reason in ((1, "formulaic"), (2, "quality, formulaic")):
        conn.execute(
            "insert into rejections(wallpaper_id,reason,created_at) values(?,?,'x')",
            (wid, f"gate@{PROMPT_VERSION}: {reason}"),
        )
    conn.commit()
    pipeline = RealPipeline(
        SimpleNamespace(app=SimpleNamespace()), conn, None, [], None, None
    )
    pipeline.shortlist = ["stale"]
    pipeline._prepared_on = "prepared_2026-10-28"

    pipeline.invalidate(datetime(2026, 10, 28, 17, 41))

    assert pipeline.shortlist == []
    assert pipeline._prepared_on is None
    keys = {row[0] for row in conn.execute("select key from state")}
    assert not keys & {"prepared_2026-10-28", "prepare_retry_at_2026-10-28", PREPARED_KEY}
    assert conn.execute(
        "select status from decisions where id=?", (decision_id,)
    ).fetchone()[0] == "superseded"
    assert [row[0] for row in conn.execute("select wallpaper_id from rejections")] == [2]


def test_preference_terms_split_by_polarity(tmp_path):
    conn = _db(tmp_path)
    intents.store(
        conn,
        {"kind": "preference", "polarity": 1, "tags": ["surreal"],
         "query_zh": "", "query_en": "", "confidence": 0.9},
        None, "喜欢超现实",
    )
    intents.store(
        conn,
        {"kind": "preference", "polarity": -1, "tags": ["anime"],
         "query_zh": "", "query_en": "", "confidence": 0.9},
        None, "不要动漫",
    )

    boost, avoid, soft = intents.preference_terms(conn)

    assert "surreal" in boost
    assert "anime" in avoid
    assert soft == []


def test_a_local_note_only_softens(tmp_path):
    conn = _db(tmp_path)
    intents.store(
        conn,
        {"kind": "local", "polarity": -1, "tags": ["dark"],
         "query_zh": "", "query_en": "", "confidence": 0.9},
        7, "这张太暗",
    )

    boost, avoid, soft = intents.preference_terms(conn)

    assert "dark" in soft
    assert "dark" not in avoid


def test_search_intents_go_to_sources_that_can_search(tmp_path):
    conn = _db(tmp_path)
    intents.store(conn, _search_intent(), None, "想看C罗")
    pipeline = RealPipeline.__new__(RealPipeline)
    pipeline.conn = conn
    pipeline.cfg = SimpleNamespace(app=SimpleNamespace(max_analyses_per_day=40))
    calls = []

    def _found(source):
        from dailywallpaper.sources.base import Candidate

        return Candidate(source, "1", "t", "", "", "", "image", 0, 0, 0, [], {})

    class SteamWorkshopSource:
        def fetch(self, limit=None, query=None):
            calls.append(("steam", query, limit))
            return [_found("steam_workshop")]

    class WallhavenSource:
        def fetch(self, limit=None, query=None, max_pages=None):
            calls.append(("wallhaven", query, limit, max_pages))
            return [_found("wallhaven")]

    class BingSource:
        def fetch(self, limit=None):
            calls.append(("bing", None, None))
            return ["bing-item"]

    pipeline.sources = [SteamWorkshopSource(), WallhavenSource(), BingSource()]

    found = pipeline._fetch_search_candidates(
        datetime(2026, 10, 22, 9, 0), "2026-10-22"
    )

    # One search takes half the 40-analysis budget; Wallhaven only needs one
    # page (max_pages=1), Steam keeps its usual page size. Both are asked in
    # English: Steam's API matched "c罗" against the whole workshop.
    assert ("steam", "cristiano ronaldo", 20) in calls
    assert ("wallhaven", "cristiano ronaldo", 20, 1) in calls
    assert all(call[0] != "bing" for call in calls)
    assert len(found) == 2
    # The query each result answered rides along in its tags (and tags_json).
    assert all("search:cristiano ronaldo" in candidate.tags for candidate in found)


def test_a_search_hit_is_named_by_the_whole_query_not_a_character(tmp_path):
    conn = _db(tmp_path)
    intents.store(conn, _search_intent(query_zh="c罗"), None, "想看c罗")
    terms = intents.search_terms(conn)

    assert intents.matches_search(terms, "锻_C罗")
    assert intents.matches_search(terms, "4k8n1x", "Cristiano Ronaldo celebrating")
    # Real hits of 2026-11-21 that spell neither query: the search tag counts.
    assert intents.matches_search(
        terms, "CR7 RONALDO 4K -ZO6", '["Scene", "search:cristiano ronaldo"]',
        "Smiling man in red jacket",
    )
    assert not intents.matches_search(terms, "CR7 RONALDO 4K -ZO6", '["Scene"]')
    # What Steam's trend listing returned for "c罗" on 2026-11-21.
    for title in ("cherrycandy玛丽罗斯", "罗小黑派对", "斗罗大陆-比比东", "Forward Air Base"):
        assert not intents.matches_search(terms, title)
    assert not intents.matches_search([], "C罗")


def test_searched_for_pictures_take_every_other_place():
    from pathlib import Path

    from dailywallpaper.models import Decision

    def decision(wid, final, hit=False):
        return Decision(
            wallpaper_id=wid, image_path=Path("x"), scores=SimpleNamespace(quality=80),
            explore=0, personalize=0, final=final, reason="", search_hit=hit,
        )

    ordered = RealPipeline._order(
        [decision(1, 70), decision(2, 60), decision(3, 44.5, hit=True),
         decision(4, 44.2, hit=True), decision(5, 50)],
        datetime(2026, 11, 21, 12, 0),
    )

    assert [d.wallpaper_id for d in ordered] == [3, 1, 4, 2, 5]


def test_validate_tolerates_string_numbers():
    intent = intents._validate(
        {"kind": "preference", "polarity": "high", "tags": ["Fog"],
         "confidence": "0.8"}
    )

    assert intent["polarity"] == 1
    assert intent["confidence"] == 0.8


def test_the_same_search_is_stored_once(tmp_path):
    conn = _db(tmp_path)

    first = intents.store(conn, _search_intent(), None, "想看C罗")
    second = intents.store(conn, _search_intent(), None, "想看C罗")

    assert first == second
    assert len(intents.list_intents(conn)) == 1
