# Test fixtures

Everything here is real data saved from its source, never written by hand. The tests read these files instead of
the network.

| Folder | What | Saved | Made by |
| --- | --- | --- | --- |
| `course-explorer/` | Course Explorer API XML: the Spring 2027 schedule index; CS 124, STAT 107, RHET 105 (Spring 2027) and MATH 221 (Fall 2026, it's fall only) with `mode=detail` (#10); Statistics read by subject with `mode=cascade` (`2027-sp_STAT_cascade.xml`, saved 2026-12-08 with the same request; STAT 107's `mode=detail` answer that day was byte for byte the 2026-12-04 fixture); and the four courses' `finalexam.xml` for Fall 2026, the first term with public final exams (#11) | 2026-12-04 | `python -m pipeline.fetch_fixtures --only course-explorer` |
| `rmp/` | Rate My Professors answers as RMP sent them: the school search, and the teacher searches for "Challen" and "Lewis" | 2026-11-17 | `python -m pipeline.fetch_fixtures --only rmp` |
| `course-catalog/`, `gpa/` | Slices of Wade Fagen-Ulmschneider's datasets for the reference courses | 2026-11-04 | `python -m pipeline.make_fixtures` |
| `osm/campus.json` | OpenStreetMap buildings and places the section data's building names match, with only the tags the locator reads | 2026-11-21 | `python -m pipeline.buildings --save-fixture` |
| `mtd/google_transit.zip` | MTD's GTFS feed cut to the ILLINI and SILVER routes, September 2026 and the stops in the core of campus, rows unchanged | 2026-11-21 | `python -m pipeline.transit --save-fixture` |
| `course-explorer-web/` | Course Explorer web pages, no longer read by the pipeline (#9). `finalexam_*.html` is the reference the `finalexam.xml` parser is checked against; the site's tests read a copy of `2026-fa_CS124.html` | 2026-11-16 | saved by hand from the site |
| `catalog/` | Academic catalog program pages and the undergraduate index (`undergraduate-index.html`, 2026-11-24) for the importer tests | 2026-11-17 | saved by hand from the catalog |
| `course-pages/` | Official course pages for the materials tests: PHYS 100 and 102 iClicker pages, PHYS 211 required materials (Fall 2026), and ME 200's address, which answers with a department page | 2026-11-27 | `python -m pipeline.materials_text --save-fixtures` |
| `registrar/` | The Registrar's academic calendars index and the Fall 2026, Spring 2027, Winter 2027 and Summer 2027 calendars, for the term dates parser (site DECISIONS D131) | 2026-12-06; winter and summer 2026-12-12 | `python -m pipeline.registrar --save-fixtures 2026-fa 2027-sp 2027-wi 2027-su` |
| `bundle-parity.json` | Section bundles both test suites must agree on | 2026-11-16, cases added 2026-11-17 | `pipeline/tests` |

`course-explorer/` and `rmp/` can be refreshed with the "Fetch data" workflow (or the command above). Then update
the date here. The Course Explorer test compares the XML with the older CSV slice, so it allows an instructor or room
the CSV didn't have yet.
