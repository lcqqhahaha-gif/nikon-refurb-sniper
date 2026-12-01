import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Optional
from playwright.sync_api import Page, TimeoutError as PlaywrightTimeoutError, sync_playwright

# ================= CONFIGURATION =================
BARK_KEY = os.environ.get("BARK_KEY", "").strip()
REFURB_MAIN_URL = "https://www.nikonusa.com/refurbished-cameras"
REFURB_CATALOG_URL = "https://www.nikonusa.com/refurbished-cameras?limit=100&offset=0"
STATE_FILE = "state.json"

WATCHLIST = [
    {
        "name": "NIKKOR Z 70-200mm f/2.8 VR S (Refurb)",
        "url": "https://www.nikonusa.com/p/nikkor-z-70-200mm-f28-vr-s-refurbished/20091B",
        "match_keywords": ["nikkor z 70-200mm", "2.8"],
        "max_price": 1950.00,
    },
    {
        "name": "NIKKOR Z MC 105mm f/2.8 VR S (Refurb)",
        "url": "https://www.nikonusa.com/p/nikkor-z-mc-105mm-f28-vr-s-refurbished/20100Q",
        "match_keywords": ["nikkor z mc 105mm", "2.8"],
        "max_price": 780.00,
    },
]

SALE_KEYWORDS = [
    "extra 10%",
    "additional 10%",
    "save an extra",
    "10% off refurbished",
    "discount applied in cart",
]

BOT_BLOCK_MARKERS = [
    "access denied",
    "you don't have permission to access",
    "attention required! | cloudflare",
    "verify you are human",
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
            "User-Agent": "NikonSniper/2.0",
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


def normalize_item_state(raw_value: Any) -> dict[str, Any]:
    """Normalizes legacy boolean state entries into structured item state dicts."""
    if isinstance(raw_value, dict):
        return {
            "in_stock": bool(raw_value.get("in_stock", False)),
            "price": raw_value.get("price"),
            "sku": raw_value.get("sku"),
            "url": raw_value.get("url"),
            "alerted": bool(raw_value.get("alerted", False)),
            "last_alerted_price": raw_value.get("last_alerted_price"),
        }
    return {
        "in_stock": bool(raw_value),
        "price": None,
        "sku": None,
        "url": None,
        "alerted": bool(raw_value),
        "last_alerted_price": None,
    }


def load_state() -> dict[str, Any]:
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            raw_items = data.get("items", {})
            return {
                "banner_active": bool(data.get("banner_active", False)),
                "items": {k: normalize_item_state(v) for k, v in raw_items.items()},
            }
        except Exception as e:
            log_error(f"Failed to load {STATE_FILE}, starting fresh: {e}")
    return {"banner_active": False, "items": {}}


def save_state(state: dict[str, Any]) -> None:
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, sort_keys=True)
        f.write("\n")


def parse_price_value(raw: Any) -> Optional[float]:
    """Parses a numeric or formatted dollar price like '$1,919.95' or 1919.95."""
    if isinstance(raw, (int, float)):
        return float(raw) if raw > 0 else None
    if not isinstance(raw, str):
        return None
    match = re.search(r"\$?\s*([0-9]{1,3}(?:,[0-9]{3})*(?:\.[0-9]{2})|[0-9]+(?:\.[0-9]{2})?)", raw)
    if not match:
        return None
    try:
        value = float(match.group(1).replace(",", ""))
        return value if value > 0 else None
    except ValueError:
        return None


def check_page_health(url: str, status: Optional[int], title: str, body_lower: str) -> Optional[str]:
    """Returns an error string if the page failed HTTP status, 404'd, or hit an anti-bot block."""
    if status is None:
        return f"No HTTP response received for {url}"
    if status == 404:
        return f"HTTP 404 Not Found for {url} (title={title!r})"
    if status in (403, 429, 503):
        return f"HTTP {status} possible anti-bot/rate-limit block for {url} (title={title!r})"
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
    """Navigates to URL with one retry on timeout and returns the HTTP status code."""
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
    """Converts a relative or /overview product link into a direct buy page URL."""
    full = urllib.parse.urljoin("https://www.nikonusa.com", href.split("#")[0].split("?")[0])
    if full.endswith("/overview"):
        full = full[: -len("/overview")]
    return full


def inspect_refurb_catalog(page: Page) -> tuple[bool, Optional[str], list[dict[str, Any]]]:
    """
    Loads the Nikon USA Refurbished catalog page.
    Returns (ok, matched_sale_keyword, catalog_products).
    """
    print(f"Checking refurbished catalog: {REFURB_CATALOG_URL}")
    status = goto_with_retry(page, REFURB_CATALOG_URL)
    try:
        page.wait_for_selector('[class*="ProductTile_container"]', timeout=12000)
    except PlaywrightTimeoutError:
        pass
    page.wait_for_timeout(1500)

    title = page.title()
    body_text = page.inner_text("body")
    body_lower = body_text.lower()

    health_error = check_page_health(REFURB_CATALOG_URL, status, title, body_lower)
    if health_error:
        log_error(health_error)
        return False, None, []

    # Collect ALL promo banner carousel messages (including inactive slides hidden from inner_text)
    promo_messages = page.eval_on_selector_all(
        '[data-testid="promo-message"]',
        "els => els.map(e => (e.textContent || '').trim()).filter(Boolean)",
    )
    print(f"Promo banner messages: {promo_messages}")

    combined_promo_text = ("\n".join(promo_messages) + "\n" + body_text).lower()
    matched_keyword = next((kw for kw in SALE_KEYWORDS if kw in combined_promo_text), None)
    print(f"Matched sale keyword on refurb page: {matched_keyword}")

    catalog_products = page.eval_on_selector_all(
        '[class*="ProductTile_container"]',
        """tiles => tiles.map(tile => {
            const link = tile.querySelector('a[href*="/p/"]');
            const nameEl = tile.querySelector('[class*="ProductTile_product-name"], [class*="ProductTile_title"]');
            const priceEl = tile.querySelector('[class*="ProductTile_price"]');
            return {
                name: nameEl ? nameEl.textContent.trim() : '',
                href: link ? link.getAttribute('href') : '',
                price_text: priceEl ? priceEl.textContent.trim() : '',
            };
        }).filter(item => item.href)""",
    )
    for prod in catalog_products:
        prod["url"] = canonical_buy_url(prod["href"])
        prod["price"] = parse_price_value(prod["price_text"])

    print(f"Catalog tiles loaded: {len(catalog_products)}")
    if not catalog_products:
        log_error(
            f"Refurbished catalog returned 0 product tiles (HTTP {status}, title={title!r}); "
            "possible DOM selector drift or blocked content."
        )
        return False, matched_keyword, []

    return True, matched_keyword, catalog_products


def discover_catalog_match(item: dict[str, Any], catalog_products: list[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """Finds a matching live listing on /refurbished-cameras in case Nikon rotates refurb SKU suffixes."""
    keywords = [kw.lower() for kw in item.get("match_keywords", [])]
    if not keywords:
        return None
    for prod in catalog_products:
        haystack = f"{prod.get('name', '')} {prod.get('url', '')}".lower()
        if all(kw in haystack for kw in keywords):
            return prod
    return None


def extract_product_json_ld(page: Page) -> Optional[dict[str, Any]]:
    """Extracts the schema.org Product JSON-LD object from the product page."""
    raw_scripts = page.eval_on_selector_all(
        'script[type="application/ld+json"]',
        "els => els.map(e => e.textContent || '')",
    )
    for raw in raw_scripts:
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            continue
        candidates = parsed if isinstance(parsed, list) else [parsed]
        for obj in candidates:
            if isinstance(obj, dict) and obj.get("@type") == "Product":
                return obj
    return None


def inspect_product_page(page: Page, target_url: str) -> dict[str, Any]:
    """
    Loads a Nikon USA refurbished product page and extracts verified price, stock status, and SKU.
    Combines schema.org JSON-LD with live hydrated DOM price/CTA button checks.
    """
    status = goto_with_retry(page, target_url)
    try:
        page.wait_for_selector(
            '[class*="AddToCart_add-to-cart"] button, [data-testid="brow-product-price"]',
            timeout=12000,
        )
    except PlaywrightTimeoutError:
        pass
    page.wait_for_timeout(1500)

    title = page.title()
    body_text = page.inner_text("body")
    body_lower = body_text.lower()

    health_error = check_page_health(target_url, status, title, body_lower)
    if health_error:
        return {"ok": False, "error": health_error}

    # 1. Extract structured JSON-LD Product data
    json_ld = extract_product_json_ld(page)
    ld_price: Optional[float] = None
    ld_in_stock: Optional[bool] = None
    sku: Optional[str] = None
    if json_ld:
        sku = json_ld.get("sku")
        offers = json_ld.get("offers")
        if isinstance(offers, list) and offers:
            offers = offers[0]
        if isinstance(offers, dict):
            ld_price = parse_price_value(offers.get("price"))
            avail = str(offers.get("availability", "")).lower()
            if "instock" in avail:
                ld_in_stock = True
            elif "outofstock" in avail or "soldout" in avail or "discontinued" in avail:
                ld_in_stock = False

    # 2. Extract live hydrated DOM signals (CTA button, price, SKU)
    dom_info = page.evaluate(
        """() => {
            const btn = document.querySelector('[class*="AddToCart_add-to-cart"] button');
            const priceEl =
                document.querySelector('[class*="ProductInformation_price"]') ||
                document.querySelector('[data-testid="brow-product-price"]');
            const skuEl = document.querySelector('[data-testid="product-number"]');
            return {
                cta_text: btn ? btn.textContent.trim() : null,
                cta_disabled: btn ? Boolean(btn.disabled) : null,
                price_text: priceEl ? priceEl.textContent.trim() : null,
                sku_text: skuEl ? skuEl.textContent.trim() : null,
            };
        }"""
    )

    dom_price = parse_price_value(dom_info.get("price_text"))
    cta_text = (dom_info.get("cta_text") or "").lower()
    cta_disabled = dom_info.get("cta_disabled")

    dom_in_stock: Optional[bool] = None
    if cta_text:
        if "add to cart" in cta_text and not cta_disabled:
            dom_in_stock = True
        elif "out of stock" in cta_text or "notify" in cta_text or cta_disabled:
            dom_in_stock = False

    if not sku and dom_info.get("sku_text"):
        sku_match = re.search(r"Product\s+([A-Za-z0-9-]+)", dom_info["sku_text"])
        if sku_match:
            sku = sku_match.group(1)

    # Prefer live DOM CTA over SSR JSON-LD if they ever disagree (SSR can be briefly cached)
    if dom_in_stock is not None and ld_in_stock is not None and dom_in_stock != ld_in_stock:
        print(
            f"  [WARN] Stock mismatch on {target_url}: DOM CTA={dom_in_stock} "
            f"({dom_info.get('cta_text')!r}, disabled={cta_disabled}) vs JSON-LD={ld_in_stock}. "
            "Trusting live DOM CTA."
        )

    in_stock = dom_in_stock if dom_in_stock is not None else ld_in_stock
    current_price = dom_price if dom_price is not None else ld_price

    if in_stock is None or current_price is None:
        return {
            "ok": False,
            "error": (
                f"Failed to parse product data on {target_url} "
                f"(price={current_price}, in_stock={in_stock}, "
                f"dom_info={dom_info}, has_json_ld={json_ld is not None})"
            ),
        }

    return {
        "ok": True,
        "url": page.url,
        "sku": sku,
        "price": current_price,
        "in_stock": in_stock,
        "cta_text": dom_info.get("cta_text"),
    }


def check_nikon(dry_run: bool = False) -> int:
    state = load_state()
    print(f"Loaded initial state: {json.dumps(state)}")

    errors: list[str] = []
    catalog_products: list[dict[str, Any]] = []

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

        # 1. Check Main Refurbished Catalog & Promo Banner
        try:
            catalog_ok, matched_keyword, catalog_products = inspect_refurb_catalog(page)
            if not catalog_ok:
                errors.append("Failed to load Nikon USA refurbished catalog cleanly.")
            else:
                if matched_keyword and not state.get("banner_active"):
                    sent = send_push_alert(
                        title="NIKON 10% REFURB SALE LIVE!",
                        message=(
                            f"Detected '{matched_keyword}' on Nikon USA Refurbished page. "
                            "Tap to open!"
                        ),
                        target_url=REFURB_MAIN_URL,
                        dry_run=dry_run,
                    )
                    if sent:
                        state["banner_active"] = True
                    else:
                        errors.append("Failed to deliver promo banner Bark alert.")
                elif not matched_keyword:
                    state["banner_active"] = False
        except Exception as e:
            msg = f"Exception checking refurbished catalog: {e}"
            log_error(msg)
            errors.append(msg)

        # 2. Check Specific Watchlist Items for Stock + Price Drop
        for item in WATCHLIST:
            item_key = item["name"]
            prev_state = normalize_item_state(state["items"].get(item_key, False))
            target_url = item["url"]

            # Dynamic SKU discovery: if the lens appears on /refurbished-cameras under a newer SKU, follow it
            catalog_match = discover_catalog_match(item, catalog_products)
            if catalog_match and catalog_match["url"] != target_url:
                print(
                    f"Discovered updated catalog URL for {item_key}: "
                    f"{catalog_match['url']} (configured: {target_url})"
                )
                target_url = catalog_match["url"]

            try:
                print(f"Checking item: {item_key} -> {target_url}")
                result = inspect_product_page(page, target_url)
                if not result["ok"]:
                    log_error(f"{item_key}: {result['error']}")
                    errors.append(f"{item_key}: {result['error']}")
                    continue

                in_stock = result["in_stock"]
                current_price = result["price"]
                sku = result["sku"]
                resolved_url = result["url"]
                print(
                    f" -> SKU: {sku}, In stock: {in_stock} (CTA: {result.get('cta_text')!r}), "
                    f"Current price: ${current_price:.2f} (Target <= ${item['max_price']:.2f})"
                )

                new_item_state = {
                    "in_stock": in_stock,
                    "price": current_price,
                    "sku": sku,
                    "url": resolved_url,
                    "alerted": prev_state["alerted"],
                    "last_alerted_price": prev_state["last_alerted_price"],
                }

                if in_stock and current_price <= item["max_price"]:
                    prev_alerted = prev_state["alerted"]
                    last_alerted_price = prev_state["last_alerted_price"]
                    is_price_drop = (
                        prev_alerted
                        and last_alerted_price is not None
                        and current_price < last_alerted_price - 0.005
                    )

                    if not prev_alerted or is_price_drop:
                        if is_price_drop:
                            alert_title = f"PRICE DROP: ${current_price:.2f}"
                            alert_body = (
                                f"{item_key} dropped from ${last_alerted_price:.2f} to "
                                f"${current_price:.2f} (Target <= ${item['max_price']:.2f})!"
                            )
                        else:
                            alert_title = f"IN STOCK: ${current_price:.2f}"
                            alert_body = (
                                f"{item_key} is in stock at ${current_price:.2f} "
                                f"(Target <= ${item['max_price']:.2f})!"
                            )

                        sent = send_push_alert(
                            title=alert_title,
                            message=alert_body,
                            target_url=resolved_url,
                            dry_run=dry_run,
                        )
                        if sent:
                            new_item_state["alerted"] = True
                            new_item_state["last_alerted_price"] = current_price
                        else:
                            errors.append(f"Failed to deliver Bark alert for {item_key}.")
                else:
                    new_item_state["alerted"] = False
                    new_item_state["last_alerted_price"] = None

                state["items"][item_key] = new_item_state

            except Exception as e:
                msg = f"Exception checking {item_key}: {e}"
                log_error(msg)
                errors.append(msg)

        browser.close()

    if dry_run:
        print(f"[DRY RUN] Would save final state: {json.dumps(state)}")
    else:
        save_state(state)
        print(f"Saved final state: {json.dumps(state)}")

    if errors:
        log_error(f"Run completed with {len(errors)} error(s): " + " | ".join(errors))
        return 1
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Nikon USA Refurbished inventory & price sniper")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Check live pages and print alerts without sending Bark notifications or writing state.json",
    )
    args = parser.parse_args()
    dry_run = args.dry_run or os.environ.get("DRY_RUN", "").lower() in ("1", "true", "yes")
    return check_nikon(dry_run=dry_run)


if __name__ == "__main__":
    sys.exit(main())
