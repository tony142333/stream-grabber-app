import asyncio
import html as html_lib
import json
import re
import time
from urllib.parse import urljoin, urlparse

from playwright.async_api import async_playwright

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36")

# Direct tokenized mp4 links, e.g. https://site/get_file/.../123_1080p.mp4/?v-acctoken=XXX&rnd=123
# page.content() returns attributes HTML-escaped, so "&" may show up as "&amp;".
MP4_PATTERN = re.compile(
    r'(https?://[^\s"\'<>\\]+?_(\d{3,4}p)\.mp4/?\?[^\s"\'<>\\]*?v-acctoken=[^\s"\'<>\\&]+'
    r'(?:(?:&amp;|&)[^\s"\'<>\\]*)?)'
)
# Video pages look like https://pimpbunny.com/videos/<slug>/  (legacy: /video/, .html, _v1/)
VIDEO_HREF = re.compile(r'(/videos?/[^/?#]+/?$|\.html$|_v\d+/?$)')

LINK_JS = """
() => {
    // Class names like "ui-card-link__KxRw6l" carry a build hash, so match on the stable prefix.
    // "b6m-video" is a plain, unhashed class on the card.
    const anchors = Array.from(document.querySelectorAll(
        '.b6m-video a[href], [class*="ui-card-video"] a[href], a[class*="ui-card-link"][href], a[href*="/videos/"], article a[href]'
    ));
    return anchors.map(a => {
        const card = a.closest('.b6m-video, [class*="ui-card-video"], article') || a.parentElement;
        const img = card ? card.querySelector('img') : null;
        const info = card ? card.querySelector('[class*="ui-card-info"]') : null;
        return {
            url: a.href,
            // Prefer explicit title sources over the info block (which can start with the model name)
            title: (a.getAttribute('title')
                       || (card && card.querySelector('[class*="title" i]') && card.querySelector('[class*="title" i]').innerText)
                       || (img && img.alt)
                       || (info && info.innerText)
                       || a.innerText || '')
                       .trim().replace(/\\s*\\n\\s*/g, ' '),
            thumb: img ? (img.dataset.original || img.dataset.src || img.currentSrc || img.src || '') : ''
        };
    });
}
"""

REDIRECT_CODES = (301, 302, 303, 307, 308)

MIN_VIDEO_BYTES = 5 * 1024 * 1024   # real videos are tens/hundreds of MB; ad previews are ~1-2 MB


def is_site_media(url):
    """True only for files hosted on pimpbunny.com or its subdomains (ads/trackers live elsewhere)."""
    host = urlparse(url).hostname or ""
    return host == "pimpbunny.com" or host.endswith(".pimpbunny.com")


QUALITY_RE = re.compile(r"(2160|1440|1080|720|480|360|240)\s*p?", re.I)
LABEL_ALIASES = {"4k": "2160p", "uhd": "2160p", "2k": "1440p", "fhd": "1080p", "full hd": "1080p", "hd": "720p"}


def norm_quality(label):
    """'1080', '1080p', 'Full HD', '4K' -> '1080p' / '2160p'. Returns None if not a quality."""
    if not label:
        return None
    t = str(label).strip().lower()
    if t in LABEL_ALIASES:
        return LABEL_ALIASES[t]
    m = QUALITY_RE.search(t)
    return f"{m.group(1)}p" if m else None


# Reads everything the player knows about its qualities, straight from the live page.
CONFIG_JS = """
() => {
    const out = { flashvars: null, sources: [], menu: [], downloads: [] };
    try { if (window.flashvars) out.flashvars = JSON.parse(JSON.stringify(window.flashvars)); } catch (e) {}
    const unwrapAstro = (v) => {
        if (Array.isArray(v) && v.length === 2 && typeof v[0] === 'number') {
            if (v[0] === 0) return unwrapAstro(v[1]);
            if (v[0] === 1 && Array.isArray(v[1])) return v[1].map(unwrapAstro);
        }
        if (Array.isArray(v)) return v.map(unwrapAstro);
        if (v && typeof v === 'object') {
            const res = {};
            for (const [k, val] of Object.entries(v)) res[k] = unwrapAstro(val);
            return res;
        }
        return v;
    };
    const astroSources = [];
    for (const isl of document.querySelectorAll('astro-island[props]')) {
        try {
            const props = unwrapAstro(JSON.parse(isl.getAttribute('props') || '{}'));
            if (Array.isArray(props.sources)) {
                for (const s of props.sources) {
                    if (s && typeof s.src === 'string' && s.src) {
                        astroSources.push({ src: s.src, label: s.name || s.label || '', h: 0 });
                    }
                }
            }
            if (typeof props.initialSource === 'string' && props.initialSource) {
                astroSources.push({ src: props.initialSource, label: '', h: 0 });
            }
        } catch (e) {}
    }
    out.sources = astroSources.concat(Array.from(document.querySelectorAll('video source, video')).map(n => ({
        src: n.currentSrc || n.src || '',
        label: n.getAttribute('title') || n.getAttribute('label') || n.getAttribute('data-quality') || n.getAttribute('size') || '',
        h: n.videoHeight || 0
    })).filter(x => x.src));
    out.downloads = Array.from(document.querySelectorAll(
        'a[href*="get_file"], a[href*="get_video"], a[href*=".mp4"]'
    )).map(a => ({ href: a.href, text: (a.innerText || a.title || '').trim().slice(0, 60) }));
    out.menu = Array.from(document.querySelectorAll(
        '[class*="quality" i] *, [class*="resolution" i] *, [class*="menu" i] li, [class*="setting" i] *, [data-quality], [data-res]'
    )).map(n => (n.innerText || n.getAttribute('data-quality') || n.getAttribute('data-res') || '').trim())
      .filter(t => t && t.length < 20);
    return out;
}
"""

# KVS-style inline config: video_url / video_alt_url[N] with matching *_text labels.
FLASHVAR_URL_RE = re.compile(r"""(video_(?:alt_)?url\d*)\s*[:=]\s*['"]([^'"]+)['"]""")
FLASHVAR_TEXT_RE = re.compile(r"""(video_(?:alt_)?url\d*_text)\s*[:=]\s*['"]([^'"]+)['"]""")


def parse_player_config(html, cfg):
    """
    Collect {quality: url} from (a) inline flashvars in the HTML, (b) window.flashvars,
    (c) <source>/<video> elements. Obfuscated 'function/0/...' values are skipped
    (the player decodes them; the decoded src is picked up from the <video> element).
    """
    found = {}
    pairs = {}
    for key, val in FLASHVAR_URL_RE.findall(html):
        pairs.setdefault(key, {})["url"] = val
    for key, val in FLASHVAR_TEXT_RE.findall(html):
        pairs.setdefault(key.replace("_text", ""), {})["label"] = val
    fv = (cfg or {}).get("flashvars") or {}
    for key, val in fv.items():
        if re.fullmatch(r"video_(?:alt_)?url\d*", key) and isinstance(val, str):
            pairs.setdefault(key, {})["url"] = val
        elif re.fullmatch(r"video_(?:alt_)?url\d*_text", key) and isinstance(val, str):
            pairs.setdefault(key.replace("_text", ""), {})["label"] = val
    for d in pairs.values():
        url, q = d.get("url", ""), norm_quality(d.get("label", ""))
        if url.startswith("http") and ".mp4" in url and q:
            found[q] = url.replace("&amp;", "&")
        elif not q and url.startswith("http"):
            m = re.search(r"_(\d{3,4})p\.mp4", url)
            if m:
                found[m.group(1) + "p"] = url.replace("&amp;", "&")
    for src in (cfg or {}).get("sources", []):
        u = src.get("src", "")
        if not u.startswith("http") or ".mp4" not in u or not is_site_media(u):
            continue   # ad / preview <video> elements on other hosts are ignored
        q = norm_quality(src.get("label")) or (f"{src['h']}p" if src.get("h") else None)
        if not q:
            m = re.search(r"_(\d{3,4})p\.mp4", u) or re.search(r"\d{3,4}x(\d{3,4})\.mp4", u)
            q = f"{m.group(1)}p" if m else None
        if q:
            found.setdefault(q, u)
    for d in (cfg or {}).get("downloads", []):
        u = d.get("href", "")
        if not u.startswith("http") or not (is_site_media(u) or "/get_" in u):
            continue
        q = norm_quality(d.get("text")) or None
        if not q:
            m = re.search(r"_(\d{3,4})p\.mp4", u)
            q = f"{m.group(1)}p" if m else None
        if q:
            found.setdefault(q, u.replace("&amp;", "&"))
    return found


# --- helpers for driving the player's gear (settings) menu ---
VIDEO_STATE_JS = """
() => {
    let best = null, area = 0;
    for (const v of document.querySelectorAll('video')) {
        const r = v.getBoundingClientRect();
        const a = r.width * r.height;
        if (a > area) { area = a; best = v; }
    }
    if (!best) return null;
    const r = best.getBoundingClientRect();
    return { box: { x: r.x, y: r.y, w: r.width, h: r.height },
             src: best.currentSrc || best.src || '', h: best.videoHeight || 0, paused: best.paused };
}
"""

GEAR_CANDIDATES_JS = """
(box) => {
    const out = [];
    const els = document.querySelectorAll('button, [role="button"], a, div, span, i, svg, li');
    for (const el of els) {
        const r = el.getBoundingClientRect();
        if (r.width < 8 || r.height < 8 || r.width > 90 || r.height > 90) continue;
        const cx = r.x + r.width / 2, cy = r.y + r.height / 2;
        if (cx < box.x || cx > box.x + box.w || cy < box.y + box.h * 0.70 || cy > box.y + box.h) continue;
        const st = getComputedStyle(el);
        if (st.visibility === 'hidden' || st.display === 'none' || st.pointerEvents === 'none') continue;
        const label = (el.getAttribute('aria-label') || el.getAttribute('title') ||
                       el.getAttribute('class') || el.getAttribute('id') || el.tagName) + '';
        out.push({ cx: cx, cy: cy, label: label.slice(0, 70), tag: el.tagName });
    }
    return out;
}
"""

QUALITY_ITEMS_JS = """
(box) => {
    const re = /^\\s*(2160|1440|1080|720|480|360|240)\\s*p?(\\s*(hd|fhd|uhd))?\\s*$|^\\s*(4k|full hd|hd)\\s*$/i;
    const out = [];
    for (const el of document.querySelectorAll('li, button, a, div, span, label, [role="menuitem"], [role="option"]')) {
        if (el.children.length > 2) continue;
        const t = (el.innerText || '').trim();
        if (!t || t.length > 14 || !re.test(t)) continue;
        const r = el.getBoundingClientRect();
        if (r.width < 4 || r.height < 4) continue;
        const cx = r.x + r.width / 2, cy = r.y + r.height / 2;
        if (cx < box.x - 40 || cx > box.x + box.w + 40 || cy < box.y - 40 || cy > box.y + box.h + 40) continue;
        const st = getComputedStyle(el);
        if (st.visibility === 'hidden' || st.display === 'none' || st.opacity === '0') continue;
        out.push({ text: t, cx: cx, cy: cy });
    }
    return out;
}
"""

SUBMENU_QUALITY_JS = """
(box) => {
    const re = /quality|resolution/i;
    for (const el of document.querySelectorAll('li, button, a, div, span, [role="menuitem"]')) {
        if (el.children.length > 3) continue;
        const t = (el.innerText || '').trim();
        if (!t || t.length > 30 || !re.test(t)) continue;
        const r = el.getBoundingClientRect();
        if (r.width < 10 || r.height < 10) continue;
        const cx = r.x + r.width / 2, cy = r.y + r.height / 2;
        if (cx < box.x - 40 || cx > box.x + box.w + 40 || cy < box.y - 40 || cy > box.y + box.h + 40) continue;
        const st = getComputedStyle(el);
        if (st.visibility === 'hidden' || st.display === 'none' || st.opacity === '0') continue;
        return { text: t, cx: cx, cy: cy };
    }
    return null;
}
"""

PLAYER_HTML_JS = """
() => {
    let best = null, area = 0;
    for (const v of document.querySelectorAll('video')) {
        const r = v.getBoundingClientRect();
        if (r.width * r.height > area) { area = r.width * r.height; best = v; }
    }
    if (!best) return '';
    let el = best;
    for (let i = 0; i < 3 && el.parentElement && el.parentElement !== document.body; i++) el = el.parentElement;
    return el.outerHTML.slice(0, 8000);
}
"""


class PimpBunnyEngine:
    def __init__(self, headless=True):
        self.headless = headless

    async def get_creator_videos(self, creator_url, max_pages=50):
        """
        Crawl only the provided creator page.
        Does not follow pagination.
        Returns list of {"url", "title", "thumb"} (deduplicated, order preserved).
        """
        parsed = urlparse(creator_url.strip())
        path = parsed.path.rstrip('/') + '/'
        target = parsed._replace(path=path, fragment='').geturl()
        seen = {}
        print(f"Starting bulk scrape for: {target}", flush=True)

        async with async_playwright() as p:
            browser = await p.chromium.launch(
                headless=self.headless,
                args=[
                    "--disable-blink-features=AutomationControlled",
                    "--no-sandbox",
                    "--disable-setuid-sandbox",
                    "--disable-dev-shm-usage",
                ]
            )
            context = await browser.new_context(
                user_agent=UA,
                viewport={"width": 1920, "height": 1080},
                extra_http_headers={"Accept-Language": "en-US,en;q=0.9"}
            )
            page = await context.new_page()
            try:
                print(f"Scraping page: {target}", flush=True)

                response = await page.goto(target, wait_until="domcontentloaded", timeout=45000)
                if response is None or response.status >= 400:
                    status_code = response.status if response else 'None'
                    print(f"Failed to load page. Status: {status_code}", flush=True)
                    return []

                # Give dynamic elements time to hydrate/render
                await page.wait_for_timeout(3000)
                try:
                    await page.wait_for_selector('a[href*="/videos/"], article a', timeout=15000)
                except Exception:
                    pass

                items = await page.evaluate(LINK_JS)
                for it in items:
                    href = it["url"].split('#')[0]
                    if not VIDEO_HREF.search(href):
                        continue
                    if href not in seen:
                        it["url"] = href
                        seen[href] = it

            except Exception as e:
                print(f"Exception during crawl: {e}", flush=True)
                try:
                    content = await page.content()
                    with open("pb_probe_debug.html", "w", encoding="utf-8") as f:
                        f.write(content)
                except Exception:
                    pass
            finally:
                await browser.close()

        videos = list(seen.values())
        print(f"Total unique videos found: {len(videos)}", flush=True)
        return videos

    @staticmethod
    def _mask(u):
        return re.sub(r"(v-acctoken=)[^&\s]+", r"\1***", u)

    async def _try_play(self, page):
        """Best effort: dismiss an age gate and start the player so it requests its mp4."""
        try:
            btn = page.get_by_role("button", name=re.compile(r"(i am|i'm) 18|enter|agree", re.I)).first
            if await btn.count():
                await btn.click(timeout=1500)
        except Exception:
            pass
        try:
            await page.evaluate("() => { const v = document.querySelector('video');"
                                " if (v) { v.muted = true; v.play().catch(() => {}); } }")
        except Exception:
            pass
        for sel in ['.fp-play', '.jw-icon-display', '.vjs-big-play-button',
                    'button[aria-label*="lay" i]', '[class*="play" i]']:
            try:
                el = page.locator(sel).first
                if await el.count():
                    await el.click(timeout=1500)
                    break
            except Exception:
                continue

    async def _cycle_qualities(self, page):
        """
        Open the player's settings/quality menu and click every quality entry so the
        browser makes the real request for each one (captured by on_request).
        Best effort: never raises.
        """
        for opener in ['[class*="setting" i]', '[class*="quality" i]', '[aria-label*="quality" i]',
                       '[aria-label*="setting" i]', '.fp-settings', '.vjs-menu-button', '.jw-icon-settings']:
            try:
                el = page.locator(opener).first
                if await el.count():
                    await el.click(timeout=1500)
                    await page.wait_for_timeout(500)
                    break
            except Exception:
                continue
        try:
            items = page.get_by_text(re.compile(r"^\s*(2160|1440|1080|720|480|360)\s*p?\s*$|^\s*(4k|full hd|hd)\s*$", re.I))
            n = min(await items.count(), 8)
            for i in range(n):
                try:
                    await items.nth(i).click(timeout=1500, force=True)
                    await page.wait_for_timeout(1800)   # let the player request that quality
                    await self._try_play(page)
                except Exception:
                    continue
        except Exception:
            pass

    async def _read_config(self, page):
        try:
            return await page.evaluate(CONFIG_JS)
        except Exception:
            return {}

    async def _read_title(self, page):
        try:
            t = await page.evaluate(
                "() => { const og = document.querySelector('meta[property=\"og:title\"]');"
                " const h1 = document.querySelector('h1');"
                " return (h1 && h1.innerText.trim()) || (og && og.content) || document.title || ''; }")
            t = re.sub(r"\s+", " ", t or "").strip()
            t = re.sub(r"\s*[-|]\s*(pimp\s*bunny|pimpbunny)[^-|]*$", "", t, flags=re.I)
            return t
        except Exception:
            return ""

    async def _player_html(self, page):
        try:
            html = await page.evaluate(PLAYER_HTML_JS)
            return re.sub(r"(acctoken=)[^&\"'\s]+", r"\1***", html or "")
        except Exception:
            return ""

    async def _gear_qualities(self, page, media_seen, log):
        """
        Drive the player the way a person does: play the video, open the gear (settings)
        icon, click each quality in the menu, and take the file the player then loads.
        Returns {"1080p": url, ...}. Never raises; everything it does is written to `log`.
        """
        found = {}
        try:
            await self._try_play(page)
            await page.wait_for_timeout(1500)

            async def vstate():
                try:
                    return await page.evaluate(VIDEO_STATE_JS) or {}
                except Exception:
                    return {}

            async def items():
                try:
                    return await page.evaluate(QUALITY_ITEMS_JS, box)
                except Exception:
                    return []

            st = await vstate()
            if not st.get("box"):
                log.append("no visible <video> element found (player may be inside an iframe)")
                return found
            box = st["box"]
            log.append(f"video box={ {k: int(v) for k, v in box.items()} } h={st.get('h')} src={self._mask(st.get('src', ''))[:80]}")

            async def reveal():
                await page.mouse.move(box["x"] + box["w"] / 2, box["y"] + box["h"] / 2)
                await page.wait_for_timeout(300)
                await page.mouse.move(box["x"] + box["w"] * 0.6, box["y"] + box["h"] * 0.9)
                await page.wait_for_timeout(300)

            await reveal()
            cands = await page.evaluate(GEAR_CANDIDATES_JS, box)
            skip = re.compile(r"full[-_ ]?screen|\bvolume|\bmute|\bplay\b|\bpause|\bnext\b|\bprev|\bseek|\bprogress|\btime(line)?\b", re.I)
            prefer = re.compile(r"setting|gear|cog|quality|config|resolution|menu", re.I)
            cands = [c for c in cands if not skip.search(c["label"])]
            cands.sort(key=lambda c: (0 if prefer.search(c["label"]) else 1, -c["cx"]))
            ordered, seen_pts = [], set()
            for c in cands:
                key = (round(c["cx"] / 6), round(c["cy"] / 6))
                if key not in seen_pts:
                    seen_pts.add(key)
                    ordered.append(c)
            log.append(f"{len(ordered)} control candidates: " +
                       "; ".join(f"{c['tag']}:{c['label'][:28]}@{int(c['cx'])},{int(c['cy'])}" for c in ordered[:12]))

            baseline_pts = {(round(m["cx"] / 6), round(m["cy"] / 6), m["text"]) for m in await items()}

            def new_items(cur_list):
                return [m for m in cur_list if (round(m["cx"] / 6), round(m["cy"] / 6), m["text"]) not in baseline_pts]

            gear, submenu, menu = None, None, []
            for c in ordered[:10]:
                await reveal()
                await page.mouse.click(c["cx"], c["cy"])
                await page.wait_for_timeout(600)
                found_now = new_items(await items())
                if not found_now:
                    sub = await page.evaluate(SUBMENU_QUALITY_JS, box)
                    if sub:
                        await page.mouse.click(sub["cx"], sub["cy"])
                        await page.wait_for_timeout(500)
                        found_now = new_items(await items())
                        if found_now:
                            submenu = sub
                if len({norm_quality(m["text"]) for m in found_now if norm_quality(m["text"])}) >= 2 or found_now:
                    gear = c
                    menu = found_now
                    log.append(f"gear icon = {c['tag']}:{c['label'][:40]} -> menu {[m['text'] for m in menu]}")
                    try:
                        await page.screenshot(path="pb_player_menu.png")
                    except Exception:
                        pass
                    break
                await page.keyboard.press("Escape")

            if not gear:
                log.append("no gear/menu with quality entries appeared")
                try:
                    await page.screenshot(path="pb_player_menu.png")
                except Exception:
                    pass
                return found

            labels = {}
            for m in menu:
                q = norm_quality(m["text"])
                if q:
                    labels.setdefault(q, m["text"])
            order = sorted(labels, key=lambda q: int(q[:-1]), reverse=True)
            log.append(f"qualities in menu: {order}")

            used = set()
            for q in order:
                cur = [m for m in new_items(await items()) if norm_quality(m["text"]) == q]
                if not cur:     # the previous click closed the menu: reopen it
                    await reveal()
                    await page.mouse.click(gear["cx"], gear["cy"])
                    await page.wait_for_timeout(500)
                    if submenu:
                        await page.mouse.click(submenu["cx"], submenu["cy"])
                        await page.wait_for_timeout(500)
                    cur = [m for m in new_items(await items()) if norm_quality(m["text"]) == q]
                if not cur:
                    log.append(f"{q}: menu entry not found after reopening")
                    continue
                before_idx = len(media_seen)
                before_src = (await vstate()).get("src", "")
                await page.mouse.click(cur[0]["cx"], cur[0]["cy"])

                url = None
                for _ in range(16):      # wait up to ~8 s for the player to load that quality
                    await page.wait_for_timeout(500)
                    for u in media_seen[before_idx:]:
                        if ".mp4" in u and (re.search(r"_\d{3,4}p\.mp4", u) or is_site_media(u)) and u not in used:
                            url = u
                    now = await vstate()
                    src = now.get("src", "")
                    if not url and src.startswith("http") and src != before_src and src not in used:
                        url = src
                    if url:
                        break
                if not url:   # quality may already have been the active one
                    now = await vstate()
                    src = now.get("src", "")
                    if src.startswith("http") and abs((now.get("h") or 0) - int(q[:-1])) <= 16 and src not in used:
                        url = src
                if url:
                    found[q] = url
                    used.add(url)
                    log.append(f"{q}: {self._mask(url)[:110]}")
                else:
                    log.append(f"{q}: clicked, but no new video file was loaded")
        except Exception as e:
            log.append(f"error: {type(e).__name__}: {str(e)[:150]}")
        return found

    async def _resolve_and_validate(self, context, url, referer, label):
        """
        Use the live browser session (same cookies / UA / IP as the page) to request
        the file with Range: bytes=0-0 and follow redirects manually, hop by hop.

        Returns (ok, final_url, info_string).
        On success final_url is the last URL in the redirect chain, which is the one
        that actually serves bytes (it may carry its own token).
        """
        headers = {
            "Referer": referer,
            "Accept": "*/*",
            "Accept-Language": "en-US,en;q=0.9",
            "Range": "bytes=0-0",
        }
        current = url
        for hop in range(6):
            try:
                resp = await context.request.get(
                    current,
                    headers=headers,
                    max_redirects=0,
                    fail_on_status_code=False,
                    timeout=30000,
                )
            except Exception as e:
                print(f"  [resolve] {label} hop {hop}: request error {self._mask(str(e))[:160]}", flush=True)
                return False, url, f"request error: {type(e).__name__}"

            status = resp.status
            loc = resp.headers.get("location", "")
            crange = resp.headers.get("content-range", "")
            print(f"  [resolve] {label} hop {hop}: HTTP {status} "
                  f"{self._mask(current)[:110]}"
                  f"{' -> ' + self._mask(loc)[:110] if loc else ''}"
                  f"{' range=' + crange if crange else ''}", flush=True)

            if status in REDIRECT_CODES and loc:
                current = urljoin(current, loc)
                continue
            if status in (200, 206):
                ctype = (resp.headers.get("content-type") or "").lower()
                clen = resp.headers.get("content-length", "")
                # A real video answers with a media content-type. HTML/JSON/text here means an error,
                # login or "not available" page that merely returned HTTP 200.
                if ctype.startswith("text/") or "html" in ctype or "json" in ctype:
                    try:
                        snippet = re.sub(r"\s+", " ", (await resp.text())[:160])
                    except Exception:
                        snippet = ""
                    print(f"  [resolve] {label}: NOT a video (content-type={ctype}, length={clen}) body: {snippet}", flush=True)
                    return False, url, f"not media (content-type {ctype})"
                tm = re.search(r"/(\d+)\s*$", crange or "")
                if tm:
                    total = int(tm.group(1))
                elif status == 200 and clen.isdigit():
                    total = int(clen)
                else:
                    total = 0
                if total < 5 * 1024 * 1024:
                    print(f"  [resolve] {label}: rejected (size={total or 'unknown'}, content-type={ctype or 'none'}) - not the real video", flush=True)
                    return False, url, f"too small or unknown size ({total or 'unknown'} bytes)"
                return True, current, f"HTTP {status} {crange} {ctype}".strip()
            return False, url, f"HTTP {status} at hop {hop}"

        return False, url, "too many redirects"

    async def probe_video(self, video_url, max_wait=40):
        """
        Open one video page, return tokenized direct links per quality plus
        cookies + referer for the downloader.

        Video pages keep loading ads/trackers forever, so we never wait for
        "networkidle": we load the DOM, then poll until a media link shows up.

        Each link is then verified (and its redirects resolved) from inside the
        browser session, so the downloader receives a URL that is known to work.
        """
        print(f"Probing video: {video_url}", flush=True)
        sniffed = {}        # quality -> url captured from real network requests
        media_seen = []     # every media-looking request (for diagnostics)
        media_headers = {}  # headers the browser itself sent on the first mp4 request

        def on_request(req):
            u = req.url
            if re.search(r"\.(mp4|m3u8|webm)(\?|&|/|$)", u) or "remote_control.php" in u:
                media_seen.append(u)
                if not media_headers:
                    try:
                        media_headers.update(req.headers)
                    except Exception:
                        pass
            # name styles seen: ..._1080p.mp4  and  .../850x480.mp4
            m = re.search(r"_(\d{3,4})p\.mp4", u)
            if m:
                sniffed[m.group(1) + "p"] = u      # same as the original code
            else:
                m = re.search(r"\d{3,4}x(\d{3,4})\.mp4", u)
                if m and is_site_media(u):
                    sniffed[m.group(1) + "p"] = u

        player_cfg = {}

        def scan(html):
            html = html_lib.unescape(html)
            found = {}
            for full_url, quality in MP4_PATTERN.findall(html):
                found[quality] = full_url.replace("&amp;", "&")
            for q, u in parse_player_config(html, player_cfg).items():
                found.setdefault(q, u)
            return found

        validated = {}
        notes = {}

        async with async_playwright() as p:
            browser = await p.chromium.launch(
                headless=self.headless,
                args=[
                    "--disable-blink-features=AutomationControlled",
                    "--no-sandbox",
                    "--disable-setuid-sandbox",
                    "--disable-dev-shm-usage",
                    "--disable-gpu",
                ]
            )
            try:
                context = await browser.new_context(
                    user_agent=UA,
                    viewport={"width": 1920, "height": 1080},
                    locale="en-US",
                    timezone_id="America/New_York"
                )
                page = await context.new_page()
                page.on("request", on_request)

                await page.goto(video_url, wait_until="domcontentloaded", timeout=60000)

                # Wait extra time for any Cloudflare/security challenge to automatically pass
                print("Waiting for potential security check / challenge to clear...", flush=True)
                await page.wait_for_timeout(7000)

                qualities, content, played = {}, "", False
                t0 = time.monotonic()
                while time.monotonic() - t0 < max_wait:
                    try:
                        content = (await page.content()).replace("\\/", "/")
                        player_cfg.clear(); player_cfg.update(await self._read_config(page))
                        qualities = {**scan(content), **sniffed}
                        if qualities:
                            break
                    except Exception:
                        # Ignore transient navigation content-refresh errors
                        pass

                    if not played and time.monotonic() - t0 > 6:
                        await self._try_play(page)
                        played = True
                    await page.wait_for_timeout(1000)

                if qualities:
                    # The player usually loads only its default quality. Click through the
                    # quality menu so the others are requested, then wait until the set stops growing.
                    # Use the player like a person: play, open the gear icon, pick each quality.
                    gear_log = []
                    if len(qualities) < 2:
                        gear = await self._gear_qualities(page, media_seen, gear_log)
                        for gq, gu in gear.items():
                            qualities.setdefault(gq, gu)
                    else:
                        gear_log.append(f"skipped: already discovered {sorted(qualities)} from player config")
                    player_html = await self._player_html(page)
                    for gl in gear_log:
                        print(f"  [gear] {gl}", flush=True)
                    stable_since, last_n = time.monotonic(), -1
                    settle_deadline = time.monotonic() + 12
                    while time.monotonic() < settle_deadline:
                        try:
                            content = (await page.content()).replace("\\/", "/")
                            player_cfg.clear(); player_cfg.update(await self._read_config(page))
                            qualities = {**scan(content), **sniffed, **qualities}
                        except Exception:
                            pass
                        if len(qualities) != last_n:
                            last_n, stable_since = len(qualities), time.monotonic()
                        elif time.monotonic() - stable_since >= 3:
                            break
                        await page.wait_for_timeout(1000)
                    print(f"  [debug] qualities discovered: {sorted(qualities, key=lambda q: int(q[:-1]), reverse=True)}", flush=True)
                    try:
                        await page.screenshot(path="pb_player.png")
                    except Exception:
                        pass
                    try:
                        with open("pb_quality_debug.json", "w", encoding="utf-8") as f:
                            json.dump({"url": video_url,
                                       "qualities": sorted(qualities),
                                       "gear_log": gear_log,
                                       "player_html": player_html,
                                       "sniffed": sorted(sniffed),
                                       "menu_text": player_cfg.get("menu", [])[:40],
                                       "flashvar_keys": sorted((player_cfg.get("flashvars") or {}).keys()),
                                       "downloads": [{**x, "href": self._mask(x["href"])[:200]} for x in player_cfg.get("downloads", [])][:20],
                                       "sources": [{**x, "src": self._mask(x["src"])[:200]} for x in player_cfg.get("sources", [])][:10],
                                       "site_media_requests": [self._mask(u)[:200] for u in media_seen if is_site_media(u)][:15]},
                                      f, indent=2)
                    except Exception:
                        pass

                info = {}
                if not qualities:
                    # last resort: what is the <video> element actually playing?
                    try:
                        info = await page.evaluate(
                            "() => { const v = document.querySelector('video');"
                            " return { h: v ? v.videoHeight : 0, src: v ? (v.currentSrc || v.src) : '',"
                            " sources: Array.from(document.querySelectorAll('video source')).map(s => s.src) }; }")
                        src = info.get("src") or ""
                        if ".mp4" in src and info.get("h"):
                            qualities[f"{info['h']}p"] = src
                    except Exception:
                        pass

                # ---- verify + resolve every link inside the live browser session ----
                if qualities:
                    if media_headers:
                        shown = {k: v for k, v in media_headers.items()
                                 if k.lower() in ("range", "referer", "accept", "sec-fetch-dest",
                                                  "sec-fetch-mode", "sec-fetch-site", "user-agent")}
                        print(f"  [debug] headers the browser sent on its own mp4 request: {shown}", flush=True)
                        print(f"  [debug] (all header names: {sorted(media_headers.keys())})", flush=True)

                    ordered_try = sorted(qualities.items(), key=lambda kv: int(kv[0][:-1]), reverse=True)
                    for q, u in ordered_try:
                        if q in validated:
                            continue
                        ok, final_url, note = await self._resolve_and_validate(context, u, video_url, q)
                        notes[q] = note
                        if ok:
                            validated[q] = final_url
                    print(f"  [debug] browser-verified qualities: {list(validated.keys()) or 'NONE'}", flush=True)
                    for q, n in notes.items():
                        print(f"  [debug]   {q}: {n}", flush=True)

                page_title = await self._read_title(page)

                # cookies AFTER requests so any cookie set during redirects is included
                cookies = await context.cookies()
                cookie_str = "; ".join(f"{c['name']}={c['value']}" for c in cookies)

                if not qualities:
                    try:
                        body = (await page.inner_text("body"))[:300].replace("\n", " ")
                    except Exception:
                        body = "Could not retrieve body text during navigation."
                    print(f"  [debug] final URL : {page.url}", flush=True)
                    print(f"  [debug] title     : {await page.title()}", flush=True)
                    print(f"  [debug] <video>   : element check failed or none found, info={info}", flush=True)
                    print(f"  [debug] media requests seen: {len(media_seen)}", flush=True)
                    for u in media_seen[:10]:
                        print(f"    {self._mask(u)[:200]}", flush=True)
                    print(f"  [debug] body start: {body}", flush=True)
                    try:
                        with open("pb_probe_debug.html", "w", encoding="utf-8") as f:
                            f.write(self._mask(content))
                    except Exception:
                        pass
            finally:
                await browser.close()

        if not qualities:
            return {"error": "No media links found on the video page (see [debug] lines)."}

        # Prefer browser-verified (redirect-resolved) URLs. If a quality failed
        # verification, still pass the original so behaviour never regresses.
        if validated:
            final = dict(validated)
            dropped = sorted(set(qualities) - set(validated))
            if dropped:
                print(f"  [debug] dropped unverified qualities: {dropped}", flush=True)
        else:
            final = dict(qualities)   # nothing verified: keep old behaviour

        ordered = dict(sorted(final.items(), key=lambda kv: int(kv[0][:-1]), reverse=True))
        return {
            "referer": video_url,
            "title": page_title,
            "cookies": cookie_str,
            "user_agent": UA,
            "streams": ordered,
            "available_qualities": list(ordered.keys()),  # highest first
            "verified_qualities": sorted(validated.keys(), key=lambda s: int(s[:-1]), reverse=True),
        }


if __name__ == "__main__":
    engine = PimpBunnyEngine(headless=True)
    test_url = "https://pimpbunny.com/the-nanny-s-secret_v1/"
    print(json.dumps(asyncio.run(engine.probe_video(test_url)), indent=4))