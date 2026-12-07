import json
import threading

import pytest

from app.shared.village_store import (
    VillageStore,
    build_village_db,
    iter_jsonl_records,
    read_meta,
)

ROWS = [
    {"id": "1", "name": "Nalsar", "district": "katihar", "state": "bihar", "lng": 87.5, "lat": 25.5},
    {"id": "2", "name": "NALSARA", "district": "bardhaman", "state": "west bengal"},
    {"id": "3", "name": "Kanalsar", "district": "Ahmedabad", "state": " gujarat ", "lng": 72.1, "lat": 22.9},
    {"id": "4", "name": "Nal", "district": "ahmedabad", "state": "gujarat"},
    {"id": "5", "name": "Anal Sarovar", "district": "ahmedabad", "state": "gujarat"},
    {"id": "6", "name": "Junk", "district": "x", "state": "0.0"},
    {"id": "7", "name": "Thiruvallur Village", "district": "Thiruvallur", "state": "tamil nadu"},
]


@pytest.fixture()
def store(tmp_path):
    db = tmp_path / "v.sqlite"
    build_village_db(ROWS, db, source="test")
    return VillageStore(db)


def test_meta_states_districts_and_coverage(store):
    meta = store.meta
    assert meta["rows"] == 7
    # junk "0.0" state dropped; padded " gujarat " stripped; sorted case-insensitively
    assert store.states() == ["bihar", "gujarat", "tamil nadu", "west bengal"]
    assert store.districts("gujarat") == ["Ahmedabad", "ahmedabad"]
    assert store.state_coverage("gujarat") == pytest.approx(1 / 3)
    assert store.state_coverage("bihar") == 1.0


def test_search_prefix_first_then_substring_within_first_letter(store):
    hits = store.search("nals", 10)
    names = [h["name"] for h in hits]
    # Prefix matches (name_l order) come first; "Kanalsar" starts with k → not in n-pool.
    assert names == ["Nalsar", "NALSARA"]
    assert set(hits[0]) == {"id", "name", "district", "state"}
    # Substring matches are limited to the same first-letter pool: "anal" finds
    # "Anal Sarovar" (prefix) and "Kanalsar"? no — k-pool ≠ a-pool.
    assert [h["name"] for h in store.search("anal", 10)] == ["Anal Sarovar"]
    # "Nal" pool: "nal" prefix hits only; substring "als" inside n-names only.
    assert [h["name"] for h in store.search("nals", 1)] == ["Nalsar"]


def test_search_whole_table_fallback_when_no_first_letter_pool(tmp_path):
    db = tmp_path / "v.sqlite"
    build_village_db(ROWS, db)
    s = VillageStore(db)
    # No names start with "l", so the substring search covers the whole table.
    names = sorted(h["name"] for h in s.search("lsar", 10))
    assert names == ["Kanalsar", "NALSARA", "Nalsar"]


def test_search_limit_returns_prefix_only(store):
    assert [h["name"] for h in store.search("nal", 2)] == ["Nal", "Nalsar"]


def test_record_by_id_and_centroid_update(store):
    rec = store.record_by_id(" 2 ")
    assert rec["name"] == "NALSARA" and "lng" not in rec
    assert store.update_centroids([(88.0, 23.2, "2"), (1.0, 1.0, "missing")]) == 2
    rec = store.record_by_id("2")
    assert (rec["lng"], rec["lat"]) == (88.0, 23.2)
    assert store.record_by_id("nope") is None


def test_bucket_rows_use_stripped_state(store):
    rows = store.bucket_rows("gujarat", "ahmedabad")
    assert [r["name"] for r in rows] == ["Anal Sarovar", "Kanalsar", "Nal"]
    assert all(r["state"] == "gujarat" for r in rows)


def test_jsonl_roundtrip_and_replace_reopens(tmp_path):
    src = tmp_path / "lookup.jsonl"
    src.write_text("\n".join(json.dumps(r) for r in ROWS[:2]) + "\n\n{\"id\": \"\", \"name\": \"x\"}\n")
    db = tmp_path / "v.sqlite"
    build_village_db(iter_jsonl_records(src), db)
    s = VillageStore(db)
    assert s.meta["rows"] == 2
    # Atomic replace by another builder → existing store sees the new file.
    build_village_db(ROWS, db)
    assert s.meta["rows"] == 7
    assert s.record_by_id("7")["name"] == "Thiruvallur Village"


def test_read_meta_rejects_missing_and_old_schema(tmp_path):
    assert read_meta(tmp_path / "none.sqlite") is None
    db = tmp_path / "v.sqlite"
    build_village_db(ROWS, db)
    import sqlite3

    c = sqlite3.connect(db)
    c.execute("UPDATE meta SET value='0' WHERE key='schema_version'")
    c.commit()
    c.close()
    assert read_meta(db) is None


def test_concurrent_threads_read(store):
    errors = []

    def worker():
        try:
            for _ in range(50):
                assert store.search("nals", 5)
                assert store.record_by_id("1")["name"] == "Nalsar"
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []


def test_watersheds_fuzzy_district_fallback(tmp_path, monkeypatch):
    from app.shared import watersheds as ws

    monkeypatch.setattr(ws, "_village_store", None)
    monkeypatch.setattr(ws, "warm_state_village_centroids_async", lambda _s: None)
    ws._set_village_indexes(list(ROWS))
    # "Tiruvallur" ↔ "Thiruvallur" via _norm_place_token
    rows = ws.list_villages_for_district("Tamil Nadu", "Tiruvallur")
    assert [r["id"] for r in rows] == ["7"]
    assert set(rows[0]) == {"id", "name", "district", "state"}
    assert [h["id"] for h in ws.search_villages("nalsar", limit=5)] == ["1", "2"]
    assert ws._village_record_by_id("3")["lng"] == 72.1
