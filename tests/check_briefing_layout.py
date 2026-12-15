"""Run on the browser host against tests.briefing_fixture. Requires Playwright Chromium."""

import argparse

from playwright.sync_api import expect, sync_playwright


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
    args = parser.parse_args()
    home = f"http://127.0.0.1:{args.port}/"
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="chromium")
        for width, height in ((390, 844), (1024, 1366), (1440, 1024)):
            touch = width < 1440
            page = browser.new_page(viewport={"width": width, "height": height}, has_touch=touch, is_mobile=touch)
            check_layout(page, home, touch)
            links = "11 separate 44px tap targets and source lines" if touch else "links"
            print(f"{width}px – order IDs, header words, {links}, overflow and return to Assignments passed")
            page.close()
        browser.close()


if __name__ == "__main__":
    main()
