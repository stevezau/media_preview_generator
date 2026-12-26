"""Start new job dialog, driven through its controls (type cards, segmented controls, switches).

The exact request it sends is asserted, so a restyle cannot change what the app submits.
"""

from __future__ import annotations

import pytest
from playwright.sync_api import expect

from ._mocks import pick_job_kind
from ._overlays import _open_start, _segment

pytestmark = pytest.mark.e2e


class TestStartNewJob:
    def test_previews_job_posts_servers_libraries_priority_and_filters(self, overlay_page) -> None:
        page, writes = overlay_page
        _open_start(page)
        expect(page.locator("#jobStartLabel")).to_have_text("Start previews job")
        expect(page.locator("#jobScopeBadge")).to_contain_text("every enabled library on all servers")
        page.locator("#jobLibraryAll").uncheck()
        page.locator('.job-library-checkbox[data-server-id="plex-1"][value="1"]').check()
        expect(page.locator("#jobScopeBadge")).to_contain_text("Home Plex")
        expect(page.locator("#jobScopeBadge")).to_have_attribute("data-scope", "one")
        page.locator('.job-library-checkbox[data-server-id="jf-1"]').check()
        expect(page.locator("#jobScopeBadge")).to_have_attribute("data-scope", "many")
        page.locator('.job-library-checkbox[data-server-id="jf-1"]').uncheck()
        _segment(page, "jobPriority", "High").click()
        expect(page.locator("#jobPriority")).to_have_value("1")
        page.locator("#jobRegenerateAll").check()
        expect(page.locator("#jobProcessingModeHint")).to_contain_text("Rebuilds every preview")
        page.locator("#jobSortBy").select_option("newest")
        page.locator("#jobScanFilters > summary").click()
        page.locator("#jobAddedFilter").select_option("last_days")
        page.locator("#jobAddedLastDays").fill("14")
        expect(page.locator("#jobSummary")).to_contain_text("1 library")
        page.locator("#jobStartButton").click()
        expect(page.locator("#newJobModal")).to_be_hidden()
        assert [w for w in writes if w["url"] == "jobs"][0]["body"] == {
            "library_ids": ["1"],
            "library_name": "Movies",
            "priority": 1,
            "config": {"force_generate": True, "sort_by": "newest", "added_filter": "last_days", "added_last_days": 14},
            "libraries": [{"server_id": "plex-1", "library_id": "1"}],
            "server_id": "plex-1",
        }

    def test_filter_errors_show_inline_beside_the_field(self, overlay_page) -> None:
        page, writes = overlay_page
        _open_start(page)
        page.locator("#jobScanFilters > summary").click()
        page.locator("#jobMovieYearMode").select_option("range")
        page.locator("#jobStartButton").click()
        expect(page.locator('#jobScanFilters [data-filter-error="movie_year_from"]')).to_contain_text(
            "Enter at least one release year."
        )
        assert not [w for w in writes if w["url"] == "jobs"]

    def test_no_library_ticked_shows_the_toast_and_an_inline_error(self, overlay_page) -> None:
        page, writes = overlay_page
        _open_start(page)
        page.locator("#jobLibraryAll").uncheck()
        page.locator("#jobStartButton").click()
        expect(page.locator("#toastBody")).to_have_text("Pick at least one library.")
        expect(page.locator("#jobLibrariesError")).to_be_visible()
        assert writes == []

    @pytest.mark.parametrize(
        ("radio", "label", "url", "priority"),
        [
            ("jobKindMarkers", "Start Intro & Credits job", "markers/jobs", 3),
            ("jobKindLoudness", "Start loudness job", "loudness/jobs", 3),
        ],
    )
    def test_own_runner_jobs_post_server_library_pairs_at_low_priority(
        self, overlay_page, radio: str, label: str, url: str, priority: int
    ) -> None:
        page, writes = overlay_page
        _open_start(page)
        pick_job_kind(page, radio)
        expect(page.locator("#jobStartLabel")).to_have_text(label)
        expect(page.locator("#jobPriority")).to_have_value(str(priority))
        expect(_segment(page, "jobPriority", "Low")).to_have_attribute("aria-checked", "true")
        expect(page.locator("#jobProcessingModeGroup")).to_be_hidden()
        expect(page.locator("#jobScanFilters")).to_be_visible()
        page.locator("#jobLibraryAll").uncheck()
        page.locator('.job-library-checkbox[data-server-id="jf-1"]').check()
        page.locator("#jobStartButton").click()
        expect(page.locator("#newJobModal")).to_be_hidden()
        body = [w for w in writes if w["url"] == url][0]["body"]
        assert body["libraries"] == [{"server_id": "jf-1", "library_id": "1"}]
        assert body["priority"] == priority
        assert body["scan_filters"] == {"added_filter": "all"}

    def test_type_cards_colour_the_dialog_by_the_first_ticked_type(self, overlay_page) -> None:
        page, _ = overlay_page
        _open_start(page)
        expect(page.locator("#newJobModal")).to_have_attribute("data-kind", "previews")
        pick_job_kind(page, "jobKindMarkers")
        expect(page.locator("#newJobModal")).to_have_attribute("data-kind", "intro_credits")
        pick_job_kind(page, "jobKindLoudness")
        expect(page.locator("#newJobModal")).to_have_attribute("data-kind", "loudness")

    def test_the_last_ticked_type_cannot_be_unticked(self, overlay_page) -> None:
        page, _ = overlay_page
        _open_start(page)
        page.locator("#jobKindPreviews").click()
        expect(page.locator("#jobKindPreviews")).to_be_checked()

    def test_footer_summary_chips_stay_inside_their_box_when_all_types_are_ticked(self, overlay_page) -> None:
        page, _ = overlay_page
        page.set_viewport_size({"width": 700, "height": 900})
        _open_start(page)
        page.locator("#jobKindMarkers").check()
        page.locator("#jobKindLoudness").check()
        overflow = page.evaluate(
            """() => {
                const box = document.getElementById('jobSummary').getBoundingClientRect();
                return Math.max(...[...document.getElementById('jobSummary').children]
                    .map(c => c.getBoundingClientRect().right)) - box.right;
            }"""
        )
        assert overflow <= 1

    def test_ticking_several_types_posts_one_job_each_previews_first(self, overlay_page) -> None:
        page, writes = overlay_page
        _open_start(page)
        page.locator("#jobKindMarkers").check()
        page.locator("#jobKindLoudness").check()
        expect(page.locator("#jobStartLabel")).to_have_text("Start 3 jobs")
        expect(page.locator("#jobPriority")).to_have_value("2")
        expect(page.locator("#jobProcessingModeGroup")).to_be_visible()
        expect(page.locator("#jobMarkersForce")).to_be_visible()
        page.locator("#jobStartButton").click()
        expect(page.locator("#newJobModal")).to_be_hidden()
        posted = [w["url"] for w in writes if w["url"] in ("jobs", "markers/jobs", "loudness/jobs")]
        assert posted == ["jobs", "markers/jobs", "loudness/jobs"]
        expect(page.locator("#toastBody")).to_have_text("Started 3 jobs.")

    def test_unticking_previews_hides_its_options_and_defaults_to_low(self, overlay_page) -> None:
        page, _ = overlay_page
        _open_start(page)
        page.locator("#jobKindLoudness").check()
        page.locator("#jobKindPreviews").uncheck()
        expect(page.locator("#jobProcessingModeGroup")).to_be_hidden()
        expect(page.locator("#jobSortByGroup")).to_be_visible()
        expect(page.locator("#jobScanFiltersGroup")).to_be_visible()
        expect(page.locator("#jobPriority")).to_have_value("3")
        expect(page.locator("#jobStartLabel")).to_have_text("Start loudness job")
        page.locator("#jobKindMarkers").check()
        page.locator("#jobKindLoudness").uncheck()
        expect(page.locator("#jobSortByGroup")).to_be_hidden()

    def test_a_loudness_job_posts_the_picked_processing_order(self, overlay_page) -> None:
        page, writes = overlay_page
        _open_start(page)
        page.locator("#jobKindLoudness").check()
        page.locator("#jobKindPreviews").uncheck()
        page.locator("#jobSortBy").select_option("random")
        page.locator("#jobStartButton").click()
        expect(page.locator("#newJobModal")).to_be_hidden()
        (body,) = [w["body"] for w in writes if w["url"] == "loudness/jobs"]
        assert body["sort_by"] == "random"
