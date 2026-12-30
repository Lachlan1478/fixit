"""
screenshot.py — take a screenshot of a URL and save it to the feed.

Usage:
    python claude-agent/screenshot.py <url> [name] [--phone]

Arguments:
    url   — page to screenshot
    name  — optional filename stem (default: timestamp). Saved as
            claude-agent/static/screenshots/<name>.png
  --phone — 390x844 touch viewport instead of 1280x800

The saved path is printed to stdout so the caller knows where it landed.
Requires: pip install playwright && python -m playwright install chromium
"""

import asyncio
import os
import sys
from datetime import datetime


async def _shot(url: str, name: str, phone: bool) -> str:
    from playwright.async_api import TimeoutError as PlaywrightTimeout, async_playwright

    sys.path.insert(0, os.path.dirname(__file__))
    from browser import launch_options

    out_dir = os.path.join(os.path.dirname(__file__), "static", "screenshots")
    os.makedirs(out_dir, exist_ok=True)
    out_path = os.path.join(out_dir, f"{name}.png")

    async with async_playwright() as p:
        browser = await p.chromium.launch(**launch_options())
        if phone:
            page = await browser.new_page(viewport={"width": 390, "height": 844},
                                          device_scale_factor=2, is_mobile=True, has_touch=True)
        else:
            page = await browser.new_page(viewport={"width": 1280, "height": 800})
        await page.goto(url, wait_until="load", timeout=30_000)
        try:
            await page.wait_for_load_state("networkidle", timeout=10_000)
        except PlaywrightTimeout:
            pass  # pages with live streams (workspace) never go idle
        await page.screenshot(path=out_path, full_page=False)
        overflow = await page.evaluate(
            "[document.documentElement.scrollWidth - innerWidth,"
            " document.documentElement.scrollHeight - innerHeight]")
        if overflow[0] > 0:
            print(f"overflows horizontally by {overflow[0]}px")
        if overflow[1] > 0:
            print(f"scrolls vertically by {overflow[1]}px")
        await browser.close()

    # Return the workspace-relative path so claude_session.py emits the image event
    rel = os.path.relpath(out_path, os.path.join(os.path.dirname(__file__), ".."))
    return rel.replace("\\", "/")


def main() -> None:
    if len(sys.argv) < 2:
        print("Usage: python claude-agent/screenshot.py <url> [name]", file=sys.stderr)
        sys.exit(1)

    phone = "--phone" in sys.argv
    args = [a for a in sys.argv[1:] if a != "--phone"]
    url  = args[0]
    name = args[1] if len(args) > 1 else datetime.now().strftime("%H%M%S")
    # Sanitise name — keep only safe characters
    name = "".join(c if c.isalnum() or c in "-_" else "_" for c in name)

    path = asyncio.run(_shot(url, name, phone))
    print(f"screenshot saved: {path}")


if __name__ == "__main__":
    main()
