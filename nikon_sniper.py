import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Any, Optional
from playwright.sync_api import Page, TimeoutError as PlaywrightTimeoutError, sync_playwright

# ================= CONFIGURATION =================
BARK_KEY = os.environ.get("BARK_KEY", "").strip()
REFURB_MAIN_URL = "https://www.nikonusa.com/refurbished-cameras"
REFURB_CATALOG_BASE = "https://www.nikonusa.com/refurbished-cameras?limit=100&offset={offset}"
STATE_FILE = "state.json"

# Minimum drop required to trigger an individual/catalog price-drop alert
MIN_DROP_DOLLARS = 15.0
MIN_DROP_PERCENT = 3.0

# Promo banner / page sale patterns (matches 10%, 15%, 20%, flash sales, extra savings, etc.)
SALE_BANNER_PATTERNS = [
    r"(?:extra|additional|take\s+an?\s+extra|save\s+an?\s+extra)\s+\d+%",
    r"\d+%\s*off\s+(?:all\s+)?refurb",
    r"refurbished\s+(?:flash\s+)?sale",
    r"discount\s+applied\s+in\s+cart",
    r"save\s+up\s+to\s+(?:\$[0-9,]+|\d+%)\s+on\s+refurb",
    r"extra\s+\$[0-9,]+\s+off\s+refurb",
]

# Non-camera sports optics to skip so alerts stay focused on cameras & lenses
EXCLUDED_OPTICS_TERMS = [
    "binocular",
    "aculon",
    "prostaff",
    "monarch",
    "trailblazer",
    "sportstar",
    "stabilized",
    "rangefinder",
    "coolshot",
    "fieldscope",
    "spotting scope",
    "monocular",
    "riflescope",
]

BOT_BLOCK_MARKERS = [
    "access denied",
    "you don't have permission to access",
    "attention required! | cloudflare",
    "verify you are human",
    "worker threw exception",
    "pardon our interruption",
]

NOT_FOUND_MARKERS = [
    "it doesn’t look like that page is here",
    "it doesn't look like that page is here",
    "page not found",
]
# =================================================


def log_error(message: str) -> None:
    """Logs an error message, using GitHub Actions error annotations when in CI."""
    if os.environ.get("GITHUB_ACTIONS") == "true":
        print(f"::error::{message}")
    else:
        print(f"ERROR: {message}", file=sys.stderr)


def parse_bark_config(raw_value: str) -> tuple[str, str]:
    """Accepts either a raw Bark device key or a full Bark URL like https://api.day.app/<key>/."""
    value = raw_value.strip()
    if not value:
        return "", ""
    if value.startswith("http://") or value.startswith("https://"):
        parsed = urllib.parse.urlparse(value)
        path_parts = [part for part in parsed.path.split("/") if part]
        if not path_parts:
            return "", ""
        endpoint = f"{parsed.scheme}://{parsed.netloc}/push"
        return endpoint, path_parts[0]
    return "https://api.day.app/push", value


def send_push_alert(title: str, message: str, target_url: str, dry_run: bool = False) -> bool:
    """Sends an instant push notification to iPhone via Bark API. Returns True on confirmed delivery."""
    if dry_run:
        print(f"[DRY RUN] Would send Bark alert: {title} | {message} | {target_url}")
        return True

    endpoint, device_key = parse_bark_config(BARK_KEY)
    if not device_key:
        log_error("BARK_KEY environment variable is not set; skipping push alert.")
        return False

    payload = {
        "device_key": device_key,
        "title": title,
        "body": message,
        "url": target_url,
        "group": "nikon",
        "sound": "calypso",
        "icon": "https://www.nikonusa.com/favicon.ico",
    }

    req = urllib.request.Request(
        endpoint,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": "NikonSniper/3.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw_body = resp.read().decode("utf-8", errors="replace")
            try:
                body_json = json.loads(raw_body)
            except json.JSONDecodeError:
                body_json = {}
            api_code = body_json.get("code", resp.status)
            if resp.status == 200 and api_code == 200:
                print(f"Sent Bark alert ({resp.status}): {title}")
                return True
            log_error(f"Bark API rejected alert (HTTP {resp.status}, code={api_code}): {raw_body}")
            return False
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", errors="replace")
        log_error(f"Failed to send Bark alert (HTTP {e.code}): {err_body}")
        return False
    except Exception as e:
        log_error(f"Failed to send Bark alert: {e}")
        return False


def load_state() -> dict[str, Any]:
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return {
                    "banner_active": bool(data.get("banner_active", False)),
                    "banner_signature": data.get("banner_signature"),
                    "catalog": data.get("catalog", {}) if isinstance(data.get("catalog"), dict) else {},
                }
        except Exception as e:
            log_error(f"Failed to load {STATE_FILE}, starting fresh: {e}")
    return {"banner_active": False, "banner_signature": None, "catalog": {}}


def save_state(state: dict[str, Any]) -> None:
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, sort_keys=True)
        f.write("\n")


def extract_prices(raw: str) -> list[float]:
    """Extracts all dollar prices like $1,919.95 or $839.95 from a price snippet."""
    if not isinstance(raw, str):
        return []
    matches = re.findall(r"\$\s*([0-9]{1,3}(?:,[0-9]{3})+(?:\.[0-9]{2})?|[0-9]+(?:\.[0-9]{2})?)", raw)
    prices: list[float] = []
    for m in matches:
        try:
            val = float(m.replace(",", ""))
            if val > 0:
                prices.append(val)
        except ValueError:
            continue
    return prices


def format_price(value: float) -> str:
    return f"${value:,.0f}" if abs(value - round(value)) < 0.005 else f"${value:,.2f}"


def check_page_health(url: str, status: Optional[int], title: str, body_lower: str) -> Optional[str]:
    if status is None:
        return f"No HTTP response received for {url}"
    if status == 404:
        return f"HTTP 404 Not Found for {url} (title={title!r})"
    if status in (403, 429, 500, 502, 503):
        return f"HTTP {status} possible anti-bot/server error for {url} (title={title!r})"
    if status >= 400:
        return f"HTTP {status} error for {url} (title={title!r})"
    for marker in BOT_BLOCK_MARKERS:
        if marker in body_lower or marker in title.lower():
            return f"Anti-bot/WAF block detected ({marker!r}) on {url} (title={title!r})"
    for marker in NOT_FOUND_MARKERS:
        if marker in body_lower:
            return f"Soft 404 detected ({marker!r}) on {url} (title={title!r})"
    if len(body_lower.strip()) < 100:
        return f"Empty/minimal page body ({len(body_lower.strip())} chars) for {url} (title={title!r})"
    return None


def goto_with_retry(page: Page, url: str, attempts: int = 2) -> Optional[int]:
    last_exc: Optional[Exception] = None
    for attempt in range(1, attempts + 1):
        try:
            response = page.goto(url, timeout=35000, wait_until="domcontentloaded")
            return response.status if response else None
        except PlaywrightTimeoutError as e:
            last_exc = e
            print(f"Navigation timeout on {url} (attempt {attempt}/{attempts}): {e}")
    if last_exc:
        raise last_exc
    return None


def canonical_buy_url(href: str) -> str:
    full = urllib.parse.urljoin("https://www.nikonusa.com", href.split("#")[0].split("?")[0])
    if full.endswith("/overview"):
        full = full[: -len("/overview")]
    return full


def extract_sku_from_url(url: str) -> str:
    clean = url.rstrip("/")
    return clean.rsplit("/", 1)[-1]


def is_excluded_optic(name: str, url: str) -> bool:
    haystack = f"{name} {url}".lower()
    return any(term in haystack for term in EXCLUDED_OPTICS_TERMS)


def detect_sale_banner(promo_messages: list[str], body_text: str) -> Optional[str]:
    """Checks all promo banner slides and page body for refurbished sale announcements."""
    # Check promo banner messages first (cleanest signal)
    for msg in promo_messages:
        msg_lower = msg.lower()
        for pattern in SALE_BANNER_PATTERNS:
            if re.search(pattern, msg_lower):
                return msg.strip()

    # Also check visible body text in case Nikon puts the sale in a hero banner
    body_lower = body_text.lower()
    for pattern in SALE_BANNER_PATTERNS:
        m = re.search(pattern, body_lower)
        if m:
            return m.group(0).strip()
    return None


def fetch_catalog_page(page: Page, offset: int) -> tuple[bool, list[str], str, list[dict[str, Any]]]:
    url = REFURB_CATALOG_BASE.format(offset=offset)
    print(f"Checking refurbished catalog: {url}")
    status = goto_with_retry(page, url)
    try:
        page.wait_for_selector('[class*="ProductTile_container"]', timeout=12000)
    except PlaywrightTimeoutError:
        pass
    page.wait_for_timeout(1500)

    title = page.title()
    body_text = page.inner_text("body")
    body_lower = body_text.lower()

    health_error = check_page_health(url, status, title, body_lower)
    if health_error:
        log_error(health_error)
        return False, [], "", []

    promo_messages = page.eval_on_selector_all(
        '[data-testid="promo-message"]',
        "els => els.map(e => (e.textContent || '').trim()).filter(Boolean)",
    )

    raw_tiles = page.eval_on_selector_all(
        '[class*="ProductTile_container"]',
        """tiles => tiles.map(tile => {
            const link = tile.querySelector('a[href*="/p/"]');
            const nameEl = tile.querySelector('[class*="ProductTile_product-name"], [class*="ProductTile_title"]');
            const priceEl = tile.querySelector('[class*="ProductTile_price"]');
            return {
                name: nameEl ? nameEl.textContent.trim() : '',
                href: link ? link.getAttribute('href') : '',
                price_text: priceEl ? priceEl.innerText.trim() : '',
                tile_text: (tile.innerText || '').trim(),
            };
        }).filter(item => item.href)""",
    )

    products: list[dict[str, Any]] = []
    for tile in raw_tiles:
        buy_url = canonical_buy_url(tile["href"])
        sku = extract_sku_from_url(buy_url)
        price_vals = extract_prices(tile["price_text"])
        if not price_vals:
            continue
        current_price = min(price_vals)
        compare_at = max(price_vals) if len(price_vals) >= 2 and max(price_vals) > current_price else None

        tile_lower = tile["tile_text"].lower()
        has_sale_badge = bool(
            compare_at
            or re.search(r"save\s+\$[0-9,]+|instant\s+savings|\d+%\s*off|on\s+sale", tile_lower)
        )

        products.append(
            {
                "sku": sku,
                "name": tile["name"] or sku,
                "url": buy_url,
                "price": current_price,
                "compare_at": compare_at,
                "has_sale_badge": has_sale_badge,
            }
        )

    return True, promo_messages, body_text, products


def check_nikon(dry_run: bool = False, test_alert: bool = False) -> int:
    state = load_state()
    catalog_state: dict[str, Any] = state["catalog"]
    is_initial_seed = len(catalog_state) == 0
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    errors: list[str] = []

    print(
        f"Loaded state: banner_active={state.get('banner_active')}, "
        f"tracked_skus={len(catalog_state)}"
    )

    launch_kwargs: dict[str, Any] = {
        "headless": True,
        "args": [
            "--disable-blink-features=AutomationControlled",
            "--no-sandbox",
        ],
    }
    custom_exec = os.environ.get("PLAYWRIGHT_EXECUTABLE_PATH", "").strip()
    if custom_exec:
        launch_kwargs["executable_path"] = custom_exec

    all_products_by_sku: dict[str, dict[str, Any]] = {}
    promo_messages: list[str] = []
    first_body_text = ""

    with sync_playwright() as p:
        browser = p.chromium.launch(**launch_kwargs)
        context = browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
            viewport={"width": 1440, "height": 900},
            locale="en-US",
            extra_http_headers={"Accept-Language": "en-US,en;q=0.9"},
        )
        context.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', { get: () => undefined });"
        )
        page = context.new_page()

        try:
            ok, promo_messages, first_body_text, page_products = fetch_catalog_page(page, offset=0)
            if not ok:
                browser.close()
                return 1
            for prod in page_products:
                all_products_by_sku[prod["sku"]] = prod

            # Paginate if catalog ever exceeds 100 items during a large restock
            if len(page_products) >= 100:
                ok2, _, _, page2_products = fetch_catalog_page(page, offset=100)
                if ok2:
                    for prod in page2_products:
                        all_products_by_sku[prod["sku"]] = prod
        except Exception as e:
            log_error(f"Exception checking Nikon refurbished catalog: {e}")
            browser.close()
            return 1

        browser.close()

    print(f"Promo banner messages: {promo_messages}")
    print(f"Total catalog tiles parsed: {len(all_products_by_sku)}")
    if not all_products_by_sku:
        log_error("Refurbished catalog returned 0 priced product tiles; possible DOM selector drift.")
        return 1

    # Filter out binoculars / rangefinders / fieldscopes
    camera_lens_products = [
        prod for prod in all_products_by_sku.values() if not is_excluded_optic(prod["name"], prod["url"])
    ]
    print(f"Cameras & lenses tracked: {len(camera_lens_products)}")

    if test_alert:
        sample = ", ".join(f"{p['name']} ({format_price(p['price'])})" for p in camera_lens_products[:3])
        sent = send_push_alert(
            title=f"[TEST] Nikon Refurb Monitor Active ({len(camera_lens_products)} items)",
            message=f"Watching all Nikon refurb cameras & lenses for sales/price drops. Sample: {sample}",
            target_url=REFURB_MAIN_URL,
            dry_run=dry_run,
        )
        return 0 if sent else 1

    # 1. Check storewide promo / refurbished sale banner
    matched_sale_banner = detect_sale_banner(promo_messages, first_body_text)
    print(f"Matched sale banner: {matched_sale_banner}")

    if matched_sale_banner:
        banner_sig = matched_sale_banner.lower()
        if not state.get("banner_active") or state.get("banner_signature") != banner_sig:
            sent = send_push_alert(
                title="NIKON REFURB SALE LIVE!",
                message=f"Promo detected on Nikon USA Refurbished: '{matched_sale_banner}'. Tap to browse deals!",
                target_url=REFURB_MAIN_URL,
                dry_run=dry_run,
            )
            if sent:
                state["banner_active"] = True
                state["banner_signature"] = banner_sig
            else:
                errors.append("Failed to deliver promo banner Bark alert.")
    else:
        state["banner_active"] = False
        state["banner_signature"] = None

    # 2. Detect price drops or explicit sale badges across ALL refurbished cameras & lenses
    sale_hits: list[dict[str, Any]] = []

    for prod in camera_lens_products:
        sku = prod["sku"]
        name = prod["name"]
        price = prod["price"]
        compare_at = prod["compare_at"]
        has_sale_badge = prod["has_sale_badge"]
        url = prod["url"]

        prev = catalog_state.get(sku)
        prev_price = prev.get("price") if isinstance(prev, dict) else None
        prev_alerted_price = prev.get("alerted_sale_price") if isinstance(prev, dict) else None

        dropped_from_baseline = False
        drop_amt = 0.0
        drop_pct = 0.0
        if isinstance(prev_price, (int, float)) and price < prev_price:
            drop_amt = prev_price - price
            drop_pct = (drop_amt / prev_price) * 100.0
            if drop_amt >= MIN_DROP_DOLLARS and drop_pct >= MIN_DROP_PERCENT:
                dropped_from_baseline = True

        # Check explicit on-sale badge / strikethrough price (works even for brand-new restocks)
        new_badge_sale = has_sale_badge and (
            prev_alerted_price is None or price < prev_alerted_price - 0.005
        )
        new_price_drop = dropped_from_baseline and (
            prev_alerted_price is None or price < prev_alerted_price - 0.005
        )

        if new_price_drop or new_badge_sale:
            ref_price = compare_at if (compare_at and compare_at > price) else prev_price
            ref_pct = round(((ref_price - price) / ref_price) * 100) if (ref_price and ref_price > price) else None
            sale_hits.append(
                {
                    "sku": sku,
                    "name": name,
                    "url": url,
                    "price": price,
                    "ref_price": ref_price,
                    "ref_pct": ref_pct,
                    "reason": "price_drop" if new_price_drop else "sale_badge",
                }
            )

        # Update catalog entry (keep highest non-sale baseline? No, track latest seen price;
        # clear alerted_sale_price if price rises back up so future drops alert again)
        next_alerted_price = prev_alerted_price
        if isinstance(prev_alerted_price, (int, float)) and price > prev_alerted_price + 0.005:
            next_alerted_price = None

        catalog_state[sku] = {
            "name": name,
            "price": price,
            "compare_at": compare_at,
            "url": url,
            "alerted_sale_price": next_alerted_price,
            "last_seen_at": now_iso,
        }

    if is_initial_seed:
        print(f"Initial catalog baseline seeded with {len(camera_lens_products)} cameras & lenses.")

    if sale_hits:
        # Sort biggest % or $ savings first
        sale_hits.sort(
            key=lambda x: ((x["ref_pct"] or 0), ((x["ref_price"] or x["price"]) - x["price"])),
            reverse=True,
        )
        if len(sale_hits) == 1:
            hit = sale_hits[0]
            pct_str = f" (-{hit['ref_pct']}%)" if hit["ref_pct"] else ""
            was_str = f" (was {format_price(hit['ref_price'])})" if hit["ref_price"] else ""
            alert_title = f"NIKON REFURB DROP: {format_price(hit['price'])}{pct_str}"
            alert_body = f"{hit['name']} dropped to {format_price(hit['price'])}{was_str}. Tap to view!"
            target_url = hit["url"]
        else:
            lines = []
            for hit in sale_hits[:5]:
                pct_str = f" (-{hit['ref_pct']}%)" if hit["ref_pct"] else ""
                was_str = f" from {format_price(hit['ref_price'])}" if hit["ref_price"] else ""
                lines.append(f"• {hit['name']}: {format_price(hit['price'])}{was_str}{pct_str}")
            if len(sale_hits) > 5:
                lines.append(f"+ {len(sale_hits) - 5} more on sale")
            alert_title = f"NIKON REFURB SALE: {len(sale_hits)} price drops!"
            alert_body = "\n".join(lines)
            target_url = REFURB_MAIN_URL

        sent = send_push_alert(
            title=alert_title,
            message=alert_body,
            target_url=target_url,
            dry_run=dry_run,
        )
        if sent:
            for hit in sale_hits:
                catalog_state[hit["sku"]]["alerted_sale_price"] = hit["price"]
        else:
            errors.append("Failed to deliver catalog price-drop Bark alert.")
    else:
        print("No new Nikon refurbished price drops or sale badges detected.")

    if dry_run:
        print(f"[DRY RUN] Would save state with {len(catalog_state)} tracked SKUs.")
    else:
        save_state(state)
        print(f"Saved state with {len(catalog_state)} tracked SKUs.")

    if errors:
        log_error(f"Run completed with {len(errors)} error(s): " + " | ".join(errors))
        return 1
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Nikon USA Refurbished catalog-wide sale sniper")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Check live catalog without sending Bark notifications or writing state.json",
    )
    parser.add_argument(
        "--test-alert",
        action="store_true",
        help="Send a test Bark notification without changing state.json",
    )
    args = parser.parse_args()
    dry_run = args.dry_run or os.environ.get("DRY_RUN", "").lower() in ("1", "true", "yes")
    test_alert = args.test_alert or os.environ.get("TEST_ALERT", "").lower() in ("1", "true", "yes")
    return check_nikon(dry_run=dry_run, test_alert=test_alert)


if __name__ == "__main__":
    sys.exit(main())
