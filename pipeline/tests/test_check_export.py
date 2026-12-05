import json

from tools import check_export


def write(tmp_path, n, search=True, terms=None):
    meta = {"n_courses": n, "current_term": "2026-fa", "next_term": "2027-sp", "terms": terms or {}}
    (tmp_path / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
    if search:
        (tmp_path / "search.json").write_text("[]", encoding="utf-8")
    return tmp_path


def served(n=7100, **sources):
    return {"n_courses": n, "terms": {t.replace("_", "-"): {"source": s} for t, s in sources.items()}}


API = {"2026-fa": {"source": "cis-api"}, "2027-sp": {"source": "cis-api"}}
MIRROR = {"2026-fa": {"source": "wade-course-catalog"}, "2027-sp": {"source": "wade-course-catalog"}}


def test_a_whole_export_passes(tmp_path):
    assert check_export.problems(write(tmp_path, 7000), served()) == []


def test_far_fewer_courses_than_the_site_serves_fails(tmp_path):
    found = check_export.problems(write(tmp_path, 3000), served())
    assert found == ["3000 courses, under 95% of the 7100 the site serves now"]


def test_missing_files_and_empty_exports_fail(tmp_path):
    assert check_export.problems(tmp_path, served()) == ["meta.json is missing", "search.json is missing"]
    assert check_export.problems(write(tmp_path, 0), None) == ["meta.json has no courses"]


def test_without_a_current_meta_only_the_files_are_checked(tmp_path):
    assert check_export.problems(write(tmp_path, 10), None) == []


def test_a_term_the_site_has_from_the_api_is_not_replaced_by_the_mirror(tmp_path):
    # 2026-12-05: the nightly started at 11:49am Central, read both terms from the mirror and lost restrictions (#10)
    now = served(**{"2026_fa": "cis-api", "2027_sp": "cis-api"})
    found = check_export.problems(write(tmp_path, 7015, terms=MIRROR), now)
    assert [p.split(" from ")[0] for p in found] == ["2026-fa", "2027-sp"]
    assert check_export.problems(write(tmp_path, 7015, terms=API), now) == []


def test_the_mirror_may_replace_the_mirror_and_the_api_may_replace_either(tmp_path):
    now = served(**{"2026_fa": "wade-course-catalog", "2027_sp": "wade-course-catalog"})
    assert check_export.problems(write(tmp_path, 7015, terms=MIRROR), now) == []
    assert check_export.problems(write(tmp_path, 7137, terms=API), now) == []


def test_a_new_next_term_has_nothing_to_compare_with(tmp_path):
    now = served(**{"2026_sp": "cis-api", "2026_fa": "cis-api"})
    assert check_export.problems(write(tmp_path, 7100, terms=MIRROR | {"2026-fa": {"source": "cis-api"}}), now) == []
