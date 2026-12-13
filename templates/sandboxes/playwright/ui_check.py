"""Open a page in headless Chromium, save a screenshot, and check that one element shows the expected text.

Run it with the Python of the venv that has Playwright (see README.md), not the project's own Python.

Usage:
  <venv python> ui_check.py <URL or HTML file> --selector <CSS> --text <expected> --shot <png>
Exit 0: the element's text contains --text. Exit 1: it does not, or the element never appeared.
Exit 2: Playwright is not installed in this Python. The screenshot is saved before the text is read,
so a failing check still leaves a picture of what was on screen.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")  # Chinese messages stay readable when a Windows parent reads the pipe
    parser = argparse.ArgumentParser(description="無頭瀏覽器截圖並比對一個元素的文字")
    parser.add_argument("page", help="網址，或本機 HTML 檔")
    parser.add_argument("--selector", required=True, help="CSS 選擇器，例如 #title")
    parser.add_argument("--text", required=True, help="元素文字要包含的字")
    parser.add_argument("--shot", required=True, help="截圖存檔路徑（.png）")
    parser.add_argument("--timeout", type=float, default=10, help="等元素出現的秒數（預設 10）")
    args = parser.parse_args(argv)

    try:
        from playwright.sync_api import Error, sync_playwright
    except ImportError:
        print("這個 Python 沒有 Playwright：照 README.md 建虛擬環境並安裝，再用那個環境的 python 執行", file=sys.stderr)
        return 2

    target = args.page if "://" in args.page else Path(args.page).resolve().as_uri()
    shot = Path(args.shot)
    shot.parent.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        try:
            page = browser.new_page()
            page.goto(target)
            page.screenshot(path=str(shot), full_page=True)
            print(f"截圖：{shot.resolve()}")
            try:
                actual = page.inner_text(args.selector, timeout=args.timeout * 1000)
            except Error as exc:
                print(f"[FAIL] 找不到 {args.selector}：{exc.message.splitlines()[0]}")
                return 1
        finally:
            browser.close()

    print(f"{args.selector} 的文字：{actual!r}")
    if args.text in actual:
        print(f"[PASS] 包含 {args.text!r}")
        return 0
    print(f"[FAIL] 不包含 {args.text!r}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
