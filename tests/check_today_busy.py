"""Run once against a fresh tests.today_busy_fixture with Playwright Chromium."""

import argparse
from pathlib import Path
import time

from playwright.sync_api import expect, sync_playwright


FREIGHT = {"name": "freight.csv", "mimeType": "text/csv", "buffer": b"freight_per_shipment_usd\r\n30.00\r\n"}


def history(client, url):
    deadline = time.monotonic() + 10
    while True:
        data = client.get(url + "/history").json()
        if data["status"] not in ("queued", "running"):
            return data
        if time.monotonic() > deadline:
            raise AssertionError(f"{url} still {data['status']}")
        time.sleep(.05)


def check_view(page, home, north, south, screenshots, submit, touch):
    def activate(control):
        control.evaluate("el => el.scrollIntoView({block: 'center'})")
        control.tap() if touch else control.click()

    def capture(name):
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), f"Overflow on {name}"
        if screenshots:
            page.screenshot(path=screenshots / f"{page.viewport_size['width']}-busy-{name}.png")

    posts = []
    page.on("request", lambda req: posts.append(req.url) if req.method == "POST" else None)
    page.goto(home)
    page.evaluate("document.fonts.ready")
    capture("today")
    primary = page.locator(".reply-card.focus")
    expect(primary.locator(".reply-subject")).to_contain_text("South depot")
    expect(primary.locator(".reply-question")).to_contain_text("freight per shipment")
    expect(page.locator("#waiting .row")).to_have_count(3)
    due = page.locator('[data-deadlines="today"] .due-link')
    expect(due).to_contain_text("Prepare the forum agenda")
    expect(due).to_contain_text("Alex")
    expect(due).to_contain_text("Moved from December 22")
    for action in (primary.locator(".today-reply summary"), due):
        assert action.evaluate("""el => {
            const r = el.getBoundingClientRect();
            return r.top >= 0 && r.bottom <= innerHeight && r.width >= 44 && r.height >= 44 &&
                el.contains(document.elementFromPoint(r.left + r.width / 2, r.bottom - 1));
        }"""), f"Small, clipped or obscured in initial view: {action.inner_text()}"
    activate(due)
    expect(page.locator(".facts")).to_contain_text("December 15, 2026")
    expect(page.locator(".change")).to_contain_text("December 22, 2026")
    activate(page.locator("a.back"))
    page.wait_for_url(home + "#briefing")

    activate(page.locator(".other-questions > summary"))
    older = page.locator(".other-questions .reply-card")
    expect(older.locator(".reply-subject")).to_contain_text("North depot")
    expect(older.locator(".reply-question")).to_contain_text("freight per shipment")
    activate(older.locator(".today-reply summary"))
    form = older.locator("form")
    expect(form).to_have_attribute("action", north + "/answer")
    files = form.locator('input[type=file]')
    clear = form.locator(".reply-clear")
    send = form.get_by_role("button", name="Send answer")
    expect(send).to_be_disabled()
    files.set_input_files(FREIGHT)
    expect(form.locator(".reply-selection")).to_have_text("freight.csv")
    expect(send).to_be_enabled()
    clear.evaluate("el => el.scrollIntoView({block: 'center'})")
    capture("reply")
    activate(clear)
    expect(files).to_have_value("")
    expect(form.locator(".reply-selection")).to_be_empty()
    expect(send).to_be_disabled()
    assert not posts, f"Unexpected submit while choosing or clearing files: {posts}"
    if not submit:
        return

    files.set_input_files(FREIGHT)
    expect(form.locator("textarea")).to_have_value("")
    assert not posts
    activate(send)
    page.wait_for_url(north)
    expect(page.locator('[data-task-status="completed"]')).to_be_visible(timeout=10000)
    capture("completed")
    activate(page.locator("a.back"))
    page.wait_for_url(home + "#history")
    links = page.locator("#history .history-link")
    expect(links).to_have_count(2)
    activate(links.filter(has_text="South depot"))
    page.wait_for_url(south)
    expect(page.locator('[data-task-status="waiting"]')).to_be_visible()
    reply = page.get_by_role("button", name="Send answer")
    stop = page.get_by_role("button", name="Stop", exact=True)
    assert reply.bounding_box()["y"] < stop.bounding_box()["y"], "Stop precedes Send answer"
    assert reply.bounding_box()["height"] >= 44
    reply.evaluate("el => el.scrollIntoView({block: 'center'})")
    capture("waiting")
    activate(page.locator("a.back"))
    page.wait_for_url(home + "#history")
    expect(page.locator("#history h2")).to_be_in_viewport()
    expect(page.locator(".reply-card")).to_have_count(1)
    expect(primary.locator(".reply-subject")).to_contain_text("South depot")
    capture("history")
    assert posts == [north + "/answer"], posts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8056)
    parser.add_argument("--screenshots", type=Path)
    args = parser.parse_args()
    home = f"http://127.0.0.1:{args.port}/"
    with sync_playwright() as playwright:
        client = playwright.request.new_context()
        fixture = client.get(home + "_fixture/today-busy")
        if not fixture.ok:
            raise RuntimeError("Start tests.today_busy_fixture on this port before running the check.")
        ids = fixture.json()
        north, south = (home + "tasks/" + ids[name] for name in ("North", "South"))
        before, untouched = history(client, north), history(client, south)
        assert before["status"] == untouched["status"] == "waiting", "Use a fresh fixture."
        browser = playwright.chromium.launch(channel="chromium")
        for width, height in ((320, 844), (1194, 834), (1440, 1024), (390, 844)):
            touch = width < 1440
            page = browser.new_page(viewport={"width": width, "height": height}, has_touch=touch, is_mobile=touch)
            check_view(page, home, north, south, args.screenshots, submit=width == 390, touch=touch)
            page.close()
            print(f"{width}px – both questions, due today, moved deadline and attachment clearing passed")
        browser.close()
        after = history(client, north)
        assert after["status"] == "completed" and after["turns"][:-1] == before["turns"]
        assert [turn["kind"] for turn in after["turns"]] == ["initial", "answer"]
        assert after["turns"][-1]["attached_files"] == ["freight.csv"]
        assert client.get(north + "/artifacts/cost.md?download=1").body() == b"Delivered cost: $1060.00.\n"
        assert history(client, south) == untouched
        print("One file-only answer saved $1060.00 on North. South unchanged. Two assignments.")


if __name__ == "__main__":
    main()
