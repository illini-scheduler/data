from pipeline.config import write_json


def test_write_json_is_utf8_and_compact_unless_pretty(tmp_path):
    path = tmp_path / "new" / "a.json"
    write_json(path, {"name": "Zoë", "n": [1, 2]})
    assert path.read_bytes() == '{"name":"Zoë","n":[1,2]}'.encode()
    write_json(path, {"b": 1, "a": 2}, pretty=True, sort_keys=True)
    assert path.read_bytes() == b'{\n "a": 2,\n "b": 1\n}\n'
    assert list(path.parent.iterdir()) == [path]  # nothing left beside it
