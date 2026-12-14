from pipeline.ingest.officials import parse_officials


def test_parse_officials_keeps_identified_umpires():
    box = {"officials": [
        {"official": {"id": 427129, "fullName": "Bruce Dreckman"}, "officialType": "Home Plate"},
        {"official": {"id": 575629, "fullName": "Shane Livensparger"}, "officialType": "First Base"},
        {"official": {}, "officialType": "Second Base"},
    ]}
    rows = parse_officials(777861, box)
    assert [(r["official_type"], r["official_id"]) for r in rows] == [("Home Plate", 427129), ("First Base", 575629)]
    assert parse_officials(1, {}) == []
