import asyncio
import logging
import os
import re
import time
from typing import Any, Dict, List, Optional
import httpx
try:
    from cachetools import TTLCache
except ImportError:
    TTLCache = None

logger = logging.getLogger("yupflix_service")

YUPFLIX_BASE_URL = os.getenv("YUPFLIX_BASE_URL", "https://yupflix.org").rstrip("/")
REQUEST_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Referer": f"{YUPFLIX_BASE_URL}/",
    "Accept": "application/json, text/plain, */*",
}

# In-memory caches:
# - downloads_cache: 45 min TTL (safe for shorter-lived signed URLs like gdirect/googleusercontent)
# - metadata_cache: 6 hour TTL for /vapi/search, /vapi/t, /vapi/g (no expiring signed URLs)
# - negative_cache: 45 sec TTL to prevent Retry-spam from triggering 429 bans
if TTLCache is not None:
    downloads_cache = TTLCache(maxsize=500, ttl=2700)
    metadata_cache = TTLCache(maxsize=1000, ttl=21600)
    negative_cache = TTLCache(maxsize=200, ttl=45)
else:
    class SimpleTTLCache(dict):
        def __init__(self, maxsize=500, ttl=2700):
            super().__init__()
            self._maxsize = maxsize
            self._ttl = ttl
            self._times = {}

        def __setitem__(self, key, value):
            if len(self) > self._maxsize:
                self.clear()
                self._times.clear()
            self._times[key] = time.time()
            super().__setitem__(key, value)

        def get(self, key, default=None):
            if key in self:
                if time.time() - self._times.get(key, 0) < self._ttl:
                    return self[key]
                del self[key]
                self._times.pop(key, None)
            return default

    downloads_cache = SimpleTTLCache(maxsize=500, ttl=2700)
    metadata_cache = SimpleTTLCache(maxsize=1000, ttl=21600)
    negative_cache = SimpleTTLCache(maxsize=200, ttl=45)

_session_cookies: Dict[str, str] = {}
_cookie_expiry: float = 0.0
_session_lock = asyncio.Lock()
_yupflix_dl_sem = asyncio.Semaphore(1)
_in_flight_downloads: Dict[str, asyncio.Future] = {}


async def _ensure_session(client: httpx.AsyncClient) -> Dict[str, str]:
    """Ensures a valid yf_pass cookie session exists."""
    global _session_cookies, _cookie_expiry
    now = time.time()
    if _session_cookies and now < _cookie_expiry:
        return _session_cookies

    async with _session_lock:
        if _session_cookies and now < _cookie_expiry:
            return _session_cookies

        try:
            # POST /enter to obtain yf_pass cookie
            resp = await client.post(
                f"{YUPFLIX_BASE_URL}/enter",
                headers={
                    **REQUEST_HEADERS,
                    "Origin": YUPFLIX_BASE_URL,
                    "Content-Type": "application/x-www-form-urlencoded",
                },
                follow_redirects=False,
                timeout=8.0,
            )
            cookies = dict(resp.cookies)
            if "yf_pass" in cookies:
                _session_cookies = cookies
                _cookie_expiry = now + (12 * 3600)  # Valid 12h
                logger.info("Yupflix session obtained successfully.")
            else:
                # Check Set-Cookie headers manually if needed
                for header_val in resp.headers.get_list("set-cookie"):
                    if "yf_pass=" in header_val:
                        match = re.search(r"yf_pass=([^;]+)", header_val)
                        if match:
                            _session_cookies = {"yf_pass": match.group(1)}
                            _cookie_expiry = now + (12 * 3600)
                            break
        except Exception as e:
            logger.error(f"Failed to obtain Yupflix session: {e}")

        return _session_cookies


async def search_yupflix(query: str, client: httpx.AsyncClient) -> List[Dict[str, Any]]:
    """Search Yupflix catalog by title or IMDb ID."""
    clean_q = query.strip()
    if not clean_q:
        return []

    cache_key = f"search:{clean_q}"
    cached = metadata_cache.get(cache_key)
    if cached is not None:
        return cached

    try:
        url = f"{YUPFLIX_BASE_URL}/vapi/search?q={clean_q}&page=1"
        resp = await client.get(url, headers=REQUEST_HEADERS, timeout=8.0)
        if resp.status_code == 200:
            data = resp.json()
            items = data.get("items", []) or []
            if items:
                metadata_cache[cache_key] = items
            return items
    except Exception as e:
        logger.error(f"Yupflix search error for '{query}': {e}")
    return []


async def _resolve_go_link(client: httpx.AsyncClient, option_k: str, cookies: Dict[str, str], is_direct: bool = True) -> Optional[str]:
    """Resolves the 302 redirect on /vapi/go to obtain the final R2 bucket or mirror URL."""
    try:
        mode_param = "&m=d" if is_direct else ""
        url = f"{YUPFLIX_BASE_URL}/vapi/go?k={option_k}{mode_param}"
        for attempt in range(3):
            resp = await client.get(
                url,
                headers=REQUEST_HEADERS,
                cookies=cookies,
                follow_redirects=False,
                timeout=8.0,
            )
            if resp.status_code in (301, 302, 303, 307, 308):
                return resp.headers.get("location")
            if resp.status_code == 429:
                await asyncio.sleep(0.8 * (attempt + 1))
                continue
            break
    except Exception as e:
        logger.debug(f"Failed to resolve go link: {e}")
    return None


async def _resolve_group_downloads(
    client: httpx.AsyncClient,
    group: Dict[str, Any],
    cookies: Dict[str, str],
    target_episode: Optional[int] = None,
    is_pack: bool = False,
    is_tv: bool = False,
) -> Optional[Dict[str, Any]]:
    """Resolves download links for a specific quality group, supporting both individual episodes and full season packs."""
    zip_list = group.get("zip") or []
    zip_entry = zip_list[0] if (is_pack and is_tv and isinstance(zip_list, list) and zip_list and zip_list[0].get("k")) else None
    group_k = zip_entry["k"] if zip_entry else group.get("k")
    if not group_k:
        return None

    try:
        # 1. Fetch group items (episodes / batch files) — cached 6h
        g_cache_key = f"group:{group_k}"
        g_data = metadata_cache.get(g_cache_key)
        if g_data is None:
            g_resp = await client.get(
                f"{YUPFLIX_BASE_URL}/vapi/g?k={group_k}",
                headers=REQUEST_HEADERS,
                timeout=8.0,
            )
            if g_resp.status_code != 200:
                return {"_error": f"/vapi/g HTTP {g_resp.status_code}: {g_resp.text[:150]}"}
            g_data = g_resp.json()
            if g_data.get("items"):
                metadata_cache[g_cache_key] = g_data

        items = g_data.get("items", [])
        if not items:
            return None

        head_text = group.get("head") or ""
        group_has_pack = (
            bool(zip_entry) or
            bool(g_data.get("zip")) or
            (len(items) == 1 and items[0].get("ep") is None) or
            any(w in head_text.lower() for w in ["complete", "pack", "zip", "batch", "all episode"])
        )

        # 2. Pick target item
        target_item = None
        if is_pack and is_tv:
            if group_has_pack:
                for it in items:
                    if it.get("ep") is None:
                        target_item = it
                        break
                if not target_item:
                    target_item = items[0]
            else:
                # Group is individual episodes only, not a season pack
                return None
        elif target_episode is not None and is_tv:
            for it in items:
                if it.get("ep") == target_episode:
                    target_item = it
                    break
            if not target_item:
                # Combined/multi-part episode (e.g. E01-E02) where Yupflix sets ep=None between prev_ep and next_ep
                for idx, it in enumerate(items):
                    if it.get("ep") is not None:
                        continue
                    prev_ep = next((items[j].get("ep") for j in range(idx - 1, -1, -1) if isinstance(items[j].get("ep"), int)), 0)
                    next_ep = next((items[j].get("ep") for j in range(idx + 1, len(items)) if isinstance(items[j].get("ep"), int)), None)
                    if next_ep is not None and prev_ep < target_episode < next_ep:
                        target_item = it
                        break
            if not target_item:
                # If season only exists as a Complete Pack
                if group_has_pack and len(items) == 1:
                    target_item = items[0]
                else:
                    return None
        else:
            target_item = items[0]

        if not target_item:
            return None

        hosts = target_item.get("hosts", [])
        if not hosts:
            return None

        # 3. Find hosts: try vcloud first (resumable R2/pixeldrain), then gdirect, then any remaining hosts
        host_dict = {h.get("id"): h.get("k") for h in hosts if h.get("id") and h.get("k")}
        candidate_host_keys = []
        for preferred in ("vcloud", "gdirect"):
            if preferred in host_dict:
                candidate_host_keys.append(host_dict[preferred])
        for hid, hk in host_dict.items():
            if hid not in ("vcloud", "gdirect"):
                candidate_host_keys.append(hk)

        dl_data = {}
        resolved_options = []
        last_dl_error = None
        for host_k in candidate_host_keys:
            dl_resp = None
            for attempt in range(3):
                dl_resp = await client.get(
                    f"{YUPFLIX_BASE_URL}/vapi/dl?k={host_k}",
                    headers=REQUEST_HEADERS,
                    cookies=cookies,
                    timeout=8.0,
                )
                if dl_resp.status_code != 429:
                    break
                await asyncio.sleep(0.7 * (attempt + 1))

            if not dl_resp or dl_resp.status_code != 200:
                if dl_resp is not None:
                    last_dl_error = f"/vapi/dl HTTP {dl_resp.status_code}: {dl_resp.text[:150]}"
                continue

            dl_data = dl_resp.json()
            raw_options = dl_data.get("options", [])
            if not raw_options:
                continue

            # 4. Resolve direct and mirror links
            resolved_options = []
            for opt in raw_options:
                opt_id = opt.get("id")
                opt_name = opt.get("name")
                opt_kind = opt.get("kind")
                opt_k = opt.get("k")
                if not opt_k:
                    continue

                is_direct = (opt_kind == "direct")
                final_url = await _resolve_go_link(client, opt_k, cookies, is_direct=is_direct)
                if final_url:
                    resolved_options.append({
                        "id": opt_id,
                        "name": opt_name,
                        "kind": opt_kind,
                        "url": final_url,
                    })

            if resolved_options:
                break

        if not resolved_options:
            return {"_error": last_dl_error or "No downloadable options resolved from /vapi/go"}

        return {
            "head": f"{group.get('head')} ({zip_entry.get('label')})" if zip_entry and zip_entry.get("label") else group.get("head"),
            "quality": group.get("quality") or "HD",
            "size": (dl_data.get("size") or zip_entry.get("label") or group.get("size") or "") if zip_entry else (group.get("size") or dl_data.get("size") or ""),
            "file": dl_data.get("file") or "",
            "season": group.get("season") if is_tv else None,
            "episode": (target_item.get("ep") if target_item.get("ep") is not None else target_episode) if is_tv else None,
            "is_pack": (group_has_pack or (target_item.get("ep") is None and len(items) == 1)) if is_tv else False,
            "options": resolved_options,
        }
    except Exception as e:
        logger.error(f"Error resolving group downloads: {e}")
        return None


async def _fetch_yupflix_downloads(
    tmdb_id: str,
    media_type: str = "movie",
    imdb_id: Optional[str] = None,
    title: Optional[str] = None,
    year: Optional[str] = None,
    season: int = 1,
    episode: int = 1,
    pack: bool = False,
) -> Dict[str, Any]:
    cache_key = f"{media_type}_{tmdb_id}_{season}_{episode}_{pack}"
    is_tv = (media_type == "tv")
    limits = httpx.Limits(max_keepalive_connections=20, max_connections=40)
    async with httpx.AsyncClient(limits=limits, timeout=12.0) as client:
        cookies = await _ensure_session(client)

        # 1. Search candidate items (exact IMDb ID match only; no title fallback)
        items = []
        if imdb_id:
            raw_items = await search_yupflix(imdb_id, client)
            # Only keep exact IMDb ID matches
            items = [it for it in raw_items if it.get("imdb") == imdb_id]

        if not items:
            reason = (
                "Missing imdb_id from TMDB external_ids"
                if not imdb_id else
                f"Upstream /vapi/search returned 0 exact matches for imdb_id={imdb_id}"
            )
            resp = {
                "success": False,
                "message": "No direct download releases found for this title.",
                "reason": reason,
                "downloads": [],
            }
            negative_cache[cache_key] = resp
            return resp

        # 2. Pick best match, accounting for season in search items
        target_item = items[0]
        seasons_in_items = []
        for it in items:
            if it.get("season") and str(it.get("season")).isdigit():
                seasons_in_items.append(int(it.get("season")))

        if is_tv and season:
            for it in items:
                if str(it.get("season")) == str(season):
                    target_item = it
                    break
        elif imdb_id:
            for it in items:
                if it.get("imdb") == imdb_id:
                    target_item = it
                    break

        yup_id = target_item.get("id")
        if not yup_id:
            return {
                "success": False,
                "message": "Invalid release item ID.",
                "downloads": [],
            }

        # 3. Fetch title detail and quality groups (cached 6h)
        t_cache_key = f"title:{yup_id}"
        t_data = metadata_cache.get(t_cache_key)
        if t_data is None:
            t_resp = await client.get(
                f"{YUPFLIX_BASE_URL}/vapi/t?c={yup_id}",
                headers=REQUEST_HEADERS,
                timeout=8.0,
            )
            if t_resp.status_code != 200:
                return {
                    "success": False,
                    "message": "Could not retrieve title details.",
                    "reason": f"Upstream /vapi/t HTTP {t_resp.status_code}: {t_resp.text[:150]}",
                    "downloads": [],
                }
            t_data = t_resp.json()
            if t_data.get("groups"):
                metadata_cache[t_cache_key] = t_data

        groups = t_data.get("groups", [])
        if not groups:
            return {
                "success": False,
                "message": "No download groups available for this title.",
                "downloads": [],
            }

        # Determine available seasons across groups and items
        seasons_in_groups = [g.get("season") for g in groups if g.get("season") is not None]
        available_seasons = sorted(list(set(seasons_in_groups + seasons_in_items)))
        if not available_seasons and is_tv:
            available_seasons = [season or 1]

        # 4. Filter groups for TV Series if season is specified
        candidate_groups = groups
        if is_tv and season:
            season_groups = [g for g in groups if g.get("season") == season]
            if season_groups:
                candidate_groups = season_groups

        # 5. Resolve download groups via global semaphore to avoid Cloudflare 429 rate-limits across all users
        async def _bounded_resolve(g):
            async with _yupflix_dl_sem:
                res = await _resolve_group_downloads(
                    client=client,
                    group=g,
                    cookies=cookies,
                    target_episode=episode if (is_tv and not pack) else None,
                    is_pack=pack if is_tv else False,
                    is_tv=is_tv,
                )
                await asyncio.sleep(0.15)
                return res

        tasks = [_bounded_resolve(g) for g in candidate_groups[:6]]
        results = await asyncio.gather(*tasks, return_exceptions=True)

        valid_downloads = [r for r in results if isinstance(r, dict) and r.get("options")]

        if not valid_downloads:
            group_errors = list(dict.fromkeys(
                r["_error"] for r in results if isinstance(r, dict) and r.get("_error")
            ))
            error_msg = (
                f"Full Season Pack is not available for Season {season}. Please choose an individual episode to download."
                if (is_tv and pack) else
                f"Could not resolve active direct download links for Season {season} Episode {episode}."
                if is_tv else
                "Could not resolve active direct download links at this moment."
            )
            resp = {
                "success": False,
                "message": error_msg,
                "reason": " | ".join(group_errors) if group_errors else "No matching episode or pack found in upstream groups",
                "season": season if is_tv else None,
                "episode": ("pack" if pack else episode) if is_tv else None,
                "is_pack": pack if is_tv else False,
                "available_seasons": available_seasons if is_tv else [],
                "downloads": [],
            }
            negative_cache[cache_key] = resp
            return resp

        response_data = {
            "success": True,
            "title": t_data.get("title") or target_item.get("title") or title,
            "year": t_data.get("year") or target_item.get("year"),
            "media_type": "tv" if is_tv else "movie",
            "season": season if is_tv else None,
            "episode": ("pack" if pack else episode) if is_tv else None,
            "is_pack": (pack or any(d.get("is_pack") for d in valid_downloads)) if is_tv else False,
            "available_seasons": available_seasons if is_tv else [],
            "downloads": valid_downloads,
        }

        # Cache valid response
        downloads_cache[cache_key] = response_data
        return response_data


async def get_yupflix_downloads(
    tmdb_id: str,
    media_type: str = "movie",
    imdb_id: Optional[str] = None,
    title: Optional[str] = None,
    year: Optional[str] = None,
    season: int = 1,
    episode: int = 1,
    pack: bool = False,
) -> Dict[str, Any]:
    """
    Main resolver for direct cloud downloads with singleflight deduplication.
    """
    cache_key = f"{media_type}_{tmdb_id}_{season}_{episode}_{pack}"
    cached = downloads_cache.get(cache_key)
    if cached:
        return cached

    neg_cached = negative_cache.get(cache_key)
    if neg_cached:
        return neg_cached

    in_flight = _in_flight_downloads.get(cache_key)
    if in_flight is not None and not in_flight.done():
        return await asyncio.shield(in_flight)

    task = asyncio.create_task(
        _fetch_yupflix_downloads(
            tmdb_id=tmdb_id,
            media_type=media_type,
            imdb_id=imdb_id,
            title=title,
            year=year,
            season=season,
            episode=episode,
            pack=pack,
        )
    )
    _in_flight_downloads[cache_key] = task
    try:
        return await asyncio.shield(task)
    finally:
        if _in_flight_downloads.get(cache_key) is task:
            _in_flight_downloads.pop(cache_key, None)
