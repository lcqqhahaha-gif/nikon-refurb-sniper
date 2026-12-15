import argparse
import gzip
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from html.parser import HTMLParser
from typing import Any, Optional

# ================= CONFIGURATION =================
BARK_KEY = os.environ.get("BARK_KEY", "").strip()
CHAPTER_LIST_URL = "https://www.manhuaren.com/chapterlist432/"
STATE_FILE = "onepiece_state.json"

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "Accept-Encoding": "gzip",
    "Referer": "https://www.manhuaren.com/",
}

BOT_BLOCK_MARKERS = [
    "access denied",
    "attention required! | cloudflare",
    "verify you are human",
    "just a moment...",
]
# =================================================


def log_error(message: str) -> None:
    if os.environ.get("GITHUB_ACTIONS") == "true":
        print(f"::error::{message}")
    else:
        print(f"ERROR: {message}", file=sys.stderr)


def parse_bark_config(raw_value: str) -> tuple[str, str]:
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
        "group": "onepiece",
        "sound": "calypso",
        "icon": "https://www.manhuaren.com/favicon.ico",
    }

    req = urllib.request.Request(
        endpoint,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": "OnePieceSniper/1.0",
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
                return data
        except Exception as e:
            log_error(f"Failed to load {STATE_FILE}, starting fresh: {e}")
    return {
        "last_notified_chapter": 0,
        "last_chapter_label": None,
        "last_chapter_title": None,
        "last_chapter_url": None,
        "updated_at": None,
    }


def save_state(state: dict[str, Any]) -> None:
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, ensure_ascii=False, sort_keys=True)
        f.write("\n")


def fetch_html(url: str, attempts: int = 3) -> tuple[Optional[int], str, Optional[str]]:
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
                        return status, body, f"Anti-bot/block marker ({marker!r}) detected on {url}"
                if len(body.strip()) < 500:
                    return status, body, f"Unexpectedly small response ({len(body)} bytes) from {url}"
                return status, body, None
        except urllib.error.HTTPError as e:
            last_error = f"HTTP {e.code} fetching {url}"
            if e.code in (403, 404) and attempt == attempts:
                return e.code, "", last_error
        except Exception as e:
            last_error = f"Exception fetching {url} (attempt {attempt}/{attempts}): {e}"
    return None, "", last_error


class MainChapterListParser(HTMLParser):
    """Parses links inside <ul id="detail-list-select-1"> (main serialized chapters only)."""

    def __init__(self) -> None:
        super().__init__()
        self._in_target_ul = False
        self._ul_depth = 0
        self._current_link: Optional[dict[str, str]] = None
        self._text_parts: list[str] = []
        self.links: list[dict[str, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if tag == "ul":
            if not self._in_target_ul and attr_map.get("id") == "detail-list-select-1":
                self._in_target_ul = True
                self._ul_depth = 1
            elif self._in_target_ul:
                self._ul_depth += 1
        elif tag == "a" and self._in_target_ul:
            href = attr_map.get("href", "").strip()
            if href:
                self._current_link = {
                    "href": href,
                    "title": attr_map.get("title", "").strip(),
                }
                self._text_parts = []

    def handle_data(self, data: str) -> None:
        if self._current_link is not None:
            self._text_parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self._current_link is not None:
            label = " ".join("".join(self._text_parts).split())
            self._current_link["label"] = label
            self.links.append(self._current_link)
            self._current_link = None
            self._text_parts = []
        elif tag == "ul" and self._in_target_ul:
            self._ul_depth -= 1
            if self._ul_depth <= 0:
                self._in_target_ul = False


def parse_chapter_number(label: str) -> Optional[float]:
    """Extracts numeric chapter number from labels like '第1201话' or '第1202.5话'."""
    match = re.search(r"第\s*(\d+(?:\.\d+)?)\s*[话話章回]", label)
    if not match:
        match = re.search(r"(\d+(?:\.\d+)?)\s*[话話章回]", label)
    if not match:
        return None
    val = float(match.group(1))
    return int(val) if val.is_integer() else val


def extract_chapters(page_html: str) -> list[dict[str, Any]]:
    parser = MainChapterListParser()
    parser.feed(page_html)
    chapters: list[dict[str, Any]] = []
    for item in parser.links:
        ch_num = parse_chapter_number(item["label"])
        if ch_num is None:
            continue
        chapters.append(
            {
                "chapter_num": ch_num,
                "label": item["label"],
                "title": item["title"],
                "url": urllib.parse.urljoin("https://www.manhuaren.com", item["href"]),
            }
        )
    return chapters


def check_onepiece(dry_run: bool = False, test_alert: bool = False) -> int:
    state = load_state()
    last_notified = float(state.get("last_notified_chapter") or 0)
    print(f"Loaded initial state: last_notified_chapter={state.get('last_notified_chapter')}")

    print(f"Checking One Piece chapter list: {CHAPTER_LIST_URL}")
    status, page_html, fetch_err = fetch_html(CHAPTER_LIST_URL)
    if fetch_err or status != 200:
        log_error(fetch_err or f"Unexpected HTTP {status} from {CHAPTER_LIST_URL}")
        return 1

    chapters = extract_chapters(page_html)
    print(f"Parsed serialized chapters from detail-list-select-1: {len(chapters)}")
    if not chapters:
        log_error("Parsed 0 chapters from detail-list-select-1; possible layout drift or blocked page.")
        return 1

    latest = max(chapters, key=lambda c: c["chapter_num"])
    print(
        f"Latest chapter on site: {latest['label']} "
        f"(num={latest['chapter_num']}, title={latest['title']!r}, url={latest['url']})"
    )

    if test_alert:
        subtitle = f" - {latest['title']}" if latest["title"] else ""
        sent = send_push_alert(
            title=f"[TEST] 海贼王当前最新: {latest['label']}{subtitle}",
            message=f"One Piece 监控测试成功！当前最新 {latest['label']}，下一话更新将自动推送。",
            target_url=latest["url"],
            dry_run=dry_run,
        )
        return 0 if sent else 1

    new_chapters = sorted(
        [c for c in chapters if c["chapter_num"] > last_notified],
        key=lambda c: c["chapter_num"],
    )

    if not new_chapters:
        print(f"No new chapters beyond {state.get('last_notified_chapter')}. Standing by.")
        return 0

    newest = new_chapters[-1]
    first_unread = new_chapters[0]

    if len(new_chapters) == 1:
        subtitle = f" - {newest['title']}" if newest["title"] else ""
        alert_title = f"海贼王更新: {newest['label']}{subtitle}"
        alert_body = f"One Piece {newest['label']}{subtitle} 已上线，点击直接阅读！"
    else:
        labels = ", ".join(c["label"] for c in new_chapters)
        alert_title = f"海贼王连更 {len(new_chapters)} 话: 最新 {newest['label']}"
        alert_body = f"One Piece 新章节: {labels}，点击从 {first_unread['label']} 开始阅读！"

    sent = send_push_alert(
        title=alert_title,
        message=alert_body,
        target_url=first_unread["url"],
        dry_run=dry_run,
    )
    if not sent:
        log_error(f"Failed to deliver Bark alert for {newest['label']}.")
        return 1

    new_state = {
        "last_notified_chapter": newest["chapter_num"],
        "last_chapter_label": newest["label"],
        "last_chapter_title": newest["title"],
        "last_chapter_url": newest["url"],
        "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }

    if dry_run:
        print(f"[DRY RUN] Would save state: {json.dumps(new_state, ensure_ascii=False)}")
    else:
        save_state(new_state)
        print(f"Saved state: {json.dumps(new_state, ensure_ascii=False)}")

    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="One Piece new chapter sniper for manhuaren.com")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Check latest chapter without sending Bark alerts or updating onepiece_state.json",
    )
    parser.add_argument(
        "--test-alert",
        action="store_true",
        help="Send a one-off test Bark notification with the current latest chapter without changing state",
    )
    args = parser.parse_args()
    dry_run = args.dry_run or os.environ.get("DRY_RUN", "").lower() in ("1", "true", "yes")
    test_alert = args.test_alert or os.environ.get("TEST_ALERT", "").lower() in ("1", "true", "yes")
    return check_onepiece(dry_run=dry_run, test_alert=test_alert)


if __name__ == "__main__":
    sys.exit(main())
