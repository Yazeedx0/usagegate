import sys
from pathlib import Path
from time import perf_counter
from uuid import UUID

from playwright.sync_api import Page, sync_playwright

# Chrome smoke test. Run only against the throwaway console demo.


URL = "http://127.0.0.1:8391/dashboard"
SHOTS = Path("docs/screenshots")


def sign_in(page: Page, log: Path) -> None:
    lines = log.read_text().splitlines()
    org = next(UUID(line.split()[1]) for line in lines if line.startswith("Northstar "))
    password = next(line.split()[1] for line in lines if line.startswith("demo "))
    page.goto(URL)
    page.fill("[name=org]", str(org))
    page.fill("[name=login]", "demo")
    page.fill("[name=password]", password)
    page.click("button")
    page.wait_for_selector("nav")


def visit(page: Page, url: str) -> None:
    response = page.goto(url)
    if not response or response.status != 200:
        raise RuntimeError(f"Navigation failed for {url}")


def workflow(page: Page, root: str) -> None:
    visit(page, root + "/agent?days=1")
    page.fill("[name=q]", "ليش ارتفعت الفاتورة؟")
    page.get_by_text("Apply", exact=True).click()
    page.get_by_text("+47.0%", exact=False).wait_for()
    page.screenshot(path=SHOTS / "agent.png", full_page=True)
    page.fill("[name=reason]", "Contain retry costs")
    page.select_option("[name=operation]", "reduce")
    page.get_by_text("Review change").click()
    page.screenshot(path=SHOTS / "approval.png")
    page.get_by_text("Confirm change").click()
    page.wait_for_url(root + "/audit")
    page.get_by_text("Contain retry costs", exact=True).first.wait_for()


def benchmark(page: Page, root: str) -> None:
    times = []
    for _ in range(40):
        start = perf_counter()
        visit(page, root + "/overview")
        times.append((perf_counter() - start) * 1000)
    print(f"Overview p95 {sorted(times)[37]:.2f} ms")


def main(log: Path) -> None:
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome")
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        errors: list[str] = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.on(
            "console",
            lambda message: errors.append(message.text) if message.type == "error" else None,
        )
        sign_in(page, log)
        root = page.url.rsplit("/", 1)[0]
        page.screenshot(path=SHOTS / "overview.png")
        page.set_viewport_size({"width": 390, "height": 844})
        if page.evaluate("document.documentElement.scrollWidth > innerWidth"):
            raise RuntimeError("Mobile overflow")
        page.screenshot(path=SHOTS / "mobile.png", full_page=True)
        page.set_viewport_size({"width": 1440, "height": 900})
        for link in page.locator("nav a").evaluate_all("links=>links.map(l=>l.href)"):
            visit(page, link)
        benchmark(page, root)
        workflow(page, root)
        browser.close()
        if errors:
            raise RuntimeError(str(errors))


if __name__ == "__main__":
    main(Path(sys.argv[1]))
