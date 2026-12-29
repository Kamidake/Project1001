import base64
import json
import logging
import os
import random
import re
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from difflib import SequenceMatcher
from urllib.parse import parse_qs, urljoin, urlparse

import requests
from bs4 import BeautifulSoup
from playwright.sync_api import TimeoutError as PWTimeout, sync_playwright

# ---------------------------------------------------------------------------
# pip install requests beautifulsoup4 playwright
# then: playwright install chromium
# ---------------------------------------------------------------------------

DEFAULT_UAS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/159.0.8154.109 Mobile Safari/537.36",
    "Mozilla/5.0 (iPhone; CPU iPhone OS 18_7 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) CriOS/160.0.8195.43 Mobile/15E148 Safari/604.1",
    "VLC/3.0.21 LibVLC/3.0.21",
    "Lavf/61.1.100",
    "ExoPlayerLib/2.19.1 (Linux; Android 14) ExoPlayerLib/2.19.1",
    "curl/8.10.1",
]
DEFAULT_UA = DEFAULT_UAS[0]

_ENV_UA = os.getenv("USER_AGENT", "").strip()
# Allow comma-separated USER_AGENT env override to rotate custom UAs; otherwise rotate DEFAULT_UAS
_UA_POOL = [u.strip() for u in _ENV_UA.split(",") if u.strip()] if _ENV_UA else list(DEFAULT_UAS)
_UA_INDEX = 0
_UA_LOCK = threading.Lock()


def get_ua(rotate: bool = True) -> str:
    """Rotate through _UA_POOL (USER_AGENT env var if set, else DEFAULT_UAS)."""
    global _UA_INDEX
    if not rotate:
        return _UA_POOL[0]
    with _UA_LOCK:
        ua = _UA_POOL[_UA_INDEX % len(_UA_POOL)]
        _UA_INDEX += 1
        return ua


UA = get_ua()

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
OUTPUT_EPG = os.getenv("OUTPUT_EPG", "epg.xml")
EPG_DURATION_HOURS = float(os.getenv("EPG_DURATION_HOURS", "3.0"))
EPG_TIMEZONE = os.getenv("EPG_TIMEZONE", "Asia/Manila").strip() or "Asia/Manila"
EPG_OFFSET_HOURS = float(os.getenv("EPG_OFFSET_HOURS", "8.0"))
KEYS_SIDECAR = os.getenv("KEYS_SIDECAR", "clearkey_overrides.json")
OUTPUT_STATUS_LOG = os.getenv("OUTPUT_STATUS_LOG", "stream_status.jsonl")
CHECK_EXOPLAYER = os.getenv("CHECK_EXOPLAYER", "1") == "1"
SKIP_FAILED_IN_M3U = os.getenv("SKIP_FAILED_IN_M3U", "1") == "1"
INCLUDE_COOKIE_HEADERS = os.getenv("INCLUDE_COOKIE_HEADERS", "0") == "1"
USE_REQUESTS = os.getenv("USE_REQUESTS", "0") == "1"
INCLUDE_UPCOMING_PLACEHOLDERS = os.getenv("INCLUDE_UPCOMING_PLACEHOLDERS", "0") == "1"
ALLOW_NBA_STREAMS = os.getenv("ALLOW_NBA_STREAMS", "1") == "1"
LOG_REQUEST_HEADERS = os.getenv("LOG_REQUEST_HEADERS", "1") == "1"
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
DEFAULT_LOGO  = os.getenv("DEFAULT_LOGO", "").strip()
GROUP_LOGOS   = {
    "Basketball": os.getenv(
        "NBA_FALLBACK_LOGO",
        "https://cdn.jsdelivr.net/gh/tv-logo/tv-logos@main/countries/united-states/nba-us.png",
    ).strip(),
    "Combat Sports": os.getenv(
        "COMBAT_FALLBACK_LOGO",
        "https://cdn.jsdelivr.net/gh/tv-logo/tv-logos@main/countries/united-states/ufc-fight-pass-us.png",
    ).strip(),
}

MANIFEST_REGEX = re.compile(
    r"""(https?://[^\s"'<>`\\,\[\]{}|^]+\.(?:m3u8|mpd)(?:\?[^\s"'<>`\\,\[\]{}|^]*)?)""",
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
    s = re.sub(r"\[(?:live|upcoming|hd|sd|4k)\]", " ", s)
    s = re.sub(r"\b(?:vs\.?|versus|at|@)\b", " ", s)
    s = re.sub(r"[^a-z0-9\s]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def fetch_ppv_logos() -> list[dict]:
    """Fetch event name -> poster URL entries from PPV API mirrors."""
    for api_url in PPV_LOGO_APIS:
        try:
            r = SESSION.get(api_url, timeout=15, headers={"Accept": "application/json", "User-Agent": get_ua()})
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


def fallback_logo_for_group(event_group: str = "") -> str:
    group = (event_group or "").strip()
    if group in GROUP_LOGOS and GROUP_LOGOS[group]:
        return GROUP_LOGOS[group]
    return DEFAULT_LOGO


def match_event_logo(event_title: str, ppv_logos: list[dict], event_group: str = "") -> str:
    """Return the best-matching poster URL for an event title, or a group/default fallback."""
    fallback = fallback_logo_for_group(event_group)
    if not event_title or not ppv_logos:
        return fallback

    norm = _norm_title(event_title)
    if not norm:
        return fallback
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

    return best_poster if best_score >= 0.55 else fallback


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
    hdrs = {
        "User-Agent": get_ua(),
        "Referer": referer or f"{origin}/",
    }
    if os.getenv("OMIT_STREAM_ORIGIN", "0") != "1":
        hdrs["Origin"] = origin
    return hdrs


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
                "User-Agent": get_ua(),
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
        "User-Agent": get_ua(),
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
            if code != 200:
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
            err_name = type(exc).__name__
            reasons.append(f"{label}:conn_err({err_name})")
        except Exception as exc:
            err_name = type(exc).__name__
            err_msg = str(exc)[:60]
            reasons.append(f"{label}:err({err_name}:{err_msg})")

    return False, " | ".join(reasons) if reasons else "unknown_failure"


def verify_urls_parallel(
    urls,
    browser_ok_urls: set[str] | None = None,
    cookies: dict | None = None,
    referer: str | None = None,
) -> tuple[list[str], dict[str, dict]]:
    """
    Returns (verified_urls, diagnostics_by_url).
    Skips HTTP re-probing for URLs already verified in browser_ok_urls.
    """
    browser_ok_urls = browser_ok_urls or set()
    unique = []
    seen = set()
    for u in urls:
        u = (u or "").strip()
        if not u or u in seen:
            continue
        seen.add(u)
        unique.append(u)

    diagnostics: dict[str, dict] = {}
    if not unique:
        return [], diagnostics

    alive = set()
    to_probe = []

    for u in unique:
        if u in browser_ok_urls:
            alive.add(u)
            diagnostics[u] = {"status": "verified", "method": "playwright", "reason": "browser_manifest_ok"}
        else:
            to_probe.append(u)

    if to_probe:
        with ThreadPoolExecutor(max_workers=min(VERIFY_WORKERS, len(to_probe))) as pool:
            futs = {pool.submit(check_stream, u, cookies, referer): u for u in to_probe}
            for fut in as_completed(futs):
                u = futs[fut]
                try:
                    ok, reason = fut.result()
                except Exception as exc:
                    ok, reason = False, f"worker_err:{type(exc).__name__}"
                if ok:
                    alive.add(u)
                    diagnostics[u] = {"status": "verified", "method": "http", "reason": reason}
                else:
                    diagnostics[u] = {"status": "failed", "method": "http", "reason": reason}

    ordered = sorted(alive, key=lambda u: (1 if ".mpd" in u.lower() else 0, u))
    return ordered, diagnostics


def check_exoplayer_compatible(
    url: str,
    referer: str | None = None,
    cookies: dict | None = None,
    timeout: int = 12,
) -> tuple[bool, str]:
    """Best-effort ExoPlayer/Media3 pre-check: HLS variant/segment probe + ffprobe track check."""
    hdrs = stream_headers_for(url, referer=referer)
    low = (url or "").lower()

    if ".m3u8" in low:
        try:
            r = requests.get(
                url,
                headers=hdrs,
                cookies=cookies or {},
                timeout=timeout,
                allow_redirects=True,
            )
            if r.status_code != 200:
                return False, f"hls_http_{r.status_code}"
            lines = [
                ln.strip()
                for ln in (r.text or "").splitlines()
                if ln.strip() and not ln.startswith("#")
            ]
            if not lines:
                return False, "hls_empty_variants_or_segments"

            first_uri = urljoin(r.url, lines[0])
            vr = requests.get(
                first_uri,
                headers=hdrs,
                cookies=cookies or {},
                timeout=timeout,
                allow_redirects=True,
            )
            if vr.status_code != 200:
                return False, f"variant_http_{vr.status_code}"

            if "#EXTINF" in (vr.text or ""):
                seg_lines = [
                    ln.strip()
                    for ln in vr.text.splitlines()
                    if ln.strip() and not ln.startswith("#")
                ]
                if not seg_lines:
                    return False, "media_playlist_no_segments"
                seg_url = urljoin(vr.url, seg_lines[0])
                sr = requests.get(
                    seg_url,
                    headers=hdrs,
                    cookies=cookies or {},
                    timeout=timeout,
                    allow_redirects=True,
                    stream=True,
                )
                seg_code = sr.status_code
                sr.close()
                if seg_code not in (200, 206):
                    return False, f"segment_http_{seg_code}"
        except Exception as exc:
            return False, f"hls_probe_err:{type(exc).__name__}"

    raw_headers = (
        f"User-Agent: {hdrs['User-Agent']}\r\n"
        f"Referer: {hdrs['Referer']}\r\n"
        + (f"Origin: {hdrs['Origin']}\r\n" if "Origin" in hdrs else "")
    )
    cmd = [
        "ffprobe",
        "-v", "error",
        "-headers", raw_headers,
        "-analyzeduration", "2000000",
        "-probesize", "2000000",
        "-show_streams",
        "-of", "json",
        url,
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        if proc.returncode != 0:
            err = (proc.stderr or "").strip().splitlines()[-1:] or ["ffprobe_failed"]
            return False, f"ffprobe:{err[0][:100]}"
        info = json.loads(proc.stdout or "{}")
        codecs = {s.get("codec_type") for s in (info.get("streams") or [])}
        if "video" not in codecs:
            return False, "no_video_track"
        return True, f"exoplayer_probe_ok({','.join(sorted(c for c in codecs if c))})"
    except FileNotFoundError:
        return False, "ffprobe_not_installed"
    except subprocess.TimeoutExpired:
        return False, "ffprobe_timeout"
    except Exception as exc:
        return False, f"ffprobe_err:{type(exc).__name__}"


# ---------------------------------------------------------------------------
# Scraping & Extraction
# ---------------------------------------------------------------------------

def is_live(row_soup):
    tds = row_soup.find_all("td")
    if len(tds) >= 3 and "LIVE" in tds[2].get_text(strip=True).upper():
        return True
    row_text = row_soup.get_text(" ", strip=True).upper()
    return "LIVE" in row_text and "UPCOMING" not in row_text


def fetch_domains(domains_txt_url, page_url):
    r = fetch(domains_txt_url, referer=page_url)
    if not r:
        return []
    return [
        d.strip()
        for d in r.text.splitlines()
        if d.strip() and "." in d and " " not in d and "<" not in d
    ]


def build_stream_urls(subdomain, domains, stream_path):
    path = stream_path.lstrip("/")
    urls = [f"https://{subdomain}.{domain}/{path}" for domain in domains]
    if not urls:
        urls.append(f"https://{subdomain}.shadow-ran.online/{path}")
    return urls


def parse_category_html(html_text, page_url, cat_path, cat_label):
    cat_slug = cat_path.strip("/").lower()
    if cat_slug not in ALLOWED_CAT_SLUGS:
        return []

    epg_id, group = get_cat_info(cat_slug)
    soup = BeautifulSoup(html_text, "html.parser")
    table = soup.find("table", id="eventsTable") or soup.select_one("table.schedule-table")
    if table is None:
        return []

    tbody = table.find("tbody")
    rows = tbody.find_all("tr") if tbody else table.find_all("tr")[1:]

    events = []
    seen = set()
    for row in rows:
        cells = row.find_all("td")
        if not cells:
            continue
        a_tag = cells[0].find("a")
        if not a_tag:
            continue
        title = a_tag.get_text(" ", strip=True)
        href = (a_tag.get("href") or "").strip()
        if not href or not title or href == "#" or href.lower().startswith("javascript:"):
            continue

        start_time = cells[1].get_text(" ", strip=True) if len(cells) > 1 else "N/A"
        key = (title.lower(), start_time.lower())
        if key in seen:
            continue
        seen.add(key)

        event_epg = get_sport_epg(href, epg_id)
        event_group = "Combat Sports" if cat_slug == "fighting" else group
        if event_group not in ALLOWED_GROUPS:
            continue

        events.append({
            "category":           cat_label,
            "cat_slug":           cat_slug,
            "title":              title,
            "href":               href,
            "stream_url":         urljoin(page_url, href),
            "start_time":         start_time,
            "is_live":            is_live(row),
            "epg_id":             event_epg,
            "group":              event_group,
            "tvg_logo":           "",
            "streams":            [],
            "stream_diagnostics": {},
        })
    return events


def scrape_category_page(cat_path, cat_label):
    for base in candidate_bases():
        cat_url = urljoin(base + "/", cat_path.lstrip("/"))
        log.info(f"── Category: {cat_label}  →  {cat_url}")
        resp = fetch(cat_url, referer=base + "/")
        if resp is None:
            continue
        events = parse_category_html(resp.text, resp.url or cat_url, cat_path, cat_label)
        if events:
            log.info(f"  Found {len(events)} event(s) [requests]")
            return events
    return []


def scrape_categories_playwright(page_obj, missing_categories):
    results = {}
    for cat_path, cat_label in missing_categories:
        events = []
        for base in candidate_bases():
            cat_url = urljoin(base + "/", cat_path.lstrip("/"))
            log.info(f"── Category (PW): {cat_label}  →  {cat_url}")
            try:
                resp = page_obj.goto(cat_url, wait_until="domcontentloaded", timeout=25000)
                page_obj.wait_for_timeout(1500)
                status = resp.status if resp else 0
                if status not in (200, 304):
                    log.warning(f"  PW category HTTP {status} on {cat_url}")
                    continue
                events = parse_category_html(page_obj.content(), page_obj.url or cat_url, cat_path, cat_label)
                if events:
                    log.info(f"  Found {len(events)} event(s) [playwright]")
                    break
            except Exception as e:
                log.warning(f"  PW fetch failed [{cat_url}]: {e}")
        results[cat_path] = events
    return results


def extract_streams_static(page_url):
    r = fetch(page_url)
    if not r:
        return []

    soup = BeautifulSoup(r.text, "html.parser")
    scripts_text = decode_embedded(
        "\n".join(s.get_text() for s in soup.find_all("script") if s.get_text())
    )

    candidates = set(MANIFEST_REGEX.findall(scripts_text))
    domains_txt_match = DOMAINS_TXT_REGEX.search(scripts_text)
    subdomain_match = SUBDOMAIN_REGEX.search(scripts_text)
    subdomain = subdomain_match.group(1) if subdomain_match else "stream"

    stream_paths = []
    for sp, sub_arg in STREAM_PATH_REGEX.findall(scripts_text):
        sub_use = (sub_arg or subdomain or "admin").strip()
        stream_paths.append((sp, sub_use))

    if domains_txt_match and stream_paths:
        domains_txt_url = urljoin(r.url or page_url, domains_txt_match.group(1))
        domains = fetch_domains(domains_txt_url, r.url or page_url)
        for sp, sub_use in stream_paths:
            candidates.update(build_stream_urls(sub_use, domains, sp))

    return list(candidates)


def click_stream_switchers(page_obj):
    selectors = [
        "button:has-text('Stream')",
        "[onclick*='playIframePlayer']",
        "[onclick*='switchStream']",
        "[data-stream]",
    ]
    for sel in selectors:
        try:
            loc = page_obj.locator(sel)
            count = min(loc.count(), 6)
            for i in range(count):
                try:
                    loc.nth(i).click(timeout=1200)
                    page_obj.wait_for_timeout(1000)
                except Exception:
                    continue
        except Exception:
            continue


def extract_streams_playwright_domains(page_obj, page_url):
    captured_urls = set()
    browser_ok_urls = set()
    browser_fail_reasons: dict[str, str] = {}
    captured_domains = []
    captured_keys = {}
    captured_meta = {"subdomain": None, "stream_paths": []}

    def on_request(request):
        u = unescape_js_urls(request.url)
        low = u.lower()
        if ".m3u8" in low or ".mpd" in low:
            captured_urls.update(MANIFEST_REGEX.findall(u))
            if LOG_REQUEST_HEADERS:
                hdrs = request.headers or {}
                log.info(
                    f"    [pw-req] {u} | "
                    f"UA={hdrs.get('user-agent', '')} | "
                    f"Referer={hdrs.get('referer', '')} | "
                    f"Origin={hdrs.get('origin', '')}"
                )

    def on_response(response):
        u = unescape_js_urls(response.url)
        low = u.lower()
        if re.search(r"domains[^/]*\.txt", u, re.I):
            try:
                for line in response.text().splitlines():
                    d = line.strip()
                    if d and d not in captured_domains:
                        captured_domains.append(d)
            except Exception:
                pass

        if ".m3u8" in low or ".mpd" in low:
            found = MANIFEST_REGEX.findall(u) or ([u] if (".m3u8" in low or ".mpd" in low) else [])
            captured_urls.update(found)
            if response.status == 200:
                try:
                    body = response.text()
                    ok, detail = looks_like_manifest(body, u)
                    if ok:
                        browser_ok_urls.add(u)
                    else:
                        browser_fail_reasons[u] = f"pw_body:{detail}"
                except Exception as exc:
                    browser_fail_reasons[u] = f"pw_read_err:{type(exc).__name__}"
            else:
                browser_fail_reasons[u] = f"pw_http_{response.status}"

        ctype = (response.headers.get("content-type") or "").lower()
        if any(ct in ctype for ct in ("text/html", "javascript", "json", "mpegurl", "dash+xml")):
            try:
                body = decode_embedded(response.text())
                captured_urls.update(MANIFEST_REGEX.findall(body))
                captured_keys.update(extract_clearkeys(body))
                sd = SUBDOMAIN_REGEX.search(body)
                if sd and not captured_meta["subdomain"]:
                    captured_meta["subdomain"] = sd.group(1)
                for sp, sub_arg in STREAM_PATH_REGEX.findall(body):
                    entry = (sp, (sub_arg or "").strip())
                    if entry not in captured_meta["stream_paths"]:
                        captured_meta["stream_paths"].append(entry)
            except Exception:
                pass

    page_obj.on("request", on_request)
    page_obj.on("response", on_response)

    log.info(f"    [playwright] {page_url}")
    try:
        page_obj.goto(page_url, wait_until="domcontentloaded", timeout=25000)
    except PWTimeout:
        log.warning(f"    Timeout: {page_url}")
    except Exception as e:
        log.warning(f"    Nav error: {e}")

    try:
        page_obj.wait_for_load_state("networkidle", timeout=10000)
    except PWTimeout:
        pass
    time.sleep(2)

    click_stream_switchers(page_obj)

    try:
        page_source = decode_embedded(page_obj.content())
        captured_urls.update(MANIFEST_REGEX.findall(page_source))
        captured_keys.update(extract_clearkeys(page_source))
        sd = SUBDOMAIN_REGEX.search(page_source)
        if sd and not captured_meta["subdomain"]:
            captured_meta["subdomain"] = sd.group(1)
        for sp, sub_arg in STREAM_PATH_REGEX.findall(page_source):
            entry = (sp, (sub_arg or "").strip())
            if entry not in captured_meta["stream_paths"]:
                captured_meta["stream_paths"].append(entry)
    except Exception:
        pass

    def scan_frames(frames):
        for frame in frames:
            try:
                f_html = decode_embedded(frame.content())
                captured_urls.update(MANIFEST_REGEX.findall(f_html))
                captured_keys.update(extract_clearkeys(f_html))
            except Exception:
                pass
            scan_frames(frame.child_frames)

    scan_frames(page_obj.main_frame.child_frames)

    try:
        page_obj.remove_listener("request", on_request)
        page_obj.remove_listener("response", on_response)
    except Exception:
        pass

    synthetic = []
    if captured_domains and captured_meta["stream_paths"]:
        for sp, sub_arg in captured_meta["stream_paths"]:
            sub_use = sub_arg or captured_meta["subdomain"] or "admin"
            synthetic.extend(build_stream_urls(sub_use, captured_domains, sp))

    return (
        list(captured_urls | set(synthetic)),
        browser_ok_urls,
        browser_fail_reasons,
        captured_keys,
    )


def _epg_tz():
    if EPG_OFFSET_HOURS is not None:
        return timezone(timedelta(hours=EPG_OFFSET_HOURS))
    try:
        return ZoneInfo(EPG_TIMEZONE)
    except Exception:
        return timezone(timedelta(hours=8))


def _xmltv_ts(dt: datetime) -> str:
    tz = _epg_tz()
    local_dt = dt.astimezone(tz)
    offset = local_dt.strftime("%z") or "+0800"
    return f"{local_dt.strftime('%Y%m%d%H%M%S')} {offset}"


def _parse_start_time_utc(start_str: str, fallback_dt: datetime) -> datetime:
    tz = _epg_tz()
    fallback_local = fallback_dt.astimezone(tz)
    s = (start_str or "").strip()
    if not s or s.upper() == "N/A":
        return fallback_local
    s_clean = re.sub(r"\s+", " ", s)
    formats = [
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%b %d, %Y, %I:%M %p",
        "%b %d, %Y %I:%M %p",
        "%b %d %Y %I:%M %p",
        "%I:%M %p",
        "%H:%M",
    ]
    for fmt in formats:
        try:
            parsed = datetime.strptime(s_clean, fmt)
            if fmt in ("%I:%M %p", "%H:%M"):
                parsed = parsed.replace(
                    year=fallback_local.year,
                    month=fallback_local.month,
                    day=fallback_local.day,
                )
            return parsed.replace(tzinfo=tz)
        except ValueError:
            continue
    return fallback_local


def _xml_escape(text: str) -> str:
    return (
        (text or "")
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&apos;")
    )


def make_event_tvg_id(event: dict, fallback_idx: int = 0) -> str:
    """Create a sequential live-(numbering) tvg-id shared between playlist.m3u and epg.xml."""
    existing = (event.get("tvg_id") or "").strip()
    if existing:
        return existing
    num = fallback_idx if fallback_idx > 0 else 1
    return f"live-{num}"


def build_epg_xml(events: list[dict], now_utc: datetime | None = None) -> str:
    """Build an XMLTV EPG document from scraped Roxiestreams events."""
    now_dt = now_utc or datetime.now(timezone.utc)
    duration_sec = int(max(0.5, EPG_DURATION_HOURS) * 3600)

    channels: dict[str, dict[str, str]] = {}
    programmes: list[str] = []

    for idx, ev in enumerate(events, start=1):
        if ev.get("group") not in ALLOWED_GROUPS:
            continue
        ch_id = (ev.get("epg_id") or "").strip() or make_event_tvg_id(ev, idx)
        ch_name = ev.get("group") or ev.get("category") or "Sports"
        logo = (ev.get("tvg_logo") or "").strip()

        if ch_id not in channels:
            channels[ch_id] = {"display": ch_name, "icon": logo}
        elif logo and not channels[ch_id]["icon"]:
            channels[ch_id]["icon"] = logo

        start_dt = _parse_start_time_utc(ev.get("start_time", ""), now_dt)
        stop_dt = start_dt + timedelta(seconds=duration_sec)

        title = ev.get("title") or "Live Event"
        status_tag = "LIVE" if ev.get("is_live") else "UPCOMING"
        desc = f"{status_tag} - {ev.get('category', 'Sports')} ({ev.get('start_time', 'N/A')}) | {ev.get('stream_url', '')}"

        prog_lines = [
            f'  <programme start="{_xmltv_ts(start_dt)}" stop="{_xmltv_ts(stop_dt)}" channel="{_xml_escape(ch_id)}">',
            f'    <title lang="en">{_xml_escape(title)}</title>',
            f'    <category lang="en">{_xml_escape(ev.get("group", "Sports"))}</category>',
        ]
        if logo:
            prog_lines.append(f'    <icon src="{_xml_escape(logo)}" />')
        prog_lines.append("  </programme>")
        programmes.append("\n".join(prog_lines))

    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        f'<tv generator-info-name="Roxiestreams-EPG" source-info-name="{_xml_escape(BASE_URL)}">',
    ]
    for ch_id, meta in channels.items():
        lines.append(f'  <channel id="{_xml_escape(ch_id)}">')
        lines.append(f'    <display-name lang="en">{_xml_escape(meta["display"])}</display-name>')
        if meta["icon"]:
            lines.append(f'    <icon src="{_xml_escape(meta["icon"])}" />')
        lines.append("  </channel>")
    lines.extend(programmes)
    lines.append("</tv>")
    return "\n".join(lines) + "\n"


def main():
    sidecar_keys = load_sidecar_keys(KEYS_SIDECAR)
    ppv_logos = fetch_ppv_logos()
    all_events = []
    missing_categories = []

    if USE_REQUESTS:
        for cat_path, cat_label in CATEGORIES:
            evs = scrape_category_page(cat_path, cat_label)
            if evs:
                all_events.extend(evs)
            else:
                missing_categories.append((cat_path, cat_label))
    else:
        missing_categories = list(CATEGORIES)

    block_re = re.compile(
        r"(doubleclick\.net|googlesyndication|google-analytics|googletagmanager|facebook\.net|adservice|amazon-adsystem|outbrain|taboola|\.(?:png|jpe?g|gif|svg|webp|woff2?|ttf))",
        re.IGNORECASE,
    )

    stream_cache = {}
    keys_cache = {}
    diag_cache = {}

    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            headless=True,
            args=[
                "--no-sandbox",
                "--disable-dev-shm-usage",
                "--disable-blink-features=AutomationControlled",
            ],
        )
        pw_ua = get_ua()
        log.info(f"Playwright User-Agent: {pw_ua}")
        context = browser.new_context(
            user_agent=pw_ua,
            viewport={"width": 1280, "height": 720},
            ignore_https_errors=True,
        )
        context.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined});")
        context.route(
            "**/*",
            lambda route: route.abort() if block_re.search(route.request.url) else route.continue_(),
        )
        page = context.new_page()

        if missing_categories:
            pw_cats = scrape_categories_playwright(page, missing_categories)
            for cat_path, _cat_label in missing_categories:
                all_events.extend(pw_cats.get(cat_path, []))

        allowed_groups = set(ALLOWED_GROUPS)
        allowed_cats = set(ALLOWED_CAT_SLUGS)
        if ALLOW_NBA_STREAMS:
            allowed_groups.add("Basketball")
            allowed_cats.add("nba")
        else:
            allowed_groups.discard("Basketball")
            allowed_cats.discard("nba")

        all_events = [
            ev for ev in all_events
            if ev.get("group") in allowed_groups and ev.get("cat_slug") in allowed_cats
        ]
        log.info(f"\nTotal filtered events (Basketball & Combat Sports): {len(all_events)}")

        if not all_events:
            browser.close()
            if os.path.exists(OUTPUT_M3U) and os.path.getsize(OUTPUT_M3U) > 32:
                log.warning(f"0 events fetched; keeping existing {OUTPUT_M3U}")
                return

        pw_cookies = {}

        for event in all_events:
            url = event["stream_url"]
            if url in stream_cache:
                event["streams"] = stream_cache[url]
                event["keys_map"] = keys_cache.get(url, {})
                event["stream_diagnostics"] = diag_cache.get(url, {})
                continue

            log.info(f"\n  ▶ {event['title']} ({'LIVE' if event['is_live'] else 'UPCOMING'})")
            static_urls = set(extract_streams_static(url)) if USE_REQUESTS else set()
            pw_urls, pw_ok, pw_fail_reasons, pw_keys = extract_streams_playwright_domains(page, url)
            raw = set(static_urls) | set(pw_urls)

            for c in context.cookies():
                if c.get("name") and c.get("value"):
                    pw_cookies[c["name"]] = c["value"]

            if event["is_live"]:
                verified, diag_map = verify_urls_parallel(
                    raw,
                    browser_ok_urls=pw_ok,
                    cookies=pw_cookies,
                    referer=url,
                )
                for u, info in diag_map.items():
                    info["source"] = (
                        "both" if (u in static_urls and u in pw_urls)
                        else ("playwright" if u in pw_urls else "static")
                    )
                    if info["status"] == "failed" and u in pw_fail_reasons:
                        info["reason"] = f"{pw_fail_reasons[u]} | {info['reason']}"

                if CHECK_EXOPLAYER and verified:
                    with ThreadPoolExecutor(max_workers=min(VERIFY_WORKERS, len(verified))) as pool:
                        exo_futs = {
                            pool.submit(check_exoplayer_compatible, u, url, pw_cookies): u
                            for u in verified
                        }
                        for fut in as_completed(exo_futs):
                            u = exo_futs[fut]
                            try:
                                exo_ok, exo_reason = fut.result()
                            except Exception as exc:
                                exo_ok, exo_reason = False, f"exo_err:{type(exc).__name__}"
                            if u in diag_map:
                                diag_map[u]["exoplayer_playable"] = exo_ok
                                diag_map[u]["exoplayer_reason"] = exo_reason

                log.info(f"    Live verified: {len(verified)}/{len(raw)} candidates")
                for u, info in diag_map.items():
                    if info["status"] == "failed":
                        log.warning(f"      ✖ Failed [{u}] -> {info['reason']}")
            else:
                verified = sorted(raw, key=lambda u: (1 if ".mpd" in u.lower() else 0, u))
                diag_map = {
                    u: {
                        "status": "unverified_upcoming",
                        "method": "none",
                        "reason": "upcoming_event_not_live_probed",
                        "source": (
                            "both" if (u in static_urls and u in pw_urls)
                            else ("playwright" if u in pw_urls else "static")
                        ),
                    }
                    for u in verified
                }

            stream_cache[url] = verified
            keys_cache[url] = pw_keys
            diag_cache[url] = diag_map
            event["streams"] = verified
            event["keys_map"] = pw_keys
            event["stream_diagnostics"] = diag_map
            event["cookies"] = dict(pw_cookies)

        browser.close()

    playlist_lines = ["#EXTM3U"]
    seen_streams = set()
    seen_queued_mpds = set()
    title_counter = {}
    missing_key_mpds = []
    playable_count = 0
    live_tvg_counter = 0

    for event in all_events:
        active_groups = set(ALLOWED_GROUPS)
        if ALLOW_NBA_STREAMS:
            active_groups.add("Basketball")
        else:
            active_groups.discard("Basketball")
        if event.get("group") not in active_groups:
            continue

        live_tvg_counter += 1
        tag = "[LIVE]" if event["is_live"] else "[UPCOMING]"
        tvg_logo = match_event_logo(event["title"], ppv_logos, event.get("group", ""))
        fallback_used = bool(tvg_logo) and tvg_logo == fallback_logo_for_group(event.get("group", ""))
        event["tvg_logo"] = tvg_logo
        event["logo_source"] = "none" if not tvg_logo else ("fallback" if fallback_used else "ppv")
        event_tvg_id = make_event_tvg_id(event, live_tvg_counter)
        event["tvg_id"] = event_tvg_id
        event["epg_id"] = event_tvg_id
        logo_attr = f' tvg-logo="{tvg_logo}"' if tvg_logo else ""
        playable_links = []

        for link in event["streams"]:
            if link in seen_streams:
                continue
            if ".mpd" in link.lower():
                sidecar_match, match_method = lookup_sidecar_keys(link, sidecar_keys)
                inline_keys = event.get("keys_map") or {}
                keys = sidecar_match or inline_keys
                key_source = f"sidecar:{match_method}" if sidecar_match else ("inline_page" if inline_keys else "none")

                if event.get("stream_diagnostics", {}).get(link):
                    event["stream_diagnostics"][link]["key_source"] = key_source
                    event["stream_diagnostics"][link]["has_clearkey"] = bool(keys)

                if not keys:
                    q_key = (link, event["stream_url"])
                    if q_key not in seen_queued_mpds:
                        seen_queued_mpds.add(q_key)
                        diag_entry = event.get("stream_diagnostics", {}).get(link, {})
                        missing_key_mpds.append({
                            "category": event["category"],
                            "title": event["title"],
                            "start_time": event["start_time"],
                            "is_live": event["is_live"],
                            "referer": event["stream_url"],
                            "mpd": link,
                            "verification_reason": diag_entry.get("reason", "unknown"),
                            "inline_keys_found": len(inline_keys),
                        })
                    continue
                playable_links.append((link, keys, key_source))
            else:
                playable_links.append((link, {}, "none"))

        if not playable_links:
            if not event["is_live"] and INCLUDE_UPCOMING_PLACEHOLDERS:
                safe_title = event["title"]
                tvg_id = event_tvg_id
                escaped_safe = _xml_escape(safe_title)
                playlist_lines.append(
                    f'#EXTINF:-1 tvg-id="{tvg_id}" tvg-name="{escaped_safe}"{logo_attr} '
                    f'group-title="{event["group"]}" x-stream-status="unverified",{safe_title}'
                )
                playlist_lines.append(event["stream_url"])
            continue

        for link, keys, _key_source in playable_links:
            diag_entry = event.get("stream_diagnostics", {}).get(link, {})
            diag_status = str(diag_entry.get("status") or "").lower()
            if SKIP_FAILED_IN_M3U and diag_status == "failed":
                continue

            base_title = event["title"]
            title_counter[base_title] = title_counter.get(base_title, 0) + 1
            count = title_counter[base_title]
            feed_label = base_title if count == 1 else f"{base_title} — Feed {count}"
            if diag_status == "verified":
                stream_status = "verified"
            elif diag_status == "failed":
                stream_status = "failed"
            else:
                stream_status = "unverified"
            tvg_id = event_tvg_id
            escaped_feed = _xml_escape(feed_label)

            playlist_lines.append(
                f'#EXTINF:-1 tvg-id="{tvg_id}" tvg-name="{escaped_feed}"{logo_attr} '
                f'group-title="{event["group"]}" x-stream-status="{stream_status}",{feed_label}'
            )

            hdrs = stream_headers_for(link, referer=event["stream_url"])
            playlist_lines.append(f"#EXTVLCOPT:http-referrer={hdrs['Referer']}")
            if "Origin" in hdrs:
                playlist_lines.append(f"#EXTVLCOPT:http-origin={hdrs['Origin']}")
            playlist_lines.append(f"#EXTVLCOPT:http-user-agent={hdrs['User-Agent']}")
            if INCLUDE_COOKIE_HEADERS and event.get("cookies"):
                cookie_str = "; ".join(f"{k}={v}" for k, v in event["cookies"].items() if k and v)
                if cookie_str:
                    playlist_lines.append(f"#EXTVLCOPT:http-cookie={cookie_str}")

            if ".mpd" in link.lower() and keys:
                lic = format_clearkey_license(keys)
                if lic:
                    playlist_lines.append("#KODIPROP:inputstream.adaptive.license_type=clearkey")
                    playlist_lines.append(f"#KODIPROP:inputstream.adaptive.license_key={lic}")

            playlist_lines.append(link)
            seen_streams.add(link)
            playable_count += 1

    atomic_write(OUTPUT_M3U, "\n".join(playlist_lines) + "\n")
    atomic_write(OUTPUT_MPD_QUEUE, json.dumps(missing_key_mpds, indent=2, ensure_ascii=False))

    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    json_output = [
        {
            "category":           ev["category"],
            "title":              ev["title"],
            "start_time":         ev["start_time"],
            "is_live":            ev["is_live"],
            "stream_page":        ev["stream_url"],
            "group":              ev["group"],
            "epg_id":             ev["epg_id"],
            "tvg_id":             ev.get("tvg_id", ""),
            "tvg_logo":           ev.get("tvg_logo", ""),
            "logo_source":        ev.get("logo_source", "none"),
            "streams":            ev["streams"],
            "stream_diagnostics": ev.get("stream_diagnostics", {}),
            "scraped_at":         now,
        }
        for ev in all_events
        if ev.get("group") in active_groups
    ]
    atomic_write(OUTPUT_JSON, json.dumps(json_output, indent=2, ensure_ascii=False))
    epg_xml = build_epg_xml(all_events, now_utc=datetime.now(timezone.utc))
    atomic_write(OUTPUT_EPG, epg_xml)

    status_records = []
    for ev in json_output:
        diags = ev.get("stream_diagnostics") or {}
        if not diags:
            status_records.append({
                "scraped_at": ev["scraped_at"],
                "tvg_id": ev["tvg_id"],
                "category": ev["category"],
                "title": ev["title"],
                "is_live": ev["is_live"],
                "url": "",
                "status": "no_streams",
                "method": "none",
                "reason": "no_streams_found",
            })
            continue
        for u, diag in diags.items():
            status_records.append({
                "scraped_at": ev["scraped_at"],
                "tvg_id": ev["tvg_id"],
                "category": ev["category"],
                "title": ev["title"],
                "is_live": ev["is_live"],
                "url": u,
                **diag,
            })
    jsonl_content = "\n".join(json.dumps(rec, ensure_ascii=False) for rec in status_records)
    if os.getenv("APPEND_STATUS_LOG", "0") == "1":
        parent = os.path.dirname(os.path.abspath(OUTPUT_STATUS_LOG))
        if parent:
            os.makedirs(parent, exist_ok=True)
        if jsonl_content:
            with open(OUTPUT_STATUS_LOG, "a", encoding="utf-8", newline="\n") as f:
                f.write(jsonl_content + "\n")
    else:
        atomic_write(OUTPUT_STATUS_LOG, (jsonl_content + "\n") if jsonl_content else "")

    log.info(
        f"Saved {OUTPUT_M3U} ({playable_count} playable entries, {len(missing_key_mpds)} keyless MPD queued) "
        f"and {OUTPUT_JSON} + {OUTPUT_EPG}"
    )


if __name__ == "__main__":
    main()
