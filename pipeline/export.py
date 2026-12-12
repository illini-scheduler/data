"""Export compact JSON for the static site (web/public/data/).

    meta.json                 build info, terms + snapshot dates, GPA windows, RMP status, match report
    search.json               every course with a page + instructors teaching next term (home search)
    geneds.json               gen-ed finder rows (next term)
    crns.json                 CRN -> course, section code and type, per live term (search by CRN; loaded on demand)
    course/{SUBJ}/{NUM}.json  everything the course page and schedule builder need for one course
"""

from __future__ import annotations

import itertools
import json
import os
import re
import shutil
import sqlite3
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any

from .buildings import CREDIT as BUILDINGS_CREDIT
from .buildings import export_rows as building_rows
from .config import WEB_DATA
from .course_explorer import CENTRAL
from .fetch import CURRENT_TERM, NEXT_TERM, SUMMER_TERM, WINTER_TERM
from .materials_text import ICLICKER_GUIDE, ICLICKER_NOTES
from .names import alias_key, load_aliases, parse_name, term_order
from .offerings import pattern_code
from .renumbered import Renamer
from .rmp import course_code, fits_subject
from .terms import Terms, open_terms
from .transit import export_doc as transit_doc

REPO_URL = "https://github.com/illini-scheduler/illini-scheduler"
SITE_URL = os.environ.get("SITE_URL", "https://illini-scheduler.github.io/illini-scheduler")
# live.json is no longer written: seat status isn't tracked (illini-scheduler#408, #9). The field stays in meta.json
# until a format change removes it (illini-scheduler docs/API.md).
LIVE_URL = os.environ.get(
    "LIVE_SEATS_URL", "https://raw.githubusercontent.com/illini-scheduler/data/live-seats/live.json")
RECENT_EVENT_DAYS = 7  # "Just opened" page window
ONLINE_TYPES = {"ONL", "OLC", "OLD", "OD", "OLB"}
MAX_BUNDLES = 400
REVIEWS_PER_COURSE = 6  # RMP snippets per professor on a course page, that course's first (D18.4)
# meta.json format_version (docs/API.md): raise it when an exported field is renamed or removed, or changes meaning or
# units, and say so in the CHANGELOG. New fields don't change it.
DATA_FORMAT = 1


def r3(x: float | None) -> float | None:
    return None if x is None else round(float(x), 3)


def credit_range(text: str) -> list[float]:
    nums = [float(n) for n in re.findall(r"\d+(?:\.\d+)?", text or "")]
    if not nums:
        return [0, 0]
    return [min(nums), max(nums)]


def pct(row: sqlite3.Row) -> dict[str, float | None]:
    return {"A": r3(row["pct_A"]), "B": r3(row["pct_B"]), "C": r3(row["pct_C"]), "DF": r3(row["pct_DF"]),
            "W": r3(row["pct_W"])}


def status_open(status: str) -> bool | None:
    s = (status or "").lower()
    if not s:
        return None
    return "open" in s


def _clash(a: dict, b: dict) -> bool:
    """Two meetings overlap: a shared day, overlapping times and parts of term that overlap (first-half "A" and
    second-half "B" never do). Untimed meetings never clash. Mirrors meetingsConflict in web/lib/schedule.ts."""
    if a["s"] is None or a["e"] is None or b["s"] is None or b["e"] is None or not a["d"] & b["d"]:
        return False
    if {a["part"], b["part"]} == {"A", "B"}:
        return False
    return bool(a["s"] < b["e"] and b["s"] < a["e"])


def bundles(sections: list[dict], include_special: bool = True) -> list[list[dict]]:
    """Valid section bundles (lecture + its linked discussion/lab...) whose meetings don't clash with each other.
    Without `include_special`, sections flagged special (D9.3) are left out, as the schedule builder does by default.
    Mirrors buildBundles in web/lib/schedule.ts; fixtures/bundle-parity.json holds cases both copies check."""
    groups: dict[str, list[dict]] = defaultdict(list)
    for s in sections:
        if include_special or not s.get("special"):
            groups[s["group"]].append(s)
    out: list[list[dict]] = []
    for secs in groups.values():
        by_comp: dict[str, list[dict]] = defaultdict(list)
        for s in secs:
            by_comp[s["component"]].append(s)
        if "primary" not in by_comp:
            continue
        for combo in itertools.product(*by_comp.values()):
            mtgs = [{**m, "part": s.get("part") or "1"} for s in combo for m in s["meetings"]]
            if any(_clash(a, b) for a, b in itertools.combinations(mtgs, 2)):
                continue
            out.append(list(combo))
            if len(out) >= MAX_BUNDLES:
                return out
    return out


OPT_CLOSED, OPT_WITH_SPECIAL, OPT_BY_DEFAULT = 1, 2, 4


def bundle_opts(sections: list[dict]) -> list[list[int]]:
    """The distinct ways to take a course, for the gen-ed finder's check against the schedule builder's must-haves
    (fitsTimes in web/lib/geneds.ts): [earliest start, latest end, day mask, flags] over the bundle's timed meetings,
    [-1, -1, 0, flags] when none is timed. Flags: 1 = a section was Closed at the last check, 2 = the builder makes
    this bundle when special sections are allowed, 4 = it makes it by default (special sections left out)."""
    seen: dict[tuple[int, int, int, int], int] = {}
    for flag, include in ((OPT_WITH_SPECIAL, True), (OPT_BY_DEFAULT, False)):
        for b in bundles(sections, include_special=include):
            timed = [m for s in b for m in s["meetings"] if m["s"] is not None]
            days = 0
            for m in timed:
                days |= m["d"]
            closed = int(any("closed" in (s.get("status") or "").lower() for s in b))
            key = (min((m["s"] for m in timed), default=-1),
                   max((m["e"] for m in timed if m["e"] is not None), default=-1), days, closed)
            seen[key] = seen.get(key, 0) | flag
    return [[st, en, d, closed | fl] for (st, en, d, closed), fl in sorted(seen.items())]


def load_profile(js: str | None) -> dict | None:
    if not js:
        return None
    p = json.loads(js)
    return p if any(v["value"] != "unknown" for v in p.values()) else None


def run(conn: sqlite3.Connection, out_dir: Path = WEB_DATA, rename: Renamer | None = None,
        today: str | None = None) -> str:
    """`rename`: the renumbered courses the earlier stages merged (#29), to label old terms and redirect old pages.
    `today`: the date in Central time (default tonight's), for which terms are still open."""
    rn = rename or Renamer(())
    conn.row_factory = sqlite3.Row
    if out_dir.exists():
        shutil.rmtree(out_dir)
    (out_dir / "course").mkdir(parents=True)
    meta_rows = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM meta")}
    terms = {r["term"]: dict(r) for r in conn.execute("SELECT * FROM terms")}
    # the terms students can plan (meta.json `open_terms`, #31): sections are exported for those and the current term
    tonight = Terms(CURRENT_TERM, NEXT_TERM, WINTER_TERM, SUMMER_TERM, ())
    today = today or datetime.now(CENTRAL).date().isoformat()
    open_list, open_notes = open_terms(tonight, json.loads(meta_rows.get("term_dates") or "{}"), today, set(terms))
    for n in open_notes:
        print(f"note: {n}", file=sys.stderr)
    live_terms = sorted({t for t in (CURRENT_TERM, NEXT_TERM) if t in terms} | set(open_list), key=term_order)

    # ---- instructors -------------------------------------------------------------------------------------
    people = {r["instructor_key"]: dict(r) for r in conn.execute("SELECT * FROM instructors")}
    # teaching awards per instructor, newest six, as course pages' `tre` and lists' `aw` have them
    awards = {k: tre for k, p in people.items() if (tre := json.loads(p.get("excellent_terms") or "[]")[:6])}
    rmp = {r["rmp_id"]: dict(r) for r in conn.execute("SELECT * FROM rmp")}
    alias = load_aliases(conn)

    def ikey(raw: str, subject: str, number: str = "") -> str:
        k = alias_key(alias, raw, subject, number)
        if k:
            return k
        p = parse_name(raw)
        return f"{p.last}|{p.first_initial}" if p else raw

    # Full last names as Course Explorer prints them (the GPA dataset clips long names at 25 chars).
    ce_last: dict[str, str] = {}
    for (raw, _subj, _num), k in alias.items():
        last = raw.split(",")[0].strip()
        if len(last) > len(ce_last.get(k, "")):
            ce_last[k] = last

    def display(key: str, fallback: str = "") -> str:
        if key in people:
            disp = str(people[key]["display_name"])
            full = ce_last.get(key, "")
            if " " in disp and full:
                first, gpa_last = disp.split(" ", 1)
                if full.lower().startswith(gpa_last.lower()) and len(full) > len(gpa_last):
                    return f"{first} {full}"
            return disp
        p = parse_name(fallback)
        return p.display if p else fallback or key

    def rmp_block(key: str, subject: str, number: str = "") -> dict | None:
        """The instructor's RMP profile as a page for `subject` shows it, or None when the profile doesn't fit that
        subject (rmp.fits_subject). With `number`, that course's reviews come first, REVIEWS_PER_COURSE at most."""
        rid = people.get(key, {}).get("rmp_id")
        if not rid or rid not in rmp:
            return None
        t = rmp[rid]
        reviews = json.loads(t["reviews_json"] or "[]")
        if not fits_subject(subject, t["department"] or "", reviews):
            return None
        here = f"{subject}{number}"
        reviews = sorted(reviews, key=lambda r: course_code(r.get("course", "")) != here)[:REVIEWS_PER_COURSE]
        return {"id": rid, "url": f"https://www.ratemyprofessors.com/professor/{rid}", "rating": t["avg_rating"],
                "difficulty": t["avg_difficulty"], "would_take_again": t["would_take_again_pct"],
                "num_ratings": t["num_ratings"], "tags": json.loads(t["top_tags"] or "[]"),
                "reviews": reviews, "fetched_at": t["fetched_at"]}

    # ---- per-course gathering ---------------------------------------------------------------------------
    courses: dict[tuple[str, str], dict[str, dict]] = defaultdict(dict)
    for r in conn.execute("SELECT * FROM courses"):
        courses[(r["subject"], r["number"])][r["term"]] = dict(r)
    gpa_course = {(r["subject"], r["number"]): dict(r) for r in conn.execute("SELECT * FROM gpa_course")}
    gpa_terms: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for r in conn.execute("SELECT * FROM gpa_course_term"):
        was = rn.former(r["subject"], r["number"], r["term"])
        gpa_terms[(r["subject"], r["number"])].append(
            {"term": r["term"], "gpa": r3(r["avg_gpa"]), "students": r["students"], "pct": pct(r),
             **({"as": was} if was else {})})
    gpa_inst: dict[tuple[str, str], dict[str, dict]] = defaultdict(dict)
    for r in conn.execute("SELECT * FROM gpa_instructor_course"):
        gpa_inst[(r["subject"], r["number"])][r["instructor_key"]] = {
            "avg": r3(r["avg_gpa"]), "recent": r3(r["recent_avg_gpa"]), "students": r["students"],
            "n_terms": r["n_terms"], "first_term": r["first_term"], "last_term": r["last_term"],
            "delta": r3(r["delta_vs_course"]), "limited": bool(r["limited_data"]), "pct": pct(r),
            "raw": r["instructor_name"]}
    patterns = {(r["subject"], r["number"]): dict(r) for r in conn.execute("SELECT * FROM offering_pattern")}
    offerings: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for r in conn.execute("SELECT * FROM offerings"):
        was = rn.former(r["subject"], r["number"], r["term"])
        offerings[(r["subject"], r["number"])].append(
            {"term": r["term"], "n_sections": r["n_sections"], "online_share": r3(r["online_share"]),
             "instructors": [p.strip() for p in (r["instructors"] or "").split(";") if p.strip()],
             **({"as": was} if was else {})})
    changes: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for r in conn.execute("SELECT * FROM course_changes"):
        changes[(r["subject"], r["number"])].append({"term": r["term"], "field": r["field"], "summary": r["summary"]})
    materials = {(r["term"], r["subject"], r["number"]): json.loads(r["items_json"])
                 for r in conn.execute("SELECT * FROM materials")}
    exam: dict[tuple[str, str], dict[str, dict]] = defaultdict(dict)
    for r in conn.execute("SELECT * FROM exam_format"):
        p = load_profile(r["profile_json"])
        if p:
            exam[(r["subject"], r["number"])][r["instructor_key"]] = p
    geneds = {(r["subject"], r["number"]): dict(r) for r in conn.execute("SELECT * FROM geneds")}
    subjects = {r["subject"]: r["name"] for r in conn.execute("SELECT * FROM subjects")}
    sections: dict[tuple[str, str], dict[str, list[dict]]] = defaultdict(lambda: defaultdict(list))
    meet: dict[tuple[str, str], list[dict]] = defaultdict(list)
    qmarks = ",".join("?" * len(live_terms))
    for r in conn.execute(f"SELECT * FROM meetings WHERE term IN ({qmarks})", live_terms):
        meet[(r["term"], r["crn"])].append(
            {"d": r["days"], "s": r["start_time"], "e": r["end_time"], "b": r["building"] or "", "r": r["room"] or ""})
    # final exams per section: [date, start, end, type]; "Conflict" rows are the make-up slot (finalexam.xml, #11)
    finals: dict[tuple[str, str], list[list]] = defaultdict(list)
    fx_sql = "SELECT term, crn, date, start_time, end_time, type FROM final_exams"
    for r in conn.execute(f"{fx_sql} WHERE term IN ({qmarks}) ORDER BY date, start_time", live_terms):
        finals[(r[0], r[1])].append([r[2], r[3], r[4], r[5]])
    for r in conn.execute(f"SELECT * FROM sections WHERE term IN ({qmarks}) ORDER BY section_code", live_terms):
        raws = [p.strip() for p in (r["instructors_raw"] or "").split(";") if p.strip()]
        sections[(r["subject"], r["number"])][r["term"]].append({
            "crn": r["crn"], "code": r["section_code"], "type": r["type"], "type_name": r["type_name"],
            "component": r["component"], "group": r["link_group"], "part": r["part_of_term"] or "1",
            # No seat status (illini-scheduler#408, #9): empty even when the mirror's CSV still has an old one, so
            # every term's status_known is false. The fields stay until a format change removes them.
            "status": "", "status_code": r["status_code"], "status_at": "", "status_since": "",
            "credits": r["section_credit_hours"] or "", "title": r["section_title"] or "",
            "text": " ".join(filter(None, (r["section_text"], r["section_notes"]))),
            "meetings": meet.get((r["term"], r["crn"]), []),
            "instructors": [ikey(x, r["subject"], r["number"]) for x in raws], "instructors_raw": raws,
            "special": "",
            **({"fx": finals[(r["term"], r["crn"])]} if (r["term"], r["crn"]) in finals else {}),
        })
    notes = _load_notes()
    for by_term in sections.values():
        for secs in by_term.values():
            flag_special(secs)

    keys = {k for k, ts in courses.items() if any(t in ts for t in live_terms)}

    def formerly(key: tuple[str, str]) -> list[dict]:
        """A renumbered course's old number, with the last term the data has under it (#29)."""
        out = []
        for x in rn.by_new.get(key, []):
            seen = [o["term"] for o in offerings.get(key, []) if o.get("as") == x.old_code]
            seen += [t["term"] for t in gpa_terms.get(key, []) if t.get("as") == x.old_code]
            out.append({"code": x.old_code, "until": max(seen, key=term_order) if seen else None, "source": x.source})
        return out
    keys |= {k for k, g in gpa_course.items() if g["recent_avg_gpa"] is not None}
    search_courses, gened_rows = [], []
    summaries: dict[str, dict] = {}  # per-course facts for the degree checklist (degrees.export)
    teach_next: dict[str, set[str]] = defaultdict(set)
    n_files = 0
    recent_terms = meta_rows.get("gpa_recent", "").split(",")
    for key in sorted(keys):
        subj, num = key
        recs = courses.get(key, {})
        latest_term = max(recs, key=term_order) if recs else None
        rec = recs.get(latest_term, {}) if latest_term else {}
        g = gpa_course.get(key)
        title = rec.get("title") or (g or {}).get("title") or f"{subj} {num}"
        codes = (rec.get("gened_codes") or "").split()
        gen = geneds.get(key)
        if gen:
            codes = sorted(set(codes) | set(gen["codes"].split()))
        cats = sorted({GENED_CAT.get(c, c) for c in codes})
        term_blocks: dict[str, Any] = {}
        inst_keys: dict[str, set[str]] = defaultdict(set)
        for t in live_terms:
            secs = sections[key].get(t, [])
            if not secs and t not in (CURRENT_TERM, NEXT_TERM):
                continue  # an open summer or winter only where the course has sections
            if not secs and t not in recs:
                continue
            known = any(s["status"] for s in secs)
            prim = [s for s in secs if s["component"] == "primary"]
            n_open = sum(1 for s in prim if status_open(s["status"])) if known else None
            term_blocks[t] = {"label": terms[t]["label"], "checked_at": terms[t]["checked_at"],
                              "source": terms[t]["source"], "status_known": known,
                              "n_primary": len(prim), "n_open": n_open, "sections": secs}
            if (t, subj, num) in materials:
                term_blocks[t]["materials"] = materials[(t, subj, num)]
            for s in secs:
                for k in s["instructors"]:
                    inst_keys[k].add(t)
                    if t == NEXT_TERM:
                        teach_next[k].add(f"{subj} {num}")
        raw_for: dict[str, str] = {}
        for t in term_blocks.values():
            for s in t["sections"]:
                for k, raw in zip(s["instructors"], s["instructors_raw"], strict=False):
                    raw_for.setdefault(k, raw)
        inst_out = {}
        all_inst = set(inst_keys) | set(gpa_inst.get(key, {}))
        for k in all_inst:
            gi = gpa_inst.get(key, {}).get(k)
            inst_out[k] = {
                "name": display(k, raw_for.get(k) or (gi or {}).get("raw", "")),
                "teaching": sorted(inst_keys.get(k, set()), key=term_order),
                "gpa": {kk: vv for kk, vv in gi.items() if kk != "raw"} if gi else None,
                "rmp": rmp_block(k, subj, num),
                "exam": exam.get(key, {}).get(k),
                "tre": awards.get(k, []),
                "in_gpa_dataset": k in people and k in gpa_inst.get(key, {}),
            }
        pat = patterns.get(key)
        ch = sorted(changes.get(key, []), key=lambda c: (term_order(c["term"]), c["field"]), reverse=True)
        recent_ch = [c for c in ch if c["term"] in live_terms]
        biggest = next((c for c in recent_ch if c["field"] == "number"), None) or next(
            (c for c in recent_ch if c["field"] in ("prereq_text", "credit_hours", "title", "gened_codes", "delivery")),
            recent_ch[0] if recent_ch else None)
        gpa_block = None
        if g:
            gpa_block = {
                "avg": r3(g["avg_gpa"]), "recent": r3(g["recent_avg_gpa"]), "students": g["students"],
                "recent_students": g["recent_students"], "terms_covered": g["terms_covered"],
                "first_term": g["first_term"], "last_term": g["last_term"],
                "recent_terms": [recent_terms[0], recent_terms[-1]] if recent_terms[0] else [],
                "pct": {"A": r3(g["pct_A"]), "B": r3(g["pct_B"]), "C": r3(g["pct_C"]), "DF": r3(g["pct_DF"]),
                        "W": r3(g["pct_W"])},
                "by_term": sorted(gpa_terms.get(key, []), key=lambda x: term_order(x["term"])),
            }
        doc = {
            "subject": subj, "number": num, "title": title, "subject_name": subjects.get(subj, ""),
            "credits": rec.get("credit_hours", ""), "credit_range": credit_range(rec.get("credit_hours", "")),
            "description": rec.get("description", ""), "prereq": rec.get("prereq_text", ""),
            "section_info": rec.get("section_info_text", ""), "schedule_info": rec.get("schedule_info_text", ""),
            "latest_term": latest_term, "geneds": {"codes": codes, "categories": cats},
            "gpa": gpa_block,
            "pattern": {"label": pat["label"], "target": pat["next_term"], "likelihood": pat["likelihood"],
                        "reason": pat["reason"]} if pat else None,
            "history": sorted(offerings.get(key, []), key=lambda o: term_order(o["term"])),
            "terms": term_blocks, "instructors": inst_out, "changes": ch, "biggest_change": biggest,
            "exam_course": exam.get(key, {}).get("*"),
            "notes": notes.get(key, []),
            "seat_events": [],
            "formerly": formerly(key),
        }
        d = out_dir / "course" / subj
        d.mkdir(exist_ok=True)
        (d / f"{num}.json").write_text(json.dumps(doc, separators=(",", ":")))
        n_files += 1
        nxt = term_blocks.get(NEXT_TERM)
        summaries[f"{subj} {num}"] = course_summary(g, nxt, rec, gpa_inst.get(key, {}), display,
                                                    lambda k, s=subj: rmp_block(k, s), raw_for, awards)
        search_courses.append({
            "s": subj, "n": num, "t": title, "c": rec.get("credit_hours", "").replace(" hours.", ""),
            "g": codes, "gpa": r3(g["recent_avg_gpa"] if g and g["recent_avg_gpa"] is not None else
                                  (g["avg_gpa"] if g else None)),
            "nx": int(bool(nxt and nxt["sections"])),
            "cu": int(bool(term_blocks.get(CURRENT_TERM, {}).get("sections"))),
            **({"f": [f["code"] for f in doc["formerly"]]} if doc["formerly"] else {}),
            **({"o": pattern_code(pat["label"])} if pat else {}),  # when it usually runs (four-year plan, #116)
        })
        if codes and ((nxt and nxt["sections"]) or gen):
            nxt = nxt or {"sections": [], "n_primary": 0, "n_open": None, "status_known": False}
            secs = [s for s in nxt["sections"] if s["status_code"] != "P"]
            best = None
            for k in teach_next_course(nxt):
                gi = gpa_inst.get(key, {}).get(k)
                if gi and gi["students"] >= 60 and (best is None or (gi["recent"] or gi["avg"]) > best["gpa"]):
                    best = {"key": k, "name": display(k), "gpa": gi["recent"] or gi["avg"], "students": gi["students"]}
            rmp_best = max((b["rating"] for k in teach_next_course(nxt) if (b := rmp_block(k, subj)) and b["rating"]),
                           default=None)
            gened_rows.append({
                "s": subj, "n": num, "t": title, "codes": codes, "cats": cats,
                "cr": credit_range(rec.get("credit_hours", "")),
                "gpa": r3(g["recent_avg_gpa"]) if g else None, "gpaN": g["recent_students"] if g else 0,
                "pctA": r3(g["pct_A"]) if g else None, "pctW": r3(g["pct_W"]) if g else None,
                "nSec": nxt["n_primary"], "nOpen": nxt["n_open"], "statusKnown": nxt["status_known"],
                "best": best, "rmp": rmp_best, "opts": bundle_opts(secs),
                # an online section next term: the gen-ed finder's Online filter (docs/API.md `onl`)
                **({"onl": 1} if any(o["term"] == NEXT_TERM and (o["online_share"] or 0) > 0
                                     for o in offerings.get(key, [])) else {}),
                "profs": summaries[f"{subj} {num}"]["profs"],  # best-pick score inputs (web/lib/rank.ts)
            })

    inst_index = sorted(
        ({"name": display(k), "k": k, "c": sorted(v)} for k, v in teach_next.items()), key=lambda x: str(x["name"]))
    (out_dir / "search.json").write_text(json.dumps({"courses": search_courses, "instructors": inst_index},
                                                    separators=(",", ":")))
    (out_dir / "geneds.json").write_text(json.dumps(gened_rows, separators=(",", ":")))
    # old course URLs -> the renumbered course's page, for the 404 page (an old number with its own page keeps it)
    redirects = {x.old_code: x.new_code for x in rn.links if x.old not in keys and x.new in keys}
    (out_dir / "renumbered.json").write_text(json.dumps(redirects, separators=(",", ":")))
    (out_dir / "crns.json").write_text(json.dumps(crn_index(sections, keys, live_terms), separators=(",", ":")))
    # where each meeting's building (`b`) is, from OpenStreetMap (#93); empty when OSM couldn't be reached
    places = building_rows(conn)
    (out_dir / "buildings.json").write_text(json.dumps(
        {"credit": BUILDINGS_CREDIT, "osm_base": meta_rows.get("buildings_osm_base") or None, "buildings": places},
        separators=(",", ":"), ensure_ascii=False), encoding="utf-8")
    # MTD's timetable near campus and places to live (#96); loaded by the builder's Getting there tab
    (out_dir / "transit.json").write_text(json.dumps(transit_doc(conn), separators=(",", ":"), ensure_ascii=False),
                                             encoding="utf-8")
    titles = {(c["s"], c["n"]): c["t"] for c in search_courses}
    sec_info = {(t, sec["crn"]): (sec["type_name"] or sec["type"] or "",
                                  [display(k, raw) for k, raw in zip(sec["instructors"], sec["instructors_raw"],
                                                                     strict=True)])
                for by_term in sections.values() for t, secs in by_term.items() for sec in secs}
    write_seat_feeds(out_dir, [], titles, sec_info)
    meta = {
        "format_version": DATA_FORMAT,
        "built_at": meta_rows.get("built_at"), "current_term": CURRENT_TERM, "next_term": NEXT_TERM,
        "open_terms": open_list,
        "terms": {t: {k: terms[t][k] for k in ("label", "source", "checked_at")} for t in live_terms},
        "gpa": {"window": meta_rows.get("gpa_window", "").split(","), "recent": recent_terms,
                "snapshot": meta_rows.get("gpa_snapshot")},
        "geneds_snapshot": meta_rows.get("geneds_snapshot"),
        "rmp_status": meta_rows.get("rmp_status", "unavailable: not run"),
        "match_report": json.loads(meta_rows.get("match_report", "{}")),
        "buildings": {"osm_base": meta_rows.get("buildings_osm_base") or None, "located": len(places),
                      "share": float(meta_rows.get("buildings_share") or 0)},
        "transit_feed_end": meta_rows.get("transit_feed_end") or None,
        "repo_url": REPO_URL, "live_url": LIVE_URL, "n_courses": n_files,
        "history_terms": sorted(terms, key=term_order),
        "term_dates": json.loads(meta_rows.get("term_dates") or "{}"),
        "score_priors": score_priors(gpa_course.values(), rmp.values()),
        "iclicker_notes": [{"text": n, "url": ICLICKER_GUIDE} for n in ICLICKER_NOTES],
    }
    (out_dir / "meta.json").write_text(json.dumps(meta, indent=1))
    from .degrees import export as export_degrees

    deg = export_degrees(conn, out_dir, summaries)
    from .ap_credit import IB, TEST
    from .ap_credit import export as export_ap_credit

    ap = export_ap_credit(conn, out_dir)
    ib = export_ap_credit(conn, out_dir, kind=IB)
    ib += ", " + export_ap_credit(conn, out_dir, kind=TEST)
    from .summer import export as export_summer

    regular = tuple(t for t in (CURRENT_TERM, NEXT_TERM) if t in terms)
    summer = export_summer(conn, out_dir, regular, keys)  # `page` means a course file was written
    winter = export_summer(conn, out_dir, regular, keys, season="wi")
    return (f"{n_files} course files, {len(gened_rows)} gen-ed rows, {len(inst_index)} instructors, {deg}, {ap}, "
            f"{ib}, {summer}, {winter} -> {out_dir}")


def course_summary(g: dict | None, nxt: dict | None, rec: dict, gi: dict[str, dict], display: Any, rmp_block: Any,
                   raw_for: dict[str, str], awards: dict[str, list[str]] | None = None) -> dict:
    """What a list of courses (the degree checklist) needs about one course: recent GPA with its sample size, its
    shares of A grades and withdrawals, next-term lecture counts, the prerequisite text, and each next-term
    lecturer's best-pick score inputs (web/lib/rank.ts `DegreeProf`): their GPA difference, own GPA, % A, % W, terms
    taught and teaching awards, as the course page's `instructors` has them."""
    profs = []
    for k in teach_next_course(nxt) if nxt else []:
        mine = [s for s in nxt["sections"] if s["component"] == "primary" and k in s["instructors"]]  # type: ignore[index]
        known = any(s["status"] for s in mine)
        ig = gi.get(k)
        rb = rmp_block(k)
        profs.append({
            "k": k, "name": display(k, raw_for.get(k, "")),
            "d": ig["delta"] if ig else None, "dn": ig["students"] if ig else 0,
            "g": (ig["recent"] or ig["avg"]) if ig else None,  # their own GPA in this course (degree checklist)
            "a": ig["pct"]["A"] if ig else None, "w": ig["pct"]["W"] if ig else None,
            "t": (ig["n_terms"] or 0) if ig else 0, "aw": (awards or {}).get(k, []),
            "rmp": [rb["rating"], rb["difficulty"], rb["would_take_again"], rb["num_ratings"]]
            if rb and rb["num_ratings"] else None,
            "open": [sum(1 for s in mine if status_open(s["status"])), len(mine)] if known else None,
        })
    recent = g is not None and g["recent_avg_gpa"] is not None
    return {
        "gpa": r3(g["recent_avg_gpa"] if recent else g["avg_gpa"]) if g else None,  # type: ignore[index]
        "gn": (g["recent_students"] if recent else g["students"]) if g else 0,  # type: ignore[index]
        "pa": r3(g["pct_A"]) if g else None, "pw": r3(g["pct_W"]) if g else None,  # type: ignore[index]
        "nx": int(bool(nxt and nxt["sections"])),
        "nSec": nxt["n_primary"] if nxt else 0, "nOpen": nxt["n_open"] if nxt else None,
        "known": bool(nxt and nxt["status_known"]), "pre": rec.get("prereq_text", ""), "profs": profs[:6],
    }


def crn_index(sections: dict[tuple[str, str], dict[str, list[dict]]], keys: set[tuple[str, str]],
              terms: list[str]) -> dict[str, dict[str, list[str]]]:
    """{term: {crn: [subject, number, section code, type name]}} for every section of a course with a page,
    next term first, so the search box can find a section by its CRN."""
    out: dict[str, dict[str, list[str]]] = {}
    for t in sorted(terms, key=lambda t: t != NEXT_TERM):
        rows: dict[str, list[str]] = {}
        for key in sorted(keys):
            for sec in sections.get(key, {}).get(t, []):
                if sec["crn"]:
                    rows[sec["crn"]] = [key[0], key[1], sec["code"], sec["type_name"] or sec["type"]]
        if rows:
            out[t] = rows
    return out


def score_priors(gpa_rows: Any, rmp_rows: Any) -> dict:
    """Averages the web app's "best pick" score shrinks small samples toward (docs/DECISIONS.md D13): the
    student-weighted recent GPA of each subject and of campus, and the mean RMP quality / difficulty /
    would-take-again over every UIUC instructor with at least one rating (each instructor counts once)."""
    by_subj: dict[str, list[float]] = defaultdict(lambda: [0.0, 0.0])
    for g in gpa_rows:
        if g["recent_avg_gpa"] is not None and g["recent_students"]:
            acc = by_subj[g["subject"]]
            acc[0] += g["recent_avg_gpa"] * g["recent_students"]
            acc[1] += g["recent_students"]
    tot = [sum(a[0] for a in by_subj.values()), sum(a[1] for a in by_subj.values())]
    rated = [t for t in rmp_rows if (t["num_ratings"] or 0) > 0 and t["avg_rating"] is not None]
    wta = [w for t in rated if (w := t["would_take_again_pct"]) is not None and w >= 0]
    diff = [t["avg_difficulty"] for t in rated if t["avg_difficulty"] is not None]

    def mean(xs: list[float]) -> float | None:
        return round(sum(xs) / len(xs), 3) if xs else None

    return {
        "subject_gpa": {s: round(a[0] / a[1], 3) for s, a in sorted(by_subj.items()) if a[1]},
        "campus_gpa": round(tot[0] / tot[1], 3) if tot[1] else None,
        "rmp": {"quality": mean([t["avg_rating"] for t in rated]), "difficulty": mean(diff),
                "would_take_again": mean(wta), "n_instructors": len(rated)},
    }


SPECIAL_NOTE = re.compile(r"reserved for|learning community|is for students (?:at|in|of)|only for students", re.I)


def is_open(status: str) -> bool:
    return "open" in (status or "").lower()


def section_fields(info: tuple[str, list[str]] | None) -> dict:
    """A seat event's section type (`y`) and instructor names (`i`), left out when unknown."""
    if not info:
        return {}
    kind, people = info
    return {**({"y": kind} if kind else {}), **({"i": people} if people else {})}


def write_seat_feeds(out_dir: Path, events: list[dict], titles: dict[tuple[str, str], str],
                     sec_info: dict[tuple[str, str], tuple[str, list[str]]] | None = None) -> None:
    """data/seat-events.json and an RSS feed per course (data/feeds/{SUBJ}/{NUM}.xml), kept in the format with no
    events: seat status isn't tracked (illini-scheduler#408, #9), so `events` is empty, the file is [] and the
    feeds have no items."""
    from datetime import UTC, datetime, timedelta
    from email.utils import format_datetime
    from xml.sax.saxutils import escape

    cutoff = (datetime.now(UTC) - timedelta(days=RECENT_EVENT_DAYS)).isoformat(timespec="seconds")
    info = sec_info or {}
    recent = [e | {"t": titles.get((e["s"], e["n"]), "")} | section_fields(info.get((e["term"], e["crn"])))
              for e in events if e["at"] >= cutoff]
    (out_dir / "seat-events.json").write_text(json.dumps(recent[:3000], separators=(",", ":")))
    by_course: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for e in events:
        by_course[(e["s"], e["n"])].append(e)
    feeds = out_dir / "feeds"
    now = format_datetime(datetime.now(UTC))
    for (subj, num), title in titles.items():
        evs = by_course.get((subj, num), [])[:50]
        page = f"{SITE_URL}/course/{subj}/{num}/"
        items = []
        for e in evs:
            if is_open(e["new"]) and not is_open(e["old"]):
                verb = "opened"
            elif "closed" in e["new"].lower():
                verb = "closed"
            else:
                verb = "changed"
            label = f"{subj} {num} {e['code']} (CRN {e['crn']}) {verb}: {e['old']} → {e['new']}"
            guid = e["term"] + e["crn"] + e["at"]
            when = format_datetime(datetime.fromisoformat(e["at"]))
            items.append(f"<item><title>{escape(label)}</title><link>{escape(page)}</link>"
                         f'<guid isPermaLink="false">{escape(guid)}</guid><pubDate>{when}</pubDate></item>')
        d = feeds / subj
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{num}.xml").write_text(
            '<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel>'
            f"<title>{escape(subj + ' ' + num + ' seat changes · Illini Scheduler')}</title>"
            f"<link>{escape(page)}</link><description>"
            f"{escape(f'{subj} {num}: {title}. Seat status is no longer tracked, so this feed has no items.')}"
            "</description>"
            f"<lastBuildDate>{now}</lastBuildDate>{''.join(items)}</channel></rss>", encoding="utf-8")


def flag_special(secs: list[dict]) -> None:
    """Mark sections that look restricted / special-purpose (docs/DECISIONS.md D9.3):
    a code with a symbol ('AD@'), or a lecture whose letter group has none of the discussion/lab components
    that every other group of the course has (e.g. CS 124 'WWC' alongside 'AL1' + 'AY*')."""
    comps = {s["component"] for s in secs}
    groups: dict[str, set[str]] = defaultdict(set)
    for s in secs:
        groups[s["group"]].add(s["component"])
    full = [g for g, c in groups.items() if c == comps]
    for s in secs:
        if s["code"] and not re.fullmatch(r"[A-Za-z0-9]+", s["code"]):
            s["special"] = "Unusual section code: usually a restricted or special-program section"
        elif len(comps) > 1 and s["group"] != "*" and full and groups[s["group"]] != comps:
            s["special"] = ("Has no linked discussion/lab unlike the other sections: "
                            "likely restricted or special-program")
        elif SPECIAL_NOTE.search(s["text"]):
            s["special"] = "Section notes say it is reserved for a specific group"


def teach_next_course(term_block: dict) -> list[str]:
    seen: list[str] = []
    for s in term_block["sections"]:
        if s["component"] != "primary":
            continue
        for k in s["instructors"]:
            if k not in seen:
                seen.append(k)
    return seen


GENED_CAT = {"ACP": "ACP", "COMP1": "COMP1", "US": "CS", "WCC": "CS", "NW": "CS", "HP": "HUM", "LA": "HUM",
             "PS": "NAT", "LS": "NAT", "QR1": "QR", "QR2": "QR", "SS": "SBS", "BSC": "SBS"}


def _load_notes() -> dict[tuple[str, str], list[dict]]:
    from .notes import load_all

    out: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for n in load_all():
        out[(n.subject, n.number)].append({"instructor": n.instructor, "term": n.term, "text": n.text,
                                           "source": n.source})
    return out
