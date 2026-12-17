"""Run on the browser host against tests.briefing_fixture. Requires Playwright Chromium."""

import argparse
from pathlib import Path

from playwright.sync_api import expect, sync_playwright


def check_today(page, home, touch, screenshots, cached):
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
    priority = page.locator(".brief-priority")
    expect(priority).to_be_in_viewport(ratio=1)
    expect(priority).to_contain_text("Today’s priority: Prepare the forum agenda.")
    assert priority.bounding_box()["y"] < focus.bounding_box()["y"]
    primary = focus.locator(".primary")
    expect(primary).to_be_in_viewport(ratio=1)
    assert primary.evaluate("""link => {
        const r = link.getBoundingClientRect();
        return r.height >= 44 && r.width >= 44 &&
            link.contains(document.elementFromPoint(r.left + r.width/2, r.bottom - 1));
    }"""), "Lead action is small or obscured"
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    goal = page.locator('#goals .goal-link[href$="/commitments/2?from=today#revision-2"]')
    expect(goal).to_be_visible()
    expect(goal).to_contain_text("Approve the pilot plan")
    expect(goal).to_contain_text("Marked done · Unconfirmed")
    expect(page.locator("#history")).to_contain_text("Morning brief 2")
    expect(page.locator("#history")).to_contain_text("No commitment changes")
    expect(page.locator("#waiting")).to_contain_text("Morgan")
    capture("today")
    priority_link = priority.locator("a").first
    expect(priority_link).to_have_attribute("href", "/commitments/1#revision-2")
    activate(priority_link)
    expect(page.locator("#revision-2:target")).to_be_visible()
    expect(page.locator(".facts")).to_be_visible()
    expect(page.locator(".edit form")).to_be_hidden()
    page.evaluate("history.back()")
    expect(priority_link).to_be_focused()
    expect(page.locator(".saved-brief .answer")).to_be_hidden()
    activate(priority_link)
    activate(page.locator(".back"))
    expect(priority_link).to_be_focused()
    expect(page.locator(".saved-brief .answer")).to_be_hidden()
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
    brief_id = brief.get_attribute("data-brief-id")
    activate(brief.locator("summary"))
    expect(brief.locator(".brief-record")).to_have_attribute("href", home + "tasks/" + brief_id)
    brief.evaluate("el => el.scrollIntoView({block: 'start'})")
    capture("briefing")
    links = brief.locator(".answer a")
    expect(links).to_have_count(5)
    cache_hits = 0
    for i, path in enumerate(("commitments/1#revision-2", "commitments/2#revision-2", "memory/1#revision-2",
                              "commitments/3#revision-1", "memory/2#revision-1")):
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        link = links.nth(i)
        expect(link).to_have_attribute("href", "/" + path)
        activate(link)
        target = path
        if path.startswith("commitments/"):
            target = path.replace("#", f"?from=today&brief={brief_id}&citation={i + 1}#")
        page.wait_for_url(home + target)
        expect(page.locator(":target")).to_be_visible()
        if target != path:
            expect(page.locator(".edit form")).to_be_hidden()
        # Never help the app by reopening the disclosure or scrolling to the citation.
        page.evaluate("history.back()")
        expect(link).to_be_focused()
        expect(link).to_be_in_viewport()
        assert link.evaluate("""a => [...a.getClientRects()].some(r =>
            a.contains(document.elementFromPoint(r.left + r.width/2, r.top + r.height/2)))""")
        cache_hits += int(page.evaluate("window.wasCached"))
    print(f"{page.viewport_size['width']}px – {cache_hits}/5 Back returns used the browser cache")
    if cached:
        assert cache_hits, "No persisted pageshow. This run did not exercise the back/forward cache."
    else:
        assert not cache_hits, "Rerun with the browser back/forward cache disabled."

    activate(links.nth(1))
    activate(page.locator(".back"))
    page.wait_for_url(home + f"#briefing-{brief_id}-2")
    expect(links.nth(1)).to_be_focused()
    expect(links.nth(1)).to_be_in_viewport()

    # The same pinned citations must also open as evidence from the saved turn.
    activate(brief.locator(".brief-record"))
    turn = page.locator("[data-turn-id]").first
    turn_id = turn.get_attribute("data-turn-id")
    saved = turn.locator(".artifact-markdown a")
    expect(saved).to_have_count(5)
    for index, item, revision in ((0, 1, 2), (1, 2, 2), (3, 3, 1)):
        citation = saved.nth(index)
        expect(citation).to_have_attribute("href", f"/commitments/{item}#revision-{revision}")
        activate(citation)
        expect(page.locator(f"#revision-{revision}:target")).to_be_in_viewport()
        expect(page.locator(".facts")).to_be_visible()
        expect(page.locator(".edit form")).to_be_hidden()
        if item == 2:
            expect(page.locator(":target")).to_contain_text("Marked done · Unconfirmed")
            capture("assignment-evidence")
        back = page.locator(".back")
        expect(back).to_contain_text("Back to assignment")
        expect(back).to_have_attribute("href", home + f"tasks/{brief_id}#turn-{turn_id}-citation-{index+1}")
        if item == 3:
            page.evaluate("history.back()")
        else:
            activate(back)
        expect(citation).to_be_focused()
        expect(citation).to_be_in_viewport()
    page.goto(home)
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
        activate(page.locator('.mobile-nav > nav a[href="#recent"]'))
        expect(page.locator('.mobile-nav > nav a[aria-current]')).to_have_attribute("href", "#recent")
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
            const sources = [...table.querySelectorAll('.cell-source')];
            if (sources.length !== 9 || sources.some(s => getComputedStyle(s).display !== 'block' ||
                    s.textContent !== '(' + s.querySelector('a').textContent + ')'))
                errors.push('Expected nine separate quantity sources with preserved text');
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
            page.evaluate("history.back()")
            expect(table).to_be_visible()
    back = page.locator("a.back")
    back.tap() if touch else back.click()
    page.wait_for_url(home + "#history")
    expect(page.locator("#history h2")).to_be_in_viewport()


def check_stale(context, home):
    page = context.new_page()
    marker = page.request.get(home + "_fixture/briefing")
    if not marker.ok:
        raise RuntimeError("Stale check requires the temporary tests.briefing_fixture.")
    page.goto(home)
    brief = page.locator(".saved-brief")
    expect(brief).to_have_attribute("data-brief-id", marker.json()["brief_id"])
    brief.locator("summary").click()
    brief.locator(".answer a").first.click()
    expect(page.locator("#revision-2:target")).to_be_visible()
    other = context.new_page()
    other.goto(home + "commitments/1?from=today")
    other.locator(".edit summary").click()
    other.locator("#title").fill("Updated in another tab")
    other.locator(".edit button[type=submit]").click()
    expect(other.locator("#revision-3")).to_contain_text("Updated in another tab")
    other.close()
    page.evaluate("history.back()")
    expect(page.locator("#briefing .refresh-hint")).to_be_visible()
    expect(page.locator("#briefing")).to_contain_text("Updated in another tab")
    expect(brief).to_have_count(0)
    expect(page.locator(".brief-priority")).to_have_count(0)
    page.close()
    print("Changed a commitment in another tab. Back removed the stale recommendation.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8055)
    parser.add_argument("--cached", action="store_true", help="Enable and require actual back/forward cache hits")
    parser.add_argument("--check-stale", action="store_true", help="Edit the disposable fixture after all widths")
    parser.add_argument("--screenshots", type=Path, help="Save first viewport, commitment and expanded briefing PNGs")
    args = parser.parse_args()
    home = f"http://127.0.0.1:{args.port}/"
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="chromium",
            ignore_default_args=["--disable-back-forward-cache"] if args.cached else [])
        for width, height in ((390, 844), (1024, 1366), (1194, 834), (1440, 1024)):
            touch = width < 1440
            page = browser.new_page(viewport={"width": width, "height": height}, has_touch=touch, is_mobile=touch)
            page.add_init_script("addEventListener('pageshow', e => window.wasCached = e.persisted)")
            check_today(page, home, touch, args.screenshots, args.cached)
            print(f"{width}px – lead action, history, five saved citations and composer passed")
            page.close()
            page = browser.new_page(viewport={"width": width, "height": height}, has_touch=touch, is_mobile=touch)
            check_layout(page, home, touch)
            links = "11 separate 44px tap targets and source lines" if touch else "links"
            print(f"{width}px – order IDs, header words, {links}, overflow and return to Assignments passed")
            page.close()
        if args.check_stale:
            # browser.new_page() owns an implicit single-page context.
            with browser.new_context() as context:
                check_stale(context, home)
        browser.close()


if __name__ == "__main__":
    main()
