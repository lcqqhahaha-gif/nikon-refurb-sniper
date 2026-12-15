import argparse
import gzip
import html
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Any, Optional

# ================= CONFIGURATION =================
BARK_KEY = os.environ.get("BARK_KEY", "").strip()
GREENTOE_NOW_URL = "https://www.greentoe.com/now"
STATE_FILE = "greentoe_state.json"

# Excluded keywords across breadcrumbs, image CDN path, and product title
EXCLUDED_TERMS = [
    # Non-photography departments
    "home_theater",
    "home theater",
    "headphones",
    "earbuds",
    "soundbar",
    "speaker",
    "turntable",
    "television",
    "oled tv",
    "qled tv",
    "mini-led tv",
    "4k tv",
    "8k tv",
    "smart tv",
    "projector",
    "av receiver",
    "appliance",
    "breadmaker",
    "coffee",
    "espresso",
    "vacuum",
    "watch",
    "dj ",
    "musical instrument",
    "synthesizer",
    "keyboard",
    "guitar",
    # Excluded photo-adjacent categories (user wants cameras & lenses only)
    "action camera",
    "action cam",
    "actioncameras",
    "gopro",
    "osmo action",
    "osmo pocket",
    "insta360",
    "360 camera",
    "drone",
    "quadcopter",
    "mavic",
    "tripod",
    "monopod",
    "gimbal",
    "stabilizer",
    "speedlight",
    "strobe",
    "monolight",
    "led light",
    "softbox",
    "camera bag",
    "backpack",
    "carrying case",
    "camera strap",
    "battery",
    "charger",
    "memory card",
    "sd card",
    "cfexpress",
    "microsd",
    "nd filter",
    "uv filter",
    "polarizing filter",
    "photo printer",
    "scanner",
    "binocular",
    "telescope",
    "spotting scope",
    "webcam",
    "security camera",
    "trail camera",
    "dash cam",
    "instant camera",
    "instax",
    "polaroid",
    "camcorder",
    "microphone",
]

# Positive breadcrumb / CDN path signals for cameras & lenses
CAMERA_LENS_CATEGORY_TERMS = [
    "mirrorless",
    "dslr",
    "slr",
    "lenses",
    "camera_lenses",
    "camera lenses",
    "interchangeable",
    "digital cameras",
    "digital_cameras",
    "compact cameras",
    "point & shoot",
    "point and shoot",
    "medium format",
    "rangefinder",
    "cinema cameras",
    "cameras",
]

BOT_BLOCK_MARKERS = [
    "access denied",
    "you don't have permission to access",
    "attention required! | cloudflare",
    "verify you are human",
    "worker threw exception",
    "pardon our interruption",
]

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Accept-Encoding": "gzip",
}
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
        "group": "greentoe",
        "sound": "calypso",
        "icon": "https://www.greentoe.com/favicon.ico",
    }

    req = urllib.request.Request(
        endpoint,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": "GreentoeSniper/1.0",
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
            if isinstance(data, dict) and isinstance(data.get("seen_deals"), dict):
                return data
        except Exception as e:
            log_error(f"Failed to load {STATE_FILE}, starting fresh: {e}")
    return {"seen_deals": {}}


def save_state(state: dict[str, Any]) -> None:
    # Keep state compact: retain up to 150 most recent deals
    seen = state.get("seen_deals", {})
    if len(seen) > 150:
        sorted_items = sorted(
            seen.items(),
            key=lambda kv: kv[1].get("last_seen_at") or kv[1].get("alerted_at") or "",
            reverse=True,
        )[:150]
        state["seen_deals"] = dict(sorted_items)
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, sort_keys=True)
        f.write("\n")


def parse_float(raw: Any) -> Optional[float]:
    if isinstance(raw, (int, float)):
        return float(raw) if raw > 0 else None
    if not isinstance(raw, str):
        return None
    match = re.search(r"\$?\s*([0-9]{1,3}(?:,[0-9]{3})+(?:\.[0-9]+)?|[0-9]+(?:\.[0-9]+)?)", raw)
    if not match:
        return None
    try:
        val = float(match.group(1).replace(",", ""))
        return val if val > 0 else None
    except ValueError:
        return None


def parse_iso_utc(raw: Optional[str]) -> Optional[datetime]:
    if not raw or not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    cleaned = re.sub(r"\+0000$", "+00:00", cleaned)
    try:
        dt = datetime.fromisoformat(cleaned)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def fetch_html(url: str, attempts: int = 2) -> tuple[Optional[int], str, Optional[str]]:
    """Fetches a URL with browser-like headers and gzip support. Returns (status, body, error)."""
    last_error: Optional[str] = None
    for attempt in range(1, attempts + 1):
        req = urllib.request.Request(url, headers=DEFAULT_HEADERS, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=25) as resp:
                status = resp.status
                raw = resp.read()
                if resp.headers.get("Content-Encoding", "").lower() == "gzip" or raw[:2] == b"\x1f\x8b":
                    raw = gzip.decompress(raw)
                body = raw.decode("utf-8", errors="replace")
                body_lower = body.lower()
                for marker in BOT_BLOCK_MARKERS:
                    if marker in body_lower:
                        return status, body, f"Blocked/error page detected ({marker!r}) on {url}"
                if len(body.strip()) < 500:
                    return status, body, f"Unexpectedly small HTML response ({len(body)} bytes) on {url}"
                return status, body, None
        except urllib.error.HTTPError as e:
            last_error = f"HTTP {e.code} fetching {url}"
            if e.code in (403, 404, 429) and attempt == attempts:
                return e.code, "", last_error
        except Exception as e:
            last_error = f"Exception fetching {url} (attempt {attempt}/{attempts}): {e}"
    return None, "", last_error


def extract_json_object_at(text: str, start_brace_idx: int) -> Optional[dict[str, Any]]:
    """Extracts a balanced JSON object starting at text[start_brace_idx] == '{'."""
    if start_brace_idx < 0 or start_brace_idx >= len(text) or text[start_brace_idx] != "{":
        return None
    depth = 0
    in_string = False
    escaped = False
    for idx in range(start_brace_idx, len(text)):
        ch = text[idx]
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
        else:
            if ch == '"':
                in_string = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    try:
                        obj = json.loads(text[start_brace_idx : idx + 1])
                        return obj if isinstance(obj, dict) else None
                    except json.JSONDecodeError:
                        return None
    return None


def extract_deals_from_rsc(page_html: str) -> list[dict[str, Any]]:
    """Extracts active Greentoe Now deals from Next.js App Router RSC payload chunks."""
    chunks: list[str] = []
    for m in re.finditer(r'self\.__next_f\.push\(\[1,"(.*?)"\]\)</script>', page_html, re.S):
        try:
            chunks.append(json.loads('"' + m.group(1) + '"'))
        except json.JSONDecodeError:
            continue

    combined = "\n".join(chunks)

    # Extract authoritative list of currently active gtNowIds
    active_ids: Optional[set[str]] = None
    ids_match = re.search(r'"gtNowIds"\s*:\s*(\[[^\]]*\])', combined)
    if ids_match:
        try:
            parsed_ids = json.loads(ids_match.group(1))
            if isinstance(parsed_ids, list):
                active_ids = {str(x) for x in parsed_ids if x}
        except json.JSONDecodeError:
            active_ids = None

    deals_by_id: dict[str, dict[str, Any]] = {}
    for m in re.finditer(r'"product"\s*:\s*\{', combined):
        brace_idx = m.end() - 1
        prod = extract_json_object_at(combined, brace_idx)
        if not prod or not prod.get("gt_now_id"):
            continue
        gt_now_id = str(prod["gt_now_id"])
        if active_ids is not None and gt_now_id not in active_ids:
            continue

        slug = (prod.get("URL_Friendly_Name__c") or "").strip()
        url = f"https://www.greentoe.com/product/{slug}" if slug else GREENTOE_NOW_URL
        price = parse_float(prod.get("price"))
        compare_at = parse_float(prod.get("amazon_price"))
        percent_sold_raw = prod.get("percent_sold")
        percent_sold = int(percent_sold_raw) if isinstance(percent_sold_raw, (int, float)) else None

        deals_by_id[gt_now_id] = {
            "gt_now_id": gt_now_id,
            "product_id": prod.get("Id"),
            "name": (prod.get("Long_Product_Name__c") or "").strip(),
            "model": (prod.get("Model_Name__c") or "").strip(),
            "slug": slug,
            "url": url,
            "price": price,
            "compare_at": compare_at,
            "percent_sold": percent_sold,
            "start_time": prod.get("gt_now_start"),
            "end_time": prod.get("time_remaining"),
            "image_url": (prod.get("Product_Image_Main_Page_Small__c") or "").strip(),
            "source": "rsc",
        }

    return list(deals_by_id.values())


def extract_deals_from_html_fallback(page_html: str) -> list[dict[str, Any]]:
    """Fallback HTML card parser in case Next.js RSC format changes."""
    card_starts = [
        m.start()
        for m in re.finditer(r'class="[^"]*GtNowProductCard[^"]*productCard[^"]*"', page_html)
    ]
    if not card_starts:
        return []

    deals: list[dict[str, Any]] = []
    for i, start in enumerate(card_starts):
        end = card_starts[i + 1] if i + 1 < len(card_starts) else min(len(page_html), start + 35000)
        chunk = page_html[start:end]

        name_match = re.search(
            r'class="[^"]*GtNowProductCard[^"]*productName[^"]*"[^>]*href="([^"]+)"[^>]*>(.*?)</a>',
            chunk,
            re.S,
        )
        if not name_match:
            continue
        href = html.unescape(name_match.group(1)).strip()
        name = html.unescape(re.sub(r"<[^>]+>", "", name_match.group(2))).strip()
        slug = href.rsplit("/product/", 1)[-1] if "/product/" in href else ""
        url = urllib.parse.urljoin("https://www.greentoe.com", href)

        price_match = re.search(r'class="[^"]*GtNowDealPrice[^"]*price[^"]*"[^>]*>(.*?)<', chunk, re.S)
        compare_match = re.search(r'class="[^"]*GtNowDealPrice[^"]*compareAt[^"]*"[^>]*>(.*?)<', chunk, re.S)
        img_match = re.search(r'<img[^>]*src="([^"]+)"[^>]*class="[^"]*mainImageImg[^"]*"', chunk)
        prog_match = re.search(r'<progress[^>]*value="([0-9]+)"', chunk)
        model_match = re.search(
            r'class="[^"]*GtNowProductCard[^"]*productModel[^"]*"[^>]*>(.*?)</a>', chunk, re.S
        )

        model = ""
        if model_match:
            model = html.unescape(re.sub(r"<[^>]+>", "", model_match.group(1)))
            model = re.sub(r"^Model:\s*", "", model, flags=re.I).strip()

        price = parse_float(price_match.group(1)) if price_match else None
        compare_at = parse_float(compare_match.group(1)) if compare_match else None
        percent_sold = int(prog_match.group(1)) if prog_match else None
        image_url = html.unescape(img_match.group(1)) if img_match else ""

        fallback_id = f"html:{slug or name}:{price}"
        deals.append(
            {
                "gt_now_id": fallback_id,
                "product_id": None,
                "name": name,
                "model": model,
                "slug": slug,
                "url": url,
                "price": price,
                "compare_at": compare_at,
                "percent_sold": percent_sold,
                "start_time": None,
                "end_time": None,
                "image_url": image_url,
                "source": "html_fallback",
            }
        )
    return deals


def extract_breadcrumbs_from_product_page(product_html: str) -> list[tuple[str, str]]:
    """Extracts (name, @id) pairs from schema.org BreadcrumbList JSON-LD on a Greentoe product page."""
    breadcrumbs: list[tuple[str, str]] = []
    for raw in re.findall(r'<script[^>]*type="application/ld\+json"[^>]*>(.*?)</script>', product_html, re.S):
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            continue
        candidates = parsed if isinstance(parsed, list) else [parsed]
        for obj in candidates:
            if isinstance(obj, dict) and obj.get("@type") == "BreadcrumbList":
                for elem in obj.get("itemListElement", []):
                    item = elem.get("item", {}) if isinstance(elem, dict) else {}
                    b_name = str(item.get("name", "")).strip()
                    b_id = str(item.get("@id", "")).strip()
                    if b_name or b_id:
                        breadcrumbs.append((b_name, b_id))
                if breadcrumbs:
                    return breadcrumbs
    return breadcrumbs


def classify_camera_or_lens(
    deal: dict[str, Any], breadcrumbs: list[tuple[str, str]]
) -> tuple[bool, str]:
    """
    Returns (is_match, reason) indicating whether the deal is strictly a camera or lens
    (excluding TVs, audio, appliances, GoPro/action cams, drones, and accessories).
    """
    name = deal.get("name", "")
    model = deal.get("model", "")
    image_url = deal.get("image_url", "")
    breadcrumb_names = [b[0] for b in breadcrumbs if b[0].lower() != "home"]
    breadcrumb_urls = [b[1] for b in breadcrumbs if b[0].lower() != "home"]

    combined_exclusion_text = " ".join(
        [name, model, image_url] + breadcrumb_names + breadcrumb_urls
    ).lower()

    for term in EXCLUDED_TERMS:
        if term in combined_exclusion_text:
            return False, f"excluded term {term!r}"

    # Authoritative check: Product page BreadcrumbList JSON-LD
    if breadcrumb_names:
        bc_lower = " ".join(breadcrumb_names + breadcrumb_urls).lower()
        is_photo_dept = any(k in bc_lower for k in ("/category/photography", "photo", "cameras", "lenses"))
        if not is_photo_dept:
            return False, f"non-photo breadcrumb ({' > '.join(breadcrumb_names)})"

        for term in CAMERA_LENS_CATEGORY_TERMS:
            if term in bc_lower:
                return True, f"breadcrumb match ({' > '.join(breadcrumb_names)})"
        return False, f"photo accessory/other ({' > '.join(breadcrumb_names)})"

    # Fallback check if product page breadcrumbs couldn't be fetched: image CDN path + title
    image_lower = image_url.lower()
    if "/photo/" in image_lower:
        for term in ("mirrorless", "dslr", "slr", "camera", "lens"):
            if term in image_lower:
                return True, f"CDN path match ({image_url})"

    title_lower = f"{name} {model}".lower()
    if any(
        kw in title_lower
        for kw in ("mirrorless", "dslr", "nikkor", "camera body", "mm f/", "f/1.", "f/2.", "f/4")
    ):
        return True, "title camera/lens keyword match"

    return False, "no camera/lens category match"


def is_deal_active(deal: dict[str, Any], now_utc: datetime) -> tuple[bool, str]:
    percent_sold = deal.get("percent_sold")
    if percent_sold is not None and percent_sold >= 100:
        return False, f"sold out ({percent_sold}% claimed)"
    end_dt = parse_iso_utc(deal.get("end_time"))
    if end_dt is not None and end_dt <= now_utc:
        return False, f"expired at {deal.get('end_time')}"
    if deal.get("price") is None:
        return False, "missing sale price"
    return True, "active"


def format_price(value: float) -> str:
    return f"${value:,.0f}" if abs(value - round(value)) < 0.005 else f"${value:,.2f}"


def check_greentoe(dry_run: bool = False) -> int:
    state = load_state()
    seen_deals = state.setdefault("seen_deals", {})
    now_utc = datetime.now(timezone.utc)
    now_iso = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    errors: list[str] = []

    print(f"Checking Greentoe Now: {GREENTOE_NOW_URL}")
    status, page_html, fetch_err = fetch_html(GREENTOE_NOW_URL)
    if fetch_err or status != 200:
        log_error(fetch_err or f"Unexpected HTTP {status} from {GREENTOE_NOW_URL}")
        return 1

    # Verify the Greentoe Now page shell actually rendered
    if "GtNowPageView" not in page_html and "greentoe now" not in page_html.lower():
        log_error("Greentoe Now page did not contain expected page markers; possible layout drift or block.")
        return 1

    deals = extract_deals_from_rsc(page_html)
    if not deals:
        deals = extract_deals_from_html_fallback(page_html)

    print(f"Active Greentoe Now deals found: {len(deals)}")
    if not deals:
        print("No active flash deals listed on Greentoe Now right now.")
        return 0

    for deal in deals:
        deal_id = deal["gt_now_id"]
        name = deal["name"] or deal["slug"] or deal_id
        price = deal["price"]
        compare_at = deal["compare_at"]
        percent_sold = deal["percent_sold"]
        url = deal["url"]

        active, active_reason = is_deal_active(deal, now_utc)
        if not active:
            print(f" - Skipping {name} ({deal_id}): {active_reason}")
            continue

        # Fetch product page breadcrumbs for authoritative category filtering
        breadcrumbs: list[tuple[str, str]] = []
        if deal.get("slug"):
            p_status, p_html, p_err = fetch_html(url)
            if p_err or p_status != 200:
                print(f"   [WARN] Could not fetch product page for breadcrumbs ({p_err or p_status}); using fallback classification.")
            else:
                breadcrumbs = extract_breadcrumbs_from_product_page(p_html)

        is_match, category_reason = classify_camera_or_lens(deal, breadcrumbs)
        print(
            f" - Deal [{deal_id}] {name} | {format_price(price)} "
            f"(retail: {format_price(compare_at) if compare_at else 'N/A'}, claimed: {percent_sold}%) "
            f"-> Camera/Lens: {is_match} ({category_reason})"
        )

        if not is_match:
            continue

        prev = seen_deals.get(deal_id, {})
        prev_alerted = bool(prev.get("alerted", False))
        prev_price = prev.get("last_alerted_price")
        is_price_drop = (
            prev_alerted
            and isinstance(prev_price, (int, float))
            and price < prev_price - 0.005
        )

        savings_pct: Optional[int] = None
        savings_amt: Optional[float] = None
        if compare_at and compare_at > price:
            savings_amt = compare_at - price
            savings_pct = round((savings_amt / compare_at) * 100)

        entry = {
            "gt_now_id": deal_id,
            "name": name,
            "model": deal.get("model"),
            "url": url,
            "price": price,
            "compare_at": compare_at,
            "savings_pct": savings_pct,
            "category": " > ".join(b[0] for b in breadcrumbs if b[0].lower() != "home") or category_reason,
            "alerted": prev_alerted,
            "last_alerted_price": prev_price,
            "alerted_at": prev.get("alerted_at"),
            "last_seen_at": now_iso,
        }

        if not prev_alerted or is_price_drop:
            pct_str = f" (-{savings_pct}%)" if savings_pct else ""
            if is_price_drop:
                alert_title = f"GREENTOE NOW DROP: {format_price(price)}{pct_str}"
            else:
                alert_title = f"GREENTOE NOW: {format_price(price)}{pct_str}"

            details = [name]
            if deal.get("model"):
                details[0] = f"{name} ({deal['model']})"
            price_line = f"Now {format_price(price)}"
            if compare_at and savings_amt:
                price_line += f" (was {format_price(compare_at)}, save {format_price(savings_amt)})"
            details.append(price_line)
            if percent_sold is not None:
                details.append(f"{percent_sold}% claimed")

            sent = send_push_alert(
                title=alert_title,
                message=" | ".join(details),
                target_url=url,
                dry_run=dry_run,
            )
            if sent:
                entry["alerted"] = True
                entry["last_alerted_price"] = price
                entry["alerted_at"] = now_iso
            else:
                errors.append(f"Failed to deliver Bark alert for {name} ({deal_id}).")

        seen_deals[deal_id] = entry

    if dry_run:
        print(f"[DRY RUN] Would save state: {json.dumps(state)}")
    else:
        save_state(state)
        print(f"Saved state ({len(seen_deals)} tracked deal(s)).")

    if errors:
        log_error(f"Run completed with {len(errors)} error(s): " + " | ".join(errors))
        return 1
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Greentoe Now flash-sale sniper (cameras & lenses only)")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Check live deals without sending Bark notifications or modifying greentoe_state.json",
    )
    args = parser.parse_args()
    dry_run = args.dry_run or os.environ.get("DRY_RUN", "").lower() in ("1", "true", "yes")
    return check_greentoe(dry_run=dry_run)


if __name__ == "__main__":
    sys.exit(main())
