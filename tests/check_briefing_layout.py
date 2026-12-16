"""Run on the browser host against tests.briefing_fixture. Requires Playwright Chromium."""

import argparse
from pathlib import Path

from playwright.sync_api import expect, sync_playwright


def check_today(page, home, touch, screenshots):
    """Use the same saved records as the original five-citation regression."""
    def capture(name):
        if screenshots:
            page.screenshot(path=screenshots / f"{page.viewport_size['width']}-{name}.png")

    def activate(link):
        link.evaluate("el => el.scrollIntoView({block: 'center'})")
        link.tap() if touch else link.click()

    page.goto(home)
    page.evaluate("document.fonts.ready")
    focus = page.locator('#briefing [data-focus-item="1"][data-revision="2"]')
    for text in ("Due today", "Prepare the forum agenda", "Alex", "December 22", "December 15"):
        expect(focus).to_contain_text(text)
    primary = focus.locator(".primary")
    expect(primary).to_be_in_viewport(ratio=1)
    assert primary.evaluate("""link => {
        const r = link.getBoundingClientRect();
        return r.height >= 44 && r.width >= 44 &&
            link.contains(document.elementFromPoint(r.left + r.width/2, r.bottom - 1));
    }"""), "Lead action is small or obscured"
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    expect(page.locator("#goals")).to_contain_text("Marked done · Unconfirmed")
    expect(page.locator("#waiting")).to_contain_text("Morgan")
    capture("today")
    activate(primary)
    page.wait_for_url(home + "commitments/1?from=today")
    expect(page.locator(".facts")).to_contain_text("December 15, 2026")
    expect(page.locator(".change")).to_contain_text("December 22, 2026")
    expect(page.locator(".edit form")).to_be_hidden()
    capture("commitment")
    activate(page.locator(".back"))
    page.wait_for_url(home + "#briefing")
    activate(focus.locator('a[href$="#revision-2"]'))
    expect(page.locator("#revision-2:target")).to_be_in_viewport()
    activate(page.locator(".back"))

    brief = page.locator(".saved-brief")
    expect(brief.locator(".answer")).to_be_hidden()
    links = brief.locator(".answer a")
    expect(links).to_have_count(5)
    for i, path in enumerate(("commitments/1#revision-2", "commitments/2#revision-2", "memory/1#revision-2",
                              "commitments/3#revision-1", "memory/2#revision-1")):
        if not brief.evaluate("el => el.open"):
            activate(brief.locator("summary"))
        if i == 0:
            brief.evaluate("el => el.scrollIntoView({block: 'start'})")
            capture("briefing")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        expect(links.nth(i)).to_have_attribute("href", "/" + path)
        activate(links.nth(i))
        page.wait_for_url(home + path)
        expect(page.locator(":target")).to_be_visible()
        page.go_back()

    activate(page.locator("a.new"))
    expect(page.locator("#request")).to_be_focused()
    activate(page.locator(".attachments summary"))
    page.locator("#files").set_input_files(dict(name="notes.txt", mimeType="text/plain", buffer=b"Agenda"))
    activate(page.locator(".attachments summary"))
    expect(page.locator(".attachments summary")).to_contain_text("1 selected")
    if page.locator(".mobile-nav > nav").is_visible():
        tabs = page.locator(".mobile-nav > nav a, .mobile-nav .menu summary")
        expect(tabs).to_have_count(4)
        for tab in tabs.all():
            expect(tab).to_be_in_viewport()
            assert tab.bounding_box()["height"] >= 44
        activate(tabs.last)
        activate(page.locator('.menu a[href="#goals"]'))
        expect(page.locator("#goals h2")).to_be_in_viewport()
        expect(page.locator(".menu nav")).to_be_hidden()


def check_layout(page, home, touch):
    page.goto(home)
    link = page.locator("#history .history-link").filter(has_text="Calculate outstanding quantities")
    link.tap() if touch else link.click()
    table = page.locator(".artifact-markdown table")
    expect(table).to_be_visible()
    page.evaluate("document.fonts.ready")
    expect(table.locator("tbody a")).to_have_count(11)
    expect(table.locator("tbody td code")).to_have_text(["731", "A-19", "000731"])
    # Measure visible labels rather than the clipped, accessible header in grouped layouts.
    errors = table.evaluate("""(table, touch) => {
        const errors = [];
        const labels = [...table.querySelectorAll('.cell-label')].filter(el => el.getClientRects().length);
        const headers = [...table.querySelectorAll('th')];
        if (labels.length && labels.length !== 18) errors.push('Missing labels');
        const targets = labels.length ? labels : headers;
        targets.forEach((el, i) => {
            if (el.textContent !== headers[i % headers.length].textContent) errors.push('Label out of order');
        });
        for (const el of [...targets, ...table.querySelectorAll('td code')]) {
            const range = document.createRange();
            for (const match of el.textContent.matchAll(/\\S+/g)) {
                range.setStart(el.firstChild, match.index);
                range.setEnd(el.firstChild, match.index + match[0].length);
                const rects = [...range.getClientRects()].filter(r => r.width > 0);
                if (rects.length !== 1) errors.push('Broken word: ' + match[0]);
            }
        }
        if (document.documentElement.scrollWidth > innerWidth || table.scrollWidth > table.clientWidth + 1)
            errors.push('Horizontal overflow');
        if (touch) {
            const hitAreas = [];
            for (const link of table.querySelectorAll('tbody a')) {
                const rect = link.getBoundingClientRect();
                if (link.getClientRects().length !== 1 || rect.width < 44 || rect.height < 44)
                    errors.push(`Small or split target: ${link.textContent} (${rect.width} × ${rect.height})`);
                if (hitAreas.some(r => r.left < rect.right && rect.left < r.right &&
                                       r.top < rect.bottom && rect.top < r.bottom))
                    errors.push('Overlapping target: ' + link.textContent);
                hitAreas.push(rect);
            }
        }
        return errors;
    }""", touch)
    assert not errors, errors
    source = table.locator('a[href$="/warehouse.csv#L5"]')
    expect(source).to_be_visible()
    if touch:
        for citation in table.locator("tbody a").all():
            target = citation.evaluate("a => a.href")
            citation.tap()
            page.wait_for_url(target)
            line = page.locator(".source-lines li:target code")
            expect(line).to_be_visible()
            if target.endswith("/warehouse.csv#L5"):
                expect(line).to_have_text("000731,8")
            page.go_back()
    back = page.locator("a.back")
    back.tap() if touch else back.click()
    page.wait_for_url(home + "#history")
    expect(page.locator("#history h2")).to_be_in_viewport()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8055)
    parser.add_argument("--screenshots", type=Path, help="Save first viewport, commitment and expanded briefing PNGs")
    args = parser.parse_args()
    home = f"http://127.0.0.1:{args.port}/"
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="chromium")
        for width, height in ((390, 844), (1024, 1366), (1194, 834), (1440, 1024)):
            touch = width < 1440
            page = browser.new_page(viewport={"width": width, "height": height}, has_touch=touch, is_mobile=touch)
            check_today(page, home, touch, args.screenshots)
            print(f"{width}px – lead action, history, five saved citations and composer passed")
            check_layout(page, home, touch)
            links = "11 separate 44px tap targets and source lines" if touch else "links"
            print(f"{width}px – order IDs, header words, {links}, overflow and return to Assignments passed")
            page.close()
        browser.close()


if __name__ == "__main__":
    main()
