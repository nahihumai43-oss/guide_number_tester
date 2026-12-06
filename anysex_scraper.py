#!/usr/bin/env python3
"""Authorized-access video listing metadata and observed media URL collector.

Does not solve challenges, spoof authentication, or generate CDN signatures.
"""
import argparse
import json
import logging
import re
import sys
import time
from pathlib import Path
from urllib.parse import urljoin, urlsplit, urlunsplit
from selenium.webdriver.common.by import By

from bs4 import BeautifulSoup
from selenium import webdriver
from selenium.common.exceptions import TimeoutException, WebDriverException
from selenium.webdriver.chrome.options import Options

LOG = logging.getLogger("anysex")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
QUALITY_KEYS = ["Auto", "2160p", "1080p", "720p", "480p", "360p", "240p", "144p"]
AD_DOMAINS = ["doubleclick.net", "googlesyndication.com", "googleadservices.com",
              "adnxs.com", "exoclick.com", "trafficjunky.net", "popads.net"]


def config_read(name):
    cfg = json.loads(Path(name).read_text(encoding="utf-8"))
    if "base_url" not in cfg:
        raise ValueError("Missing config: base_url")
    for key, default in (("output_json", "anysex_playlist.json"), ("scroll_count", 3),
                         ("page_wait_seconds", 4), ("video_wait_seconds", 14),
                         ("max_videos_per_page", 12), ("block_ads", True),
                         ("require_stream", True), ("min_remaining_seconds", 120)):
        cfg.setdefault(key, default)

    # New format: categories: [{"slug":"indian", "pages":[1,2,3]}]
    # Old single-category config remains supported.
    if "categories" not in cfg:
        if not all(k in cfg for k in ("category_path", "category", "start_page", "end_page")):
            raise ValueError("Provide categories[] or legacy single-category options")
        cfg["categories"] = [{"slug": cfg["category"],
                              "path": cfg["category_path"],
                              "pages": list(range(int(cfg["start_page"]), int(cfg["end_page"]) + 1))}]
    if not isinstance(cfg["categories"], list) or not cfg["categories"]:
        raise ValueError("categories must be a nonempty array")
    page_count = 0
    for category in cfg["categories"]:
        slug = str(category.get("slug", "")).strip().lower()
        if not re.fullmatch(r"[a-z0-9_-]+", slug):
            raise ValueError("Invalid category slug: " + slug)
        # Explicit URL lists support homepage and /videos/new/ URLs as well as categories.
        urls = category.get("urls")
        pages = category.get("pages")
        if urls is not None:
            if not isinstance(urls, list) or not urls:
                raise ValueError("urls must be a nonempty list for category " + slug)
            base = urlsplit(cfg["base_url"])
            normalized = []
            for raw in urls:
                if not isinstance(raw, str):
                    raise ValueError("Each URL must be a string")
                target = urlsplit(urljoin(cfg["base_url"], raw))
                if target.scheme != "https" or target.hostname != base.hostname or target.username or target.password or target.query or target.fragment:
                    raise ValueError("Category URL must be a clean HTTPS page from base_url: " + raw)
                normalized.append(urlunsplit((target.scheme, target.netloc, target.path, "", "")))
            category["urls"] = list(dict.fromkeys(normalized))
            page_count += len(category["urls"])
        else:
            if not isinstance(pages, list) or not pages:
                raise ValueError("pages must be a nonempty list for category " + slug)
            if any(type(n) is not int or n < 1 or n > 10000 for n in pages):
                raise ValueError("Page numbers must be integers between 1 and 10000")
            category["pages"] = list(dict.fromkeys(pages))
            page_count += len(category["pages"])
        category["slug"] = slug
    if page_count > 500:
        raise ValueError("Too many requested category pages (max 500)")
    return cfg


def listing_url(cfg, category, n):
    slug = category["slug"]
    path = category.get("path", f"/videos/categories/{slug}/")
    if not path.startswith("/") or "//" in path or ".." in path:
        raise ValueError("Category path must be a safe local path")
    if n == 1:
        # For consistency with the user's requested /1/ URL.
        template = category.get("page_url_format", path.rstrip("/") + "/{page}/")
    else:
        template = category.get("page_url_format", path.rstrip("/") + "/{page}/")
    return urljoin(cfg["base_url"], template.format(page=n))


def driver_create(cfg):
    opts = Options()
    for flag in ("--headless=new", "--no-sandbox", "--disable-dev-shm-usage",
                 "--window-size=1365,900", "--mute-audio", "--autoplay-policy=no-user-gesture-required"):
        opts.add_argument(flag)
    opts.page_load_strategy = "eager"
    opts.set_capability("goog:loggingPrefs", {"performance": "ALL"})
    browser = webdriver.Chrome(options=opts)
    browser.set_page_load_timeout(55)
    browser.execute_cdp_cmd("Network.enable", {})
    if cfg["block_ads"]:
        browser.execute_cdp_cmd("Network.setBlockedURLs", {
            "urls": ["*://*." + d + "/*" for d in AD_DOMAINS]
        })
        LOG.info("Ad/tracker filter on: %d known domains", len(AD_DOMAINS))
    return browser


def visit(driver, url):
    try:
        driver.get(url)
    except TimeoutException:
        LOG.warning("Page timeout (checking partial HTML): %s", url)


def challenge(html, title):
    t = (title + " " + html[:25000]).lower()
    return any(x in t for x in ("just a moment...", "cf-challenge", "challenge-platform",
                                 "performing security verification", "captcha verification"))


def save_debug(driver, label):
    folder = Path("anysex_debug")
    folder.mkdir(exist_ok=True)
    safe = re.sub(r"[^a-z0-9_-]", "_", label.lower())
    (folder / (safe + ".html")).write_text(driver.page_source, encoding="utf-8")
    (folder / (safe + ".json")).write_text(json.dumps({
        "requested_label": label, "current_url": driver.current_url,
        "page_title": driver.title,
        "anchor_count": len(BeautifulSoup(driver.page_source, "html.parser").select("a[href]")),
        "challenge_detected": challenge(driver.page_source, driver.title),
        "sample_links": [a.get("href") for a in BeautifulSoup(driver.page_source, "html.parser").select("a[href]")[:20]]
    }, indent=2), encoding="utf-8")
    try:
        driver.save_screenshot(str(folder / (safe + ".png")))
    except WebDriverException:
        pass


def video_link(url, cfg):
    """Match actual video pages: /video/<numeric-id>/<slug>/.

    Previous version only matched a single path component after /video/.
    """
    parsed = urlsplit(url)
    allowed = (urlsplit(cfg["base_url"]).hostname or "").removeprefix("www.")
    hostname = (parsed.hostname or "").removeprefix("www.")
    if hostname != allowed:
        return False
    path = parsed.path.rstrip("/")
    return bool(re.fullmatch(r"/video/\d+/[^/]+", path, re.I))


def listing_links(driver, cfg):
    found = {}
    for i in range(int(cfg["scroll_count"]) + 1):
        soup = BeautifulSoup(driver.page_source, "html.parser")
        LOG.info("Scroll=%d anchors=%d", i, len(soup.select("a[href]")))
        for anchor in soup.select("a[href]"):
            url = urljoin(driver.current_url, anchor.get("href", ""))
            if not video_link(url, cfg):
                continue
            u = urlsplit(url)
            canonical = urlunsplit((u.scheme, u.netloc, u.path.rstrip("/") or "/", "", ""))
            img = anchor.find("img")
            image = ((img.get("data-src") or img.get("data-original") or img.get("src") or "") if img else "")
            title = anchor.get("title") or anchor.get("aria-label") or anchor.get_text(" ", strip=True)
            old = found.setdefault(canonical, {"title": "", "thumbnail": ""})
            if title and not old["title"]:
                old["title"] = title.strip()
            if image and not old["thumbnail"]:
                old["thumbnail"] = urljoin(driver.current_url, image)
        if i < int(cfg["scroll_count"]):
            driver.execute_script("window.scrollTo(0, document.body.scrollHeight)")
            time.sleep(1.3)
    return found


def network_events(driver):
    """Read observed network requests and responses (not guessed URLs)."""
    try:
        events = driver.get_log("performance")
    except WebDriverException:
        return []
    found = []
    for event in events:
        try:
            msg = json.loads(event["message"])["message"]
            method = msg.get("method", "")
            params = msg.get("params", {})
            if method == "Network.responseReceived":
                obj = params.get("response", {})
                status = int(obj.get("status", 0))
                if 200 <= status < 400:
                    found.append((obj.get("url", ""), (obj.get("mimeType") or "").lower()))
            elif method == "Network.requestWillBeSent":
                found.append((params.get("request", {}).get("url", ""), ""))
        except (KeyError, ValueError, TypeError):
            continue
    return found


def player_activate(driver):
    """Trigger a normal video player, including a player embedded in an iframe.

    We do not click arbitrary page elements, login prompts, or advertisement links.
    """
    play_selectors = (
        ".vjs-big-play-button",
        ".jwplayer .jw-icon-display",
        ".jwplayer .jw-icon-playback",
        ".plyr__control--overlaid",
        ".fp-play",
        "button[aria-label='Play']",
        "button[title='Play']",
        ".video-player .play-button",
        "[data-testid='play-button']",
    )

    def play_in_current_frame():
        try:
            state = driver.execute_script("""
              let attempted = 0;
              for (const v of document.querySelectorAll('video')) {
                v.muted = true;
                try {
                  const p = v.play();
                  if (p && p.catch) p.catch(() => {});
                  attempted++;
                } catch (e) {}
              }
              return attempted;
            """)
        except WebDriverException:
            state = 0
        for selector in play_selectors:
            try:
                for node in driver.find_elements(By.CSS_SELECTOR, selector)[:3]:
                    if node.is_displayed() and node.is_enabled():
                        try:
                            node.click()
                            LOG.info("Clicked player control: %s", selector)
                            return True
                        except WebDriverException:
                            try:
                                driver.execute_script("arguments[0].click()", node)
                                LOG.info("Clicked player control via JS: %s", selector)
                                return True
                            except WebDriverException:
                                continue
            except WebDriverException:
                pass
        if state:
            LOG.info("Called play() on %d HTML5 video(s) in current frame", state)
        return False

    driver.switch_to.default_content()
    if play_in_current_frame():
        driver.switch_to.default_content()
        return True

    try:
        frames = driver.find_elements(By.CSS_SELECTOR, "iframe")
        LOG.info("Searching %d iframes for a play button", min(len(frames), 6))
        for index in range(min(len(frames), 6)):
            driver.switch_to.default_content()
            frames = driver.find_elements(By.CSS_SELECTOR, "iframe")
            try:
                driver.switch_to.frame(frames[index])
                if play_in_current_frame():
                    driver.switch_to.default_content()
                    return True
            except WebDriverException:
                continue
    finally:
        driver.switch_to.default_content()
    LOG.warning("No recognized video player control available to activate")
    return False


def gather_observations(driver):
    """Capture URLs from performance events and page DOM as encountered."""
    obs = network_events(driver)
    try:
        resources = driver.execute_script("""
          return performance.getEntriesByType('resource').map(e => e.name);
        """) or []
        obs.extend((u, "") for u in resources if isinstance(u, str))
    except WebDriverException:
        pass
    soup = BeautifulSoup(driver.page_source, "html.parser")
    for node in soup.select("video[src], source[src]"):
        src = node.get("src", "")
        if src and not src.startswith("blob:"):
            obs.append((urljoin(driver.current_url, src), ""))
    for key in ("og:video", "og:video:url", "og:video:secure_url"):
        node = soup.find("meta", attrs={"property": key})
        if node and node.get("content"):
            obs.append((urljoin(driver.current_url, node["content"]), ""))
    # Some players expose the already-issued URL in a script property, not a DOM <video> tag.
    # This only reads literal observed URL strings; it doesn't generate CDN signatures.
    for raw in re.findall(r'https?:[^\s"\'<>\\]+\.mp4(?:\?[^\s"\'<>\\]*)?', driver.page_source):
        obs.append((raw.replace("&amp;", "&"), ""))
    return obs


def url_quality(url):
    name = urlsplit(url).path.split("/")[-1].lower()
    for k in QUALITY_KEYS[1:]:
        if re.search(r"(?<!\d)" + re.escape(k) + r"(?!\d)", name) or re.search(r"(?<!\d)" + k[:-1] + r"(?=\.mp4$)", name):
            return k
    return "Auto"


def expiry_valid(url, cfg):
    # Interpret known signed expiry paths; don't pretend to renew signed URLs.
    now = time.time() + int(cfg["min_remaining_seconds"])
    for pattern in (r"(?:^|[,/])end=(\d{10})(?:[,/]|$)",
                    r"(?:^|[,/])(?:exp|expires)=(\d{10})(?:[,/]|$)",
                    r"==,(\d{10})(?:/|$)"):
        match = re.search(pattern, url)
        if match:
            return int(match.group(1)) > now
    return True


def is_target_mp4(url):
    """Accept only exact CDN host and .mp4-ending resource paths."""
    try:
        parsed = urlsplit(url)
        return (
            parsed.scheme == "https"
            and (parsed.hostname or "").lower() == "vcdn.anysex.com"
            and parsed.path.lower().endswith(".mp4")
            and "/" in parsed.path
        )
    except (TypeError, ValueError):
        return False


def media_select(driver, cfg, observations=None):
    """Return observed concrete MP4s only; never .m3u8 or media fragments."""
    observations = observations if observations is not None else gather_observations(driver)

    candidates = []
    seen = set()
    for url, mime in observations:
        if url in seen:
            continue
        seen.add(url)
        if not is_target_mp4(url):
            continue
        if any(marker in url.lower() for marker in ("_tpl_", "preview")):
            continue
        if not expiry_valid(url, cfg):
            LOG.info("Skipped expired/near-expiry MP4: %s", urlsplit(url).path[-80:])
            continue
        if mime.startswith(("text/html", "application/json")):
            continue
        quality = url_quality(url)
        name = urlsplit(url).path.rsplit("/", 1)[-1].lower()
        quality_score = {"2160p": 6, "1080p": 5, "720p": 4,
                         "480p": 3, "360p": 2, "240p": 1, "144p": 0}
        # Prefer compatible named resolutions; still preserve unknown .mp4 filenames.
        score = (1 if ("h264" in name or "avc" in name) else 0,
                 quality_score.get(quality, -1))
        candidates.append((score, quality, url))

    candidates.sort(key=lambda item: item[0], reverse=True)
    qualities = {key: "" for key in QUALITY_KEYS}
    for _, quality, url in candidates:
        if quality != "Auto" and not qualities[quality]:
            qualities[quality] = url

    selected = candidates[0][2] if candidates else ""
    qualities["Auto"] = selected
    LOG.info("Observed target CDN MP4 URLs: %d; selected=%s", len(candidates), bool(selected))
    return selected, qualities


def og(soup, key):
    node = soup.find("meta", attrs={"property": key})
    return (node.get("content") or "").strip() if node else ""


def scrape_video(driver, page_url, fallback, cfg):
    # Clear stale requests before navigating to the next video.
    try:
        driver.get_log("performance")
    except WebDriverException:
        pass
    visit(driver, page_url)
    time.sleep(2)
    if challenge(driver.page_source, driver.title):
        LOG.warning("Verification/challenge on video page: %s", page_url)
        save_debug(driver, "video_access_challenge")
        return None

    observations = gather_observations(driver)
    LOG.info("Waiting for explicit player activation on %s", page_url)
    play_clicked = player_activate(driver)
    LOG.info("Player activation attempted: %s", play_clicked)
    # Capture additional requests while the player starts; not just after a single sleep.
    timeout = max(8, int(cfg["video_wait_seconds"]))
    last_count = 0
    for second in range(timeout):
        time.sleep(1)
        observations.extend(gather_observations(driver))
        if len(observations) != last_count:
            last_count = len(observations)
        if second in (2, 5):
            LOG.info("After play: %d observed requests at %ds", len(observations), second + 1)
        if any(is_target_mp4(url) and expiry_valid(url, cfg) for url, _ in observations):
            LOG.info("Target MP4 observed after %d seconds", second + 1)
            break

    stream, qualities = media_select(driver, cfg, observations)
    soup = BeautifulSoup(driver.page_source, "html.parser")
    thumb = og(soup, "og:image") or fallback["thumbnail"]
    if not stream:
        # Save safe diagnostic metadata, not signed CDN tokens.
        hosts = sorted({urlsplit(u).hostname for u, _ in observations if u.startswith("https://")})
        LOG.warning("No matching MP4 on %s; observed hosts=%s", page_url, hosts[:20])
        save_debug(driver, "video_no_mp4_" + (re.search(r"/video/(\d+)/", page_url).group(1) if re.search(r"/video/(\d+)/", page_url) else "unknown"))
    return {"category": cfg["category"],
            "title": og(soup, "og:title") or fallback["title"],
            "page_url": page_url, "stream_url": stream,
            "thumbnail": urljoin(driver.current_url, thumb) if thumb else "",
            "qualities": qualities}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", default="anysex_config.json")
    args = parser.parse_args()
    cfg = config_read(args.config)
    browser = None
    results, seen = [], set()
    try:
        browser = driver_create(cfg)
        for category in cfg["categories"]:
            category_cfg = dict(cfg)
            category_cfg["category"] = category["slug"]
            page_urls = category.get("urls") or [listing_url(cfg, category, page) for page in category["pages"]]
            for page_index, url in enumerate(page_urls, 1):
                label = urlsplit(url).path or "/"
                LOG.info("Category %s listing %d/%d: %s", category["slug"], page_index, len(page_urls), url)
                visit(browser, url)
                time.sleep(int(cfg["page_wait_seconds"]))
                if challenge(browser.page_source, browser.title):
                    LOG.error("Access challenge detected on %s listing %s; no bypass attempted", category["slug"], label)
                    save_debug(browser, f"{category['slug']}_listing_{page_index}_challenge")
                    continue
                links = listing_links(browser, category_cfg)
                LOG.info("Category %s listing %s video links: %d", category["slug"], label, len(links))
                if not links:
                    save_debug(browser, f"{category['slug']}_listing_{page_index}_no_links")
                limit = int(cfg["max_videos_per_page"])
                for index, (video_url, fallback) in enumerate(links.items()):
                    if limit and index >= limit:
                        break
                    if video_url in seen:
                        continue
                    seen.add(video_url)
                    try:
                        item = scrape_video(browser, video_url, fallback, category_cfg)
                    except WebDriverException:
                        LOG.exception("Video failed: %s", video_url)
                        continue
                    if item and (item["stream_url"] or not cfg["require_stream"]):
                        results.append(item)
                        LOG.info("Category %s video %d: stream=%s", category["slug"], len(results), bool(item["stream_url"]))
        if not results or not any(item.get("stream_url") for item in results):
            LOG.error("No valid vcdn.anysex.com MP4 streams; old playlist preserved")
            return 1
        output = Path(cfg["output_json"])
        output.parent.mkdir(parents=True, exist_ok=True)
        temp = output.with_name(output.name + ".tmp")
        temp.write_text(json.dumps(results, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        temp.replace(output)
        LOG.info("Saved %d items to %s (%d with streams)", len(results), output,
                 sum(bool(x["stream_url"]) for x in results))
        return 0
    except Exception:
        LOG.exception("Scraper error")
        return 1
    finally:
        if browser:
            browser.quit()


if __name__ == "__main__":
    sys.exit(main())
