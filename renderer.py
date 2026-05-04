from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from astrbot.api import logger


class ArenaRenderer:
    def __init__(self, plugin_dir: Path, *, width: int = 960, scale: int = 2):
        self.plugin_dir = Path(plugin_dir)
        self.template_dir = self.plugin_dir / "templates"
        self.width = int(width)
        self.scale = int(scale)
        self._playwright = None
        self._browser = None
        self._lock = asyncio.Lock()

    async def initialize(self) -> None:
        await self._get_browser()

    async def close(self) -> None:
        async with self._lock:
            if self._browser is not None:
                try:
                    await self._browser.close()
                except Exception:
                    pass
                self._browser = None
            if self._playwright is not None:
                try:
                    await self._playwright.stop()
                except Exception:
                    pass
                self._playwright = None

    async def render(self, template_name: str, data: dict[str, Any], output_path: Path) -> Path:
        browser = await self._get_browser()
        template_path = self.template_dir / f"{template_name}.html"
        html = template_path.read_text(encoding="utf-8")
        shared_css_path = self.template_dir / "ui-shell.css"
        if shared_css_path.exists():
            shared_css = shared_css_path.read_text(encoding="utf-8")
            html = html.replace("<head>", f"<head>\n<style>\n{shared_css}\n</style>", 1)
        payload = json.dumps(data, ensure_ascii=False)
        html = html.replace("window.__ARENA_DATA__ = null;", f"window.__ARENA_DATA__ = {payload};", 1)

        page = await browser.new_page(
            viewport={"width": self.width, "height": 900},
            device_scale_factor=self.scale,
        )
        try:
            await page.set_content(html, wait_until="networkidle")
            await page.evaluate(
                """
                () => {
                    if (!document.fonts || !document.fonts.ready) {
                        return Promise.resolve();
                    }
                    return document.fonts.ready.catch(() => {});
                }
                """
            )
            await page.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
            height = await page.evaluate(
                """
                () => {
                    const body = document.body;
                    const doc = document.documentElement;
                    return Math.max(
                        body ? body.scrollHeight : 0,
                        doc ? doc.scrollHeight : 0,
                        400
                    ) + 32;
                }
                """
            )
            await page.set_viewport_size({"width": self.width, "height": int(height)})
            await page.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
            output_path.parent.mkdir(parents=True, exist_ok=True)
            await page.screenshot(path=str(output_path), type="png", full_page=True)
            return output_path
        finally:
            await page.close()

    async def _get_browser(self):
        async with self._lock:
            if self._browser is not None and self._browser.is_connected():
                return self._browser
            from playwright.async_api import async_playwright

            self._playwright = await async_playwright().start()
            self._browser = await self._playwright.chromium.launch()
            logger.info("[群友斗兽场] Playwright Chromium 已启动")
            return self._browser
