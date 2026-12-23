"""Browser check of the demo page against a running demo server (real extraction and model).

    uv run --with playwright python local_demo/ui_check.py [--url http://127.0.0.1:8100/]

Uses the installed Google Chrome (no browser download). Screenshots go to local/demo_ui/."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]
INPUTS = ROOT / "local" / "mock_run" / "PB-001" / "inputs"
SHOTS = ROOT / "local" / "demo_ui"


def need(ok: bool, detail: object) -> None:
    if not ok:
        raise AssertionError(str(detail))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://127.0.0.1:8100/")
    url = ap.parse_args().url
    SHOTS.mkdir(parents=True, exist_ok=True)
    results: list[tuple[str, bool, str]] = []

    def check(name: str, fn) -> None:
        try:
            detail = fn() or ""
            results.append((name, True, detail))
        except Exception as e:  # noqa: BLE001 - report every check
            results.append((name, False, f"{type(e).__name__}: {str(e)[:200]}"))

    with sync_playwright() as p:
        browser = p.chromium.launch(channel="chrome", headless=True)
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page.goto(url)

        def ready():
            expect(page.locator("#cfg")).to_contain_text("Server ready", timeout=10_000)
            return page.locator("#cfg").inner_text()

        def no_file():
            page.click("#go")
            expect(page.locator("#msg")).to_contain_text("Select a Case Profile PDF first")
            return page.locator("#msg").inner_text()

        def wrong_type():
            page.set_input_files("#caseProfile", str(INPUTS / "census.xlsx"))
            expect(page.locator("#msg")).to_contain_text("not an accepted type")
            page.click("#go")
            expect(page.locator("#msg")).to_contain_text("not an accepted type")
            return page.locator("#msg").inner_text()

        def single_pdf():
            page.click("#reset")
            page.set_input_files("#caseProfile", str(INPUTS / "profile.pdf"))
            expect(page.locator("#mainName")).to_contain_text("profile.pdf")
            page.click("#go")
            expect(page.locator("#spin")).to_have_class("spinner on")
            expect(page.locator("#results")).to_be_visible(timeout=120_000)
            expect(page.locator("#banner")).to_contain_text("Partial result")
            missing = page.locator("#missing li").count()
            facts = page.locator("#facts tr").count() - 1
            need(missing == 2, missing)
            need(facts > 10, facts)
            need(page.locator("#rulesCard").is_hidden(), "check failed")
            need(page.locator("#tab-rules").is_hidden(), "rules tab should be hidden")
            need(page.locator("#panel-overview").is_visible(), "overview should open first")
            page.screenshot(path=str(SHOTS / "single_pdf.png"), full_page=True)
            page.click("#tab-facts")
            expect(page.locator("#panel-facts")).to_be_visible()
            need(page.locator("#panel-overview").is_hidden(), "only one panel at a time")
            page.screenshot(path=str(SHOTS / "single_pdf_facts.png"), full_page=True)
            return f"{missing} missing documents listed, {facts} fact rows, no rules shown"

        def full_set():
            page.click("#reset")
            page.set_input_files("#caseProfile", str(INPUTS / "profile.pdf"))
            page.click("#more summary")
            page.set_input_files("#soldQuote", str(INPUTS / "quote.pdf"))
            page.set_input_files("#census", str(INPUTS / "census.xlsx"))
            page.set_input_files("#supporting", str(INPUTS / "prefill_workbook.xlsx"))
            page.fill("#caseName", "Brightwater Realty Group LLC")
            page.click("#go")
            expect(page.locator("#results")).to_be_visible(timeout=120_000)
            expect(page.locator("#banner")).to_contain_text(
                "Validation completed: Build complete - ready for QA"
            )
            rules = page.locator("#rules tr").count() - 1
            changes = page.locator("#changes tr").count() - 1
            need(rules == 14, rules)
            page.click("#filters button:has-text('FAIL')")
            failed = page.locator("#rules tr").count() - 1
            page.click("#filters button:has-text('All')")
            need(
                "BUILD_COMPLETE_READY_FOR_QA" in (page.locator("#json").text_content() or ""),
                "check failed",
            )
            need(page.locator("#panel-rules").is_visible(), "rules tab should open first")
            page.screenshot(path=str(SHOTS / "full_set.png"), full_page=True)
            page.click("#tab-changes")
            expect(page.locator("#panel-changes")).to_be_visible()
            need(page.locator("#panel-rules").is_hidden(), "only one panel at a time")
            visible = [b.get_attribute("id") for b in page.locator("#tabs button:visible").all()]
            nxt = visible[(visible.index("tab-changes") + 1) % len(visible)]
            page.keyboard.press("ArrowRight")
            expect(page.locator(f"#{nxt}")).to_be_focused()
            expect(page.locator("#" + nxt.replace("tab-", "panel-"))).to_be_visible()
            page.click("#tab-overview")
            page.screenshot(path=str(SHOTS / "full_set_overview.png"), full_page=True)
            tabs = page.locator("#tabs button:visible").all_inner_texts()
            return (
                f"14 rules ({failed} FAIL after filter), {changes} field changes, "
                f"tabs: {' | '.join(t.replace(chr(10), ' ') for t in tabs)}"
            )

        for name, fn in [
            ("config loaded", ready),
            ("no file selected", no_file),
            ("invalid file format", wrong_type),
            ("single PDF -> partial", single_pdf),
            ("full PB-001 set -> completed", full_set),
        ]:
            check(name, fn)
        browser.close()

    for name, ok, detail in results:
        print(f"{'PASS' if ok else 'FAIL'}  {name}: {detail}")
    return 0 if all(ok for _, ok, _ in results) else 1


if __name__ == "__main__":
    sys.exit(main())
