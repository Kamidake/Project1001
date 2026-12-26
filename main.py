import base64
import json
import logging
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from difflib import SequenceMatcher
from urllib.parse import parse_qs, urljoin, urlparse

import requests
from bs4 import BeautifulSoup
from playwright.sync_api import TimeoutError as PWTimeout, sync_playwright

# ---------------------------------------------------------------------------
# pip install requests beautifulsoup4 playwright
# then: playwright install chromium
# ---------------------------------------------------------------------------

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/159.0.0.0 Safari/537.36"
)

BASE_URL = os.getenv("ROXIE_BASE", "https://roxiestreams.su").rstrip("/")
MIRRORS = [
    u.strip().rstrip("/")
    for u in os.getenv(
        "ROXIE_MIRRORS",
        "https://roxiestreams.su,https://roxiestreams.info,https://roxiestreams.biz,https://roxiestreams.cc",
    ).split(",")
    if u.strip()
]
PPV_LOGO_APIS = [
    u.strip()
    for u in os.getenv(
        "PPV_LOGO_APIS",
        "https://api.ppv.st/api/streams,https://api.ppv.cx/api/streams",
    ).split(",")
    if u.strip()
]
EPG_URL = os.getenv(
    "EPG_URL",
    "https://epgshare01.online/epgshare01/epg_ripper_DUMMY_CHANNELS.xml.gz",
)
OUTPUT_M3U = os.getenv("OUTPUT_M3U", "playlist.m3u")
OUTPUT_JSON = os.getenv("OUTPUT_JSON", "Roxiestreams_schedule.json")
OUTPUT_MPD_QUEUE = os.getenv("OUTPUT_MPD_QUEUE", "mpd_needs_keys.json")
KEYS_SIDECAR = os.getenv("KEYS_SIDECAR", "clearkey_overrides.json")
USE_REQUESTS = os.getenv("USE_REQUESTS", "0") == "1"
INCLUDE_UPCOMING_PLACEHOLDERS = os.getenv("INCLUDE_UPCOMING_PLACEHOLDERS", "0") == "1"
VERIFY_WORKERS = 16

ALLOWED_GROUPS = {"Basketball", "Combat Sports"}
ALLOWED_CAT_SLUGS = {"nba", "fighting"}

CATEGORIES = [
    ("/nba",      "NBA"),
    ("/fighting", "Fighting"),
]

TV_INFO = {
    "nba":      ("NBA.Basketball.Dummy.us", "Basketball"),
    "fighting": ("Combat.Sports.Dummy.us",  "Combat Sports"),
}

SPORT_EPG = {
    "ufc":    "UFC.Fight.Pass.Dummy.us",
    "boxing": "Combat.Sports.Dummy.us",
    "wwe":    "PPV.EVENTS.Dummy.us",
}

DEFAULT_GROUP = "Basketball"
DEFAULT_EPG   = "Sports.Rox.us"

MANIFEST_REGEX = re.compile(
    r'(https?://[^\s"\'<>`\\,\[\]{}|^]+\.(?:m3u8|mpd)(?:\?[^\s"\'<>`\\,\[\]{}|^]*)?)',
    re.IGNORECASE,
)
DOMAINS_TXT_REGEX = re.compile(
    r'fetch\(\s*[\'"]([^\'"]*domains[^\'"]*\.txt)[\'"]',
    re.IGNORECASE,
)
STREAM_PATH_REGEX = re.compile(
    r"getRandomStream\(\s*['\"]([^'\"]+)['\"]\s*(?:,\s*['\"]([^'\"]*)['\"])?\s*\)",
    re.IGNORECASE,
)
SUBDOMAIN_REGEX = re.compile(
    r"(?:var|let|const)\s+subdomain\s*=\s*['\"]([^'\"]+)['\"]",
    re.IGNORECASE,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
)
log = logging.getLogger(__name__)

SESSION = requests.Session()
SESSION.headers.update({
    "User-Agent": UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
})
WARMED_ORIGINS = set()


# ---------------------------------------------------------------------------
# Helpers, PPV Logo Matching & ClearKey Extraction
# ---------------------------------------------------------------------------

def _norm_title(text: str) -> str:
    s = (text or "").lower()
    s = re.sub(r"[(?:live|upcoming|hd|sd|4k)]", " ", s)
    s = re.sub(r"\b(?:vs\.?|versus|at|@)\b", " ", s)
    s = re.sub(r"[^a-z0-9\s]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def fetch_ppv_logos() -> list[dict]:
    """Fetch event name -> poster URL entries from PPV API mirrors."""
    for api_url in PPV_LOGO_APIS:
        try:
            r = SESSION.get(api_url, timeout=15, headers={"Accept": "application/json"})
            r.raise_for_status()
            data = r.json()
            if not isinstance(data, dict) or not isinstance(data.get("streams"), list):
                continue

            entries: list[dict] = []
            seen = set()
            for cat in data["streams"]:
                if not isinstance(cat, dict):
                    continue
                for item in cat.get("streams") or []:
                    if not isinstance(item, dict):
                        continue
                    name = str(item.get("name") or "").strip()
                    poster = str(item.get("poster") or "").strip()
                    if not name or not poster or not poster.startswith(("http://", "https://")):
                        continue
                    norm = _norm_title(name)
                    if not norm or (norm, poster) in seen:
                        continue
                    seen.add((norm, poster))
                    entries.append({
                        "name": name,
                        "norm": norm,
                        "tokens": set(norm.split()),
                        "poster": poster,
                        "category": str(item.get("category_name") or cat.get("category") or "").lower(),
                    })
            if entries:
                log.info(f"Loaded {len(entries)} PPV logo entries from {api_url}")
                return entries
        except Exception as e:
            log.warning(f"Failed fetching PPV logos from [{api_url}]: {e}")
    return []


def match_event_logo(event_title: str, ppv_logos: list[dict], event_group: str = "") -> str:
    """Return the best-matching poster URL for an event title, or '' if no solid match."""
    if not event_title or not ppv_logos:
        return ""

    norm = _norm_title(event_title)
    if not norm:
        return ""
    tokens = set(norm.split())
    group_low = (event_group or "").lower()

    best_score = 0.0
    best_poster = ""

    for entry in ppv_logos:
        if norm == entry["norm"]:
            return entry["poster"]

        e_tokens = entry["tokens"]
        if not tokens or not e_tokens:
            continue
        inter = len(tokens & e_tokens)
        if inter == 0:
            continue

        jaccard = inter / len(tokens | e_tokens)
        ratio = SequenceMatcher(None, norm, entry["norm"]).ratio()
        score = max(jaccard, ratio * 0.95)

        if group_low and entry["category"]:
            if ("basketball" in group_low and "basketball" in entry["category"]) or (
                "combat" in group_low
                and any(k in entry["category"] for k in ("fight", "combat", "mma", "ufc", "boxing", "wwe"))
            ):
                score += 0.05

        if score > best_score:
            best_score = score
            best_poster = entry["poster"]

    return best_poster if best_score >= 0.55 else ""


def candidate_bases() -> list[str]:
    seen = set()
    out = []
    for b in [BASE_URL, *MIRRORS]:
        if b and b not in seen:
            seen.add(b)
            out.append(b)
    return out


def stream_headers_for(url: str, referer: str | None = None) -> dict[str, str]:
    parsed = urlparse(url)
    origin = f"{parsed.scheme}://{parsed.netloc}" if parsed.scheme and parsed.netloc else BASE_URL
    return {
        "User-Agent": UA,
        "Referer": referer or f"{origin}/",
        "Origin": origin,
    }


def atomic_write(filepath: str, content: str):
    parent = os.path.dirname(os.path.abspath(filepath))
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = f"{filepath}.tmp.{os.getpid()}.{threading.get_ident()}"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(content)
    os.replace(tmp, filepath)


def unescape_js_urls(text: str) -> str:
    return text.replace("\\/", "/")


def decode_embedded(text: str) -> str:
    cleaned = unescape_js_urls(text)
    chunks = [cleaned]
    for b64 in re.findall(r'atob\(\s*[\'"]([A-Za-z0-9+/=_-]{16,})[\'"]\s*\)', cleaned):
        try:
            padded = b64.replace("-", "+").replace("_", "/")
            padded += "=" * ((4 - len(padded) % 4) % 4)
            decoded = base64.b64decode(padded).decode("utf-8", errors="ignore")
            if decoded:
                chunks.append(unescape_js_urls(decoded))
        except Exception:
            continue
    return "\n".join(chunks)


def normalize_hex_key(raw: str) -> str:
    """Normalize a 16-byte key/KID from hex (with/without dashes) or base64/base64url into 32-char hex."""
    s = str(raw or "").strip().strip('"').strip("'")
    if not s:
        return ""
    hex_only = re.sub(r"[^0-9a-fA-F]", "", s)
    if len(hex_only) == 32:
        return hex_only.lower()

    b64_cand = re.sub(r"\s+", "", s).replace("-", "+").replace("_", "/")
    if 20 <= len(b64_cand) <= 28:
        try:
            padded = b64_cand + "=" * ((4 - len(b64_cand) % 4) % 4)
            raw_bytes = base64.b64decode(padded, validate=True)
            if len(raw_bytes) == 16:
                return raw_bytes.hex().lower()
        except Exception:
            pass
    return ""


def format_clearkey_license(keys: dict[str, str]) -> str:
    pairs = [f"{kid}:{key}" for kid, key in keys.items() if kid and key]
    return ",".join(pairs)


def _add_key_pair(target: dict[str, str], raw_kid: str, raw_key: str):
    kid = normalize_hex_key(raw_kid)
    key = normalize_hex_key(raw_key)
    if kid and key:
        target[kid] = key


def extract_clearkeys(text: str) -> dict[str, str]:
    keys: dict[str, str] = {}
    if not text:
        return keys

    for block in re.findall(
        r"(?:clearkeys?|drm|keys?)\s*[:=]\s*\{([^{}]{1,2000})\}",
        text,
        re.IGNORECASE | re.DOTALL,
    ):
        for raw_kid, raw_key in re.findall(
            r'["\']?([0-9a-fA-F-]{32,36}|[A-Za-z0-9+/=_-]{22,26})["\']?\s*[:=]\s*["\']?([0-9a-fA-F-]{32,36}|[A-Za-z0-9+/=_-]{22,26})["\']?',
            block,
        ):
            _add_key_pair(keys, raw_kid, raw_key)

    for raw_kid, raw_key in re.findall(
        r'(?:kid\s*[:=]\s*)?["\']?([0-9a-fA-F-]{32,36}|[A-Za-z0-9+/=_-]{22,26})["\']?\s*[:=]\s*["\']?([0-9a-fA-F-]{32,36}|[A-Za-z0-9+/=_-]{22,26})["\']?',
        text,
    ):
        _add_key_pair(keys, raw_kid, raw_key)

    for obj_match in re.findall(r"\{[^{}]*\"k\"[^{}]*\"kid\"[^{}]*\}", text):
        kid_m = re.search(r'"kid"\s*:\s*"([^"]+)"', obj_match)
        k_m = re.search(r'"k"\s*:\s*"([^"]+)"', obj_match)
        if kid_m and k_m:
            _add_key_pair(keys, kid_m.group(1), k_m.group(1))

    return keys


def load_sidecar_keys(path: str) -> dict[str, dict[str, str]]:
    if not path or not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return {}
        out: dict[str, dict[str, str]] = {}
        for k, pairs in data.items():
            if not isinstance(pairs, dict):
                continue
            clean: dict[str, str] = {}
            for kid, key in pairs.items():
                _add_key_pair(clean, kid, key)
            if clean:
                out[str(k).strip()] = clean
        return out
    except Exception as e:
        log.warning(f"Failed loading sidecar keys [{path}]: {e}")
        return {}


def lookup_sidecar_keys(url: str, sidecar: dict[str, dict[str, str]]) -> tuple[dict[str, str], str]:
    """Return (keys_dict, match_method)."""
    if not sidecar or not url:
        return {}, "none"

    if url in sidecar:
        return dict(sidecar[url]), "exact_url"

    parsed = urlparse(url)
    if parsed.path and parsed.path in sidecar:
        return dict(sidecar[parsed.path]), "exact_path"

    basename = os.path.basename(parsed.path or "")
    stem = os.path.splitext(basename)[0]
    qs = parse_qs(parsed.query)
    query_ids = [v for vals in qs.values() for v in vals if v]

    for candidate_token in [basename, stem, *query_ids]:
        if candidate_token and candidate_token in sidecar:
            return dict(sidecar[candidate_token]), f"token:{candidate_token}"

    for k, v in sidecar.items():
        if k and k in url:
            return dict(v), f"substring:{k}"

    return {}, "none"


def get_cat_info(cat_slug):
    info = TV_INFO.get(cat_slug)
    return (info[0], info[1]) if info else (DEFAULT_EPG, DEFAULT_GROUP)


def get_sport_epg(href_slug, default_epg):
    slug = href_slug.strip("/").lower()
    for key, epg_id in SPORT_EPG.items():
        if key in slug:
            return epg_id
    return default_epg


def warm_origin(origin: str):
    if origin in WARMED_ORIGINS:
        return
    WARMED_ORIGINS.add(origin)
    try:
        SESSION.get(
            origin + "/",
            timeout=12,
            headers={
                "User-Agent": UA,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Upgrade-Insecure-Requests": "1",
            },
            allow_redirects=True,
        )
    except Exception:
        pass


def fetch(url, timeout=15, referer=None):
    parsed = urlparse(url)
    origin = f"{parsed.scheme}://{parsed.netloc}" if parsed.scheme and parsed.netloc else BASE_URL
    headers = {
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
        "Referer": referer or f"{origin}/",
        "Origin": origin,
        "Cache-Control": "no-cache",
        "Upgrade-Insecure-Requests": "1",
    }
    try:
        r = SESSION.get(url, timeout=timeout, headers=headers, allow_redirects=True)
        if r.status_code in (401, 403):
            warm_origin(origin)
            r = SESSION.get(url, timeout=timeout, headers=headers, allow_redirects=True)
        r.raise_for_status()
        return r
    except Exception as e:
        log.warning(f"Fetch failed [{url}]: {e}")
        return None


def looks_like_manifest(text: str, url: str) -> tuple[bool, str]:
    t = (text or "").lstrip()
    if not t:
        return False, "empty_body"
    low = t.lower()
    if "<html" in low or "<!doctype html" in low:
        return False, "html_instead_of_manifest"
    if "403 forbidden" in low or "404 not found" in low or "access denied" in low:
        return False, "error_page_body"

    if ".mpd" in (url or "").lower() or "<mpd" in low:
        if "<MPD" in t or "urn:mpeg:dash:schema:mpd" in low:
            return True, "ok_mpd"
        return False, "invalid_mpd_xml"

    if not t.startswith("#EXTM3U"):
        return False, "missing_extm3u_header"

    if (
        "#EXT-X-STREAM-INF" in t
        or "#EXTINF" in t
        or "#EXT-X-TARGETDURATION" in t
        or "#EXT-X-MEDIA" in t
    ):
        return True, "ok_hls"
    return False, "hls_no_tags"


def check_stream(url, cookies: dict | None = None, referer: str | None = None) -> tuple[bool, str]:
    variants = [
        ("with_referer", stream_headers_for(url, referer=referer)),
        ("origin_referer", stream_headers_for(url, referer=None)),
    ]
    if variants[1][1] == variants[0][1]:
        variants.pop()

    reasons = []
    for label, headers in variants:
        try:
            r = requests.get(
                url,
                headers=headers,
                cookies=cookies or {},
                timeout=8,
                allow_redirects=True,
                stream=True,
            )
            code = r.status_code
            if code not in (200, 206):
                r.close()
                reasons.append(f"{label}:http_{code}")
                continue
            chunk = next(r.iter_content(chunk_size=16384), b"")
            r.close()
            text = chunk.decode("utf-8", errors="ignore")
            ok, detail = looks_like_manifest(text, url)
            if ok:
                return True, f"{detail}_{code}({label})"
            reasons.append(f"{label}:{detail}")
        except requests.Timeout:
            reasons.append(f"{label}:timeout")
        except requests.ConnectionError as exc:
            reasons.append(f"{label}:conn_err