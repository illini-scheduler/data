import json

from tools import check_export


def write(tmp_path, n, search=True):
    (tmp_path / "meta.json").write_text(json.dumps({"n_courses": n}), encoding="utf-8")
    if search:
        (tmp_path / "search.json").write_text("[]", encoding="utf-8")
    return tmp_path


def test_a_whole_export_passes(tmp_path):
    assert check_export.problems(write(tmp_path, 7000), 7100) == []


def test_far_fewer_courses_than_the_site_serves_fails(tmp_path):
    found = check_export.problems(write(tmp_path, 3000), 7100)
    assert found == ["3000 courses, under 95% of the 7100 the site serves now"]


def test_missing_files_and_empty_exports_fail(tmp_path):
    assert check_export.problems(tmp_path, 7100) == ["meta.json is missing", "search.json is missing"]
    assert check_export.problems(write(tmp_path, 0), None) == ["meta.json has no courses"]


def test_without_a_current_count_only_the_files_are_checked(tmp_path):
    assert check_export.problems(write(tmp_path, 10), None) == []
