"""scripts/build_facility_sites_csv.py(D-196)の重複判定と備考の印。"""
import importlib.util
from collections import defaultdict
from pathlib import Path

spec = importlib.util.spec_from_file_location("bfs", Path(__file__).parent.parent / "scripts" / "build_facility_sites_csv.py")
bfs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bfs)


def _existing(kind, rows):
    out = {k: defaultdict(list) for k in bfs.COLUMNS}
    for r in rows:
        out[kind][r["municipality_code"]].append(r)
    return out


def test_facility_same_name_and_containment_are_duplicates():
    ex = _existing("facilities", [{"municipality_code": "02208", "municipality_name": "むつ市", "facility_name": "大畑中央公園(むつ市)"}])
    assert bfs.find_duplicate("facilities", "02208", "むつ市", {"facility_name": "大畑中央公園"}, ex)[0] == "同名"
    ex = _existing("facilities", [{"municipality_code": "02208", "municipality_name": "むつ市", "facility_name": "大畑中央公園多目的広場"}])
    assert bfs.find_duplicate("facilities", "02208", "むつ市", {"facility_name": "大畑中央公園"}, ex)[0] == "名前が包含"
    assert bfs.find_duplicate("facilities", "02209", "他市", {"facility_name": "大畑中央公園"}, ex) is None


def test_event_same_date_similar_name_is_duplicate_but_other_date_is_not():
    ex = _existing("events", [{"municipality_code": "13208", "municipality_name": "調布市", "event_name": "市民グラウンドゴルフ大会", "date_start": "2026-05-10"}])
    row = {"event_name": "市民グラウンド・ゴルフ大会(春)", "date_start": "2026-05-10"}
    assert bfs.find_duplicate("events", "13208", "調布市", row, ex)
    assert bfs.find_duplicate("events", "13208", "調布市", {"event_name": "市民グラウンドゴルフ大会", "date_start": "2026-06-10"}, ex) is None


def test_tag_note_marks_review_and_new_municipality():
    assert bfs.tag_note({"confidence": "medium", "note": "x"}, set(), "A市") == "【人の確認待ち】x"
    assert bfs.tag_note({"confidence": "high", "note": "x"}, {"A市"}, "A市") == "【新規の自治体】x"
    assert bfs.tag_note({"confidence": "low", "note": ""}, {"A市"}, "A市") == "【人の確認待ち】【新規の自治体】"
    assert bfs.tag_note({"confidence": "high", "note": "x"}, set(), "A市") == "x"
