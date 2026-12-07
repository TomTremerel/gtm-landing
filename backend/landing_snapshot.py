"""Read the rendered page with a real browser: an outline of its visible elements with computed styles.

The outline replaces the screenshot as the style reference: for each visible element it gives the
position, size, text and the styles that actually apply (font, size, color, background, radius...).
"""

from playwright.async_api import async_playwright

MAX_LINES = 600

_OUTLINE_JS = """
(maxLines) => {
  const vw = innerWidth, lines = [];
  const SKIP = new Set(["script", "style", "noscript", "svg", "path", "iframe", "link", "meta", "head"]);
  const px = (v) => Math.round(parseFloat(v) || 0);
  const clean = (s) => s.replace(/\\s+/g, " ").trim();
  const family = (v) => v.split(",")[0].replace(/["']/g, "").trim();
  const clear = (c) => c === "rgba(0, 0, 0, 0)" || c === "transparent";
  function props(el, cs, text) {
    const p = [];
    if (text) {
      p.push(`font ${family(cs.fontFamily)} ${px(cs.fontSize)}px/${cs.lineHeight === "normal" ? "normal" : px(cs.lineHeight)} w${cs.fontWeight}`);
      if (cs.letterSpacing !== "normal" && px(cs.letterSpacing) !== 0) p.push(`ls ${(parseFloat(cs.letterSpacing) / parseFloat(cs.fontSize)).toFixed(3)}em`);
      p.push(`color ${cs.color}`);
      if (cs.textAlign !== "start" && cs.textAlign !== "left") p.push(`align ${cs.textAlign}`);
      if (cs.textTransform !== "none") p.push(cs.textTransform);
    }
    if (!clear(cs.backgroundColor)) p.push(`bg ${cs.backgroundColor}`);
    if (cs.backgroundImage !== "none") p.push(cs.backgroundImage.startsWith("url") ? "bg-image" : "bg-gradient");
    if (px(cs.borderTopLeftRadius)) p.push(`radius ${px(cs.borderTopLeftRadius)}px`);
    if (px(cs.borderTopWidth)) p.push(`border ${px(cs.borderTopWidth)}px ${cs.borderTopColor}`);
    if (cs.boxShadow !== "none") p.push("shadow");
    const pad = [cs.paddingTop, cs.paddingRight, cs.paddingBottom, cs.paddingLeft].map(px);
    if (pad.some(Boolean)) p.push(`pad ${pad.join(" ")}`);
    if (cs.display.includes("flex")) p.push(`flex ${cs.flexDirection} gap ${px(cs.gap)} justify ${cs.justifyContent} align ${cs.alignItems}`);
    if (cs.display.includes("grid")) p.push(`grid cols ${cs.gridTemplateColumns.split(" ").length} gap ${px(cs.gap)}`);
    return p.join("; ");
  }
  function walk(el, depth) {
    if (lines.length >= maxLines || depth > 12) return;
    const tag = el.tagName.toLowerCase();
    if (SKIP.has(tag)) return;
    const cs = getComputedStyle(el), r = el.getBoundingClientRect();
    if (cs.display === "none" || cs.visibility === "hidden" || cs.opacity === "0" || r.width < 2 || r.height < 2) return;
    const own = clean([...el.childNodes].filter((n) => n.nodeType === 3).map((n) => n.textContent).join(" "));
    const box = !clear(cs.backgroundColor) || cs.backgroundImage !== "none" || px(cs.borderTopWidth) || cs.boxShadow !== "none";
    const block = r.width > vw * 0.5 && r.height > 60;
    const described = props(el, cs, own);
    // Wrappers without text or visible styling add nothing: skip them and keep the nesting flat.
    const keep = own || tag === "img" || tag === "button" || box || (block && described);
    let next = depth;
    if (keep) {
      const text = own ? ` "${own.slice(0, 70)}"` : "";
      lines.push(`${"  ".repeat(depth)}${tag} ${px(r.width)}x${px(r.height)} y${Math.round(r.top + scrollY)}${text} {${described}}`);
      next = depth + 1;
    }
    for (const child of el.children) walk(child, next);
  }
  walk(document.body, 0);
  const fonts = [...new Set([...document.fonts].filter((f) => f.status === "loaded").map((f) => f.family.replace(/["']/g, "")))];
  return { outline: lines.join("\\n"), fonts, truncated: lines.length >= maxLines };
}
"""


async def snapshot_outline(url: str, viewport_width: int = 1440) -> str:
    """Outline of the rendered page, or raise if the page cannot be loaded."""
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        try:
            page = await browser.new_page(viewport={"width": viewport_width, "height": 900})
            response = await page.goto(url, wait_until="networkidle", timeout=60_000)
            if response is None or not response.ok:
                raise RuntimeError(f"{url} answered {response.status if response else 'nothing'}")
            # Scroll to the bottom in steps so lazy-loaded blocks render.
            height = await page.evaluate("document.documentElement.scrollHeight")
            for y in range(0, height, 700):
                await page.evaluate("(y) => window.scrollTo(0, y)", y)
                await page.wait_for_timeout(120)
            await page.evaluate("window.scrollTo(0, 0)")
            await page.wait_for_timeout(500)
            result = await page.evaluate(_OUTLINE_JS, MAX_LINES)
        finally:
            await browser.close()
    header = f"Page height {height}px, viewport {viewport_width}px. Fonts loaded: {', '.join(result['fonts']) or 'none'}."
    note = "\nOutline truncated." if result["truncated"] else ""
    return f"{header}\n{result['outline']}{note}"
