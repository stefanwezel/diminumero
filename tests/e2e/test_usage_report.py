"""The GoatCounter usage report's page: pick the days, and every chart is
counted again for them; switch charts between bars, a pie and a table.

The page is a file the report tool writes, opened from disk with no server.
Its data is the six hand-made sessions of tests/test_goatcounter_report.py.
"""

import pytest
from playwright.sync_api import expect

from tools import goatcounter_report as gr

from ..test_goatcounter_report import write_export
from .conftest import TIMEOUT_MS


@pytest.fixture
def report(tmp_path):
    write_export(tmp_path)
    assert gr.main(["--offline", "--days", "0", "--out", str(tmp_path)]) == 0
    return (tmp_path / "report.html").as_uri()


@pytest.fixture
def viewer(browser):
    context = browser.new_context(locale="en-GB")
    context.set_default_timeout(TIMEOUT_MS)
    page = context.new_page()
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    yield page
    context.close()
    assert not errors, "JavaScript errors:\n" + "\n".join(errors)


def bars(page, chart):
    return page.locator(f"#chart-{chart} .bar-label")


def test_picking_days_counts_every_chart_again(viewer, report):
    page = viewer
    page.goto(report)
    expect(bars(page, "lang-practised")).to_have_text(["Spanish", "German", "French"])
    expect(page.locator("#chart-lang-practised .bar-value").first).to_have_text(
        "2 · 50%"
    )
    expect(page.locator("#presets [aria-pressed=true]")).to_have_text("All")

    # 4 November alone.
    page.fill("#from", "2026-11-04")
    page.fill("#to", "2026-11-04")
    expect(page.locator("#summary")).to_contain_text("3 sessions · 1 day")
    expect(bars(page, "lang-practised")).to_have_text(["Spanish"])
    expect(page.locator("#chart-lang-practised .bar-value")).to_have_text("1 · 100%")
    expect(bars(page, "countries")).to_have_text(
        ["Germany", "United States", "Austria"]
    )
    expect(page.locator("#presets [aria-pressed=true]")).to_have_count(0)

    # Every chart that is a whole becomes a pie; the others stay bars.
    page.locator("#views button", has_text="Pie").click()
    expect(page.locator("#chart-lang-practised .pie svg circle")).to_have_count(1)
    expect(page.locator("#chart-countries .pie path")).to_have_count(3)
    expect(page.locator("#chart-countries .pie-legend .l")).to_have_text(
        ["Germany", "United States", "Austria"]
    )
    expect(bars(page, "features")).not_to_have_count(0)
    expect(page.locator("#chart-features button", has_text="Pie")).to_have_count(0)
    # One chart as a table.
    page.locator("#chart-countries button", has_text="Table").click()
    expect(page.locator("#chart-countries tbody tr")).to_have_count(3)

    # The page's address keeps all of it.
    page.reload()
    expect(page.locator("#from")).to_have_value("2026-11-04")
    expect(page.locator("#chart-countries tbody tr")).to_have_count(3)
    expect(page.locator("#chart-sources .pie")).to_be_visible()

    # Back to bars everywhere, and to every day.
    page.locator("#views button", has_text="Bars").click()
    page.locator("#presets button", has_text="All").click()
    expect(bars(page, "lang-practised")).to_have_text(["Spanish", "German", "French"])
    # A chart switched to a table stays one: it was picked for that chart.
    expect(page.locator("#chart-countries tbody tr")).to_have_count(4)
    page.locator("#chart-countries button", has_text="Bars").click()
    expect(page.locator("#chart-countries .bar-row")).to_have_count(4)


def test_dragging_across_the_strip_picks_days(viewer, report):
    page = viewer
    page.goto(report)
    strip = page.locator("#strip svg").bounding_box()
    days = page.evaluate(
        "() => JSON.parse(document.getElementById('report-data').textContent)"
        ".totals.length"
    )

    def at(day):
        return strip["x"] + (day + 0.5) * strip["width"] / days

    y = strip["y"] + strip["height"] / 2
    page.mouse.move(at(0), y)
    page.mouse.down()
    page.mouse.move(at(1), y, steps=4)
    page.mouse.up()

    expect(page.locator("#from")).to_have_value("2026-11-02")
    expect(page.locator("#to")).to_have_value("2026-11-03")
    expect(bars(page, "lang-practised")).to_have_text(["Spanish", "German", "French"])
    # The UI language is known for every page only from 3 November: on
    # 2 November a page that didn't say is taken for English, and says so.
    expect(page.locator("#chart-ui .note")).to_contain_text("before 3 Nov 2026")
    expect(bars(page, "ui")).to_have_text(["English (assumed)", "German", "French"])
    expect(page.locator("#chart-search-ui .note")).to_contain_text(
        "Counted from 3 Nov 2026"
    )

    # The arrows step to the days after, as many again.
    page.locator("#next").click()
    expect(page.locator("#from")).to_have_value("2026-11-04")
    expect(page.locator("#to")).to_have_value("2026-11-05")
    expect(bars(page, "ui")).to_have_text(["English"])


def test_a_matrix_sets_one_thing_against_another(viewer, report):
    page = viewer
    page.goto(report)
    card = page.locator("#chart-country-lang")
    rows = card.locator("tbody tr")
    expect(card.locator("thead th")).to_have_text(
        ["Country", "Total", "Spanish", "German", "French"]
    )
    expect(card.locator("tbody th")).to_have_text(
        ["Germany", "United States", "United Kingdom"]
    )
    expect(rows.first.locator("td")).to_have_text(["2", "2", "", ""])
    expect(card.locator("tfoot td")).to_have_text(["4", "2", "1", "1"])
    # Hovering a cell says what it is of both ways.
    rows.first.locator("td.cell").first.hover()
    expect(page.locator(".tooltip")).to_contain_text("Germany · Spanish")
    expect(page.locator(".tooltip")).to_contain_text("100% of the row (Germany)")

    # Each country's shares: what it practises, against the mix of them all
    # below; with so few sessions behind them, none is shaded.
    card.locator("button", has_text="% of country").click()
    expect(rows.first.locator("td")).to_have_text(["2", "100%", "", ""])
    expect(card.locator("tfoot td")).to_have_text(["4", "50%", "25%", "25%"])
    expect(card.locator("td.few")).to_have_count(3)
    expect(card.locator(".heat-legend")).to_contain_text(
        "Not shaded: a share of a country with fewer than 5 sessions"
    )
    # Each language's: where its learners are, against where everyone is.
    card.locator("button", has_text="% of language").click()
    expect(rows.nth(1).locator("td")).to_have_text(["25%", "", "100%", ""])
    expect(card.locator("tfoot td")).to_have_text(["4", "2", "1", "1"])

    # The reading is kept in the address, and the toolbar's Pie leaves it be.
    page.reload()
    expect(card.locator("button[aria-pressed=true]")).to_have_text("% of language")
    page.locator("#views button", has_text="Pie").click()
    expect(card.locator("button[aria-pressed=true]")).to_have_text("% of language")

    # Picked days count again: 4 November alone.
    page.fill("#from", "2026-11-04")
    page.fill("#to", "2026-11-04")
    expect(card.locator("tbody th")).to_have_text(["Germany"])
    expect(page.locator("#chart-device-quiz tbody th")).to_have_text(
        ["Numbers · Easy", "Index cards"]
    )

    # The site's language is known for every page only from 3 November.
    page.fill("#from", "2026-11-02")
    page.fill("#to", "2026-11-02")
    expect(page.locator("#chart-ui-lang .note")).to_contain_text(
        "Needs the language of every page"
    )
    expect(page.locator("#chart-ui-lang table")).to_have_count(0)
    page.locator("#presets button", has_text="All").click()
    expect(page.locator("#chart-ui-lang .note")).to_contain_text(
        "Counted from 3 Nov 2026"
    )
    expect(page.locator("#chart-ui-lang tbody th")).to_have_text(
        ["German", "French", "English"]
    )
