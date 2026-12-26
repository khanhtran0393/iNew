"""
Web Image Search Service - Fetches real images from search engines (Bing, DuckDuckGo, Google)
for editorial/news content.
"""
import asyncio
import logging
import re
import urllib.parse
from typing import List, Dict, Any, Optional
import httpx
from bs4 import BeautifulSoup

from app.config import settings

logger = logging.getLogger("ak_news.web_image_search")

# Search engine configurations
SEARCH_ENGINES = {
    "bing": {
        "url": "https://www.bing.com/images/search",
        "params": {"q": "{query}", "form": "HDRSC2", "first": "1", "count": "20"},
        "headers": {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
            "Accept-Language": "vi-VN,vi;q=0.9,en-US;q=0.8,en;q=0.7",
        }
    },
    "duckduckgo": {
        "url": "https://duckduckgo.com/",
        "params": {"q": "{query}", "t": "h_", "iax": "images", "ia": "images"},
        "headers": {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
        }
    },
    "google": {
        "url": "https://www.google.com/search",
        "params": {"q": "{query}", "tbm": "isch", "hl": "vi"},
        "headers": {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
        }
    }
}


class ImageSearchUnavailable(Exception):
    def __init__(self, engine: str, code: str, message: str, http_status: Optional[int] = None):
        super().__init__(message)
        self.detail = {"engine": engine, "code": code, "message": message}
        if http_status is not None:
            self.detail["http_status"] = http_status


def _is_http_url(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    parsed = urllib.parse.urlparse(value)
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


def _is_explicit_no_results(soup: BeautifulSoup) -> bool:
    return bool(re.search(
        r"no (?:image )?results (?:found|for)|couldn't find any results|did not match any documents|"
        r"không tìm thấy (?:hình ảnh|ảnh|kết quả)|không có kết quả (?:nào|phù hợp)",
        soup.get_text(" ", strip=True), re.I,
    ))


async def _duckduckgo_json_images(client, response, query: str, headers, max_results: int):
    # DuckDuckGo's page loads images from its public JSON endpoint rather than
    # embedding image tiles in the initial HTML. Keep its query token and cookies
    # in this request only; never log them or attempt a verification challenge.
    token = re.search(r"\bvqd\s*=\s*['\"]([^'\"]+)['\"]", response.text)
    if token is None:
        token = re.search(r"\bvqd=([A-Za-z0-9_-]+)", response.text)
    if token is None:
        raise ImageSearchUnavailable("duckduckgo", "unexpected_response",
                                     "DuckDuckGo chưa cung cấp mã truy vấn ảnh hợp lệ.")
    image_response = await client.get(
        "https://duckduckgo.com/i.js",
        params={"l": "wt-wt", "o": "json", "q": query, "vqd": token.group(1), "f": ",,,", "p": "1"},
        headers={**headers, "Referer": str(response.url), "Accept": "application/json"},
    )
    try:
        payload = image_response.json()
    except ValueError:
        payload = None
    if isinstance(payload, dict) and (payload.get("challenge") or
            str(payload.get("response_type", "")).endswith("challenge")):
        raise ImageSearchUnavailable("duckduckgo", "verification_required",
                                     "DuckDuckGo yêu cầu xác minh trên trang của họ; iNew chưa lấy được ảnh.",
                                     image_response.status_code)
    if image_response.status_code != 200:
        raise ImageSearchUnavailable("duckduckgo", "http_error",
                                     "DuckDuckGo chưa trả danh sách ảnh.", image_response.status_code)
    if not isinstance(payload, dict) or not isinstance(payload.get("results"), list):
        raise ImageSearchUnavailable("duckduckgo", "unexpected_response",
                                     "DuckDuckGo trả dữ liệu chưa có danh sách ảnh hợp lệ.")
    results = []
    seen = set()
    for item in payload["results"]:
        if not isinstance(item, dict) or not _is_http_url(item.get("image")) or item["image"] in seen:
            continue
        seen.add(item["image"])
        results.append({
            "image_url": item["image"],
            "thumbnail_url": item.get("thumbnail") if _is_http_url(item.get("thumbnail")) else item["image"],
            "title": item.get("title") if isinstance(item.get("title"), str) else "",
            "source_url": item.get("url") if _is_http_url(item.get("url")) else "",
            "source_engine": "duckduckgo",
            "width": item.get("width") if isinstance(item.get("width"), int) else None,
            "height": item.get("height") if isinstance(item.get("height"), int) else None,
        })
        if len(results) >= max_results:
            break
    if payload["results"] and not results:
        raise ImageSearchUnavailable("duckduckgo", "unexpected_response",
                                     "DuckDuckGo chưa trả đường dẫn ảnh hợp lệ.")
    return results


async def search_web_images(query: str, engine: str = "bing", max_results: int = 20,
                            engine_errors: Optional[List[Dict[str, Any]]] = None) -> List[Dict[str, Any]]:
    """Return images; optional diagnostics distinguish unavailable providers from no matches."""
    try:
        if engine not in SEARCH_ENGINES:
            raise ImageSearchUnavailable(engine, "invalid_engine", "Nguồn tìm ảnh không được hỗ trợ.")
        if not query.strip():
            return []
        max_results = max(1, min(100, int(max_results)))
        config = SEARCH_ENGINES[engine]
        params = {k: v.replace("{query}", query.strip()) for k, v in config["params"].items()}
        async with asyncio.timeout(30.0), httpx.AsyncClient(timeout=30.0, follow_redirects=True) as client:
            # Bing occasionally serves a valid 200 page that contains a
            # transient "no results" shell while the next result page has
            # real image tiles. Retry only the provider page offset; every
            # returned URL still comes from Bing HTML and is validated again
            # by the downloader before it can be written to disk.
            attempts = 3 if engine == "bing" else 1
            for attempt in range(attempts):
                request_params = dict(params)
                if engine == "bing" and attempt:
                    count = max(20, int(request_params.get("count", 20)))
                    request_params["first"] = str(1 + attempt * count)
                    request_params["count"] = str(count)
                response = await client.get(config["url"], params=request_params, headers=config["headers"])
                if response.status_code != 200:
                    if attempt + 1 < attempts:
                        continue
                    raise ImageSearchUnavailable(engine, "http_error", "Nguồn tìm ảnh chưa trả kết quả.",
                                                 response.status_code)
                soup = BeautifulSoup(response.text, "html.parser")
                if soup.select('form[action*="anomaly"], #captcha-form, form[action*="/sorry/"]'):
                    raise ImageSearchUnavailable(engine, "verification_required",
                                                 "Nguồn tìm ảnh yêu cầu xác minh trên trang của họ; iNew chưa lấy được ảnh.")
                if engine == "google" and soup.select('a[href*="/httpservice/retry/enablejs"]'):
                    raise ImageSearchUnavailable(engine, "javascript_required",
                                                 "Google yêu cầu trình duyệt chạy JavaScript; iNew chưa nhận được danh sách ảnh.")
                results = parse_image_results(response.text, engine, max_results)
                if results:
                    return results
                if engine == "duckduckgo":
                    return await _duckduckgo_json_images(client, response, query.strip(), config["headers"], max_results)
                if engine == "bing" and attempt + 1 < attempts:
                    continue
                if _is_explicit_no_results(soup):
                    return []
                raise ImageSearchUnavailable(engine, "unexpected_response",
                                             "Nguồn tìm ảnh trả trang chưa có danh sách ảnh; chưa xác nhận được kết quả tìm kiếm.")
    except (asyncio.TimeoutError, httpx.TimeoutException):
        error = ImageSearchUnavailable(engine, "timeout", "Nguồn tìm ảnh phản hồi quá lâu. Hãy thử lại sau.")
    except httpx.RequestError:
        error = ImageSearchUnavailable(engine, "connection_error", "Chưa kết nối được nguồn tìm ảnh. Hãy thử lại sau.")
    except ImageSearchUnavailable as exc:
        error = exc
    except Exception:
        error = ImageSearchUnavailable(engine, "search_error", "Chưa xử lý được phản hồi từ nguồn tìm ảnh.")
    logger.warning("Image search unavailable: engine=%s code=%s", engine, error.detail["code"])
    if engine_errors is not None:
        engine_errors.append(error.detail)
    return []


def parse_image_results(html: str, engine: str, max_results: int) -> List[Dict[str, Any]]:
    """Parse HTML response from search engine to extract image URLs and metadata."""
    soup = BeautifulSoup(html, "html.parser")
    results = []
    
    if engine == "bing":
        results = parse_bing_images(soup, max_results)
    elif engine == "duckduckgo":
        results = parse_duckduckgo_images(soup, max_results)
    elif engine == "google":
        results = parse_google_images(soup, max_results)
    
    return results[:max_results]


def parse_bing_images(soup: BeautifulSoup, max_results: int) -> List[Dict[str, Any]]:
    """Parse Bing Images search results with HD resolution recovery."""
    results = []
    seen = set()

    # 1. Parse high-resolution image details from iusc JSON data
    for a in soup.select("a.iusc"):
        try:
            m_raw = a.get("m")
            if m_raw:
                import json
                m_data = json.loads(m_raw)
                murl = m_data.get("murl")
                if murl and murl.startswith("http") and murl not in seen:
                    seen.add(murl)
                    results.append({
                        "image_url": murl,
                        "thumbnail_url": m_data.get("turl") or murl,
                        "title": m_data.get("t") or a.get("aria-label") or "",
                        "source_url": m_data.get("purl") or "",
                        "source_engine": "bing",
                        "width": m_data.get("width"),
                        "height": m_data.get("height")
                    })
                    if len(results) >= max_results:
                        return results
        except Exception:
            continue

    # 2. Fallback to image tag inspection
    img_elements = soup.select("img.mimg, .iusc, .imgpt")
    for elem in img_elements:
        try:
            img_url = elem.get("data-src") or elem.get("src") or elem.get("data-srcset", "").split()[0]
            thumb_url = elem.get("src") or elem.get("data-src")
            title = elem.get("alt") or elem.get("title") or ""
            parent_link = elem.find_parent("a")
            source_url = parent_link.get("href") if parent_link else ""

            if img_url and img_url.startswith("http") and img_url not in seen:
                seen.add(img_url)
                results.append({
                    "image_url": img_url,
                    "thumbnail_url": thumb_url or img_url,
                    "title": title,
                    "source_url": source_url,
                    "source_engine": "bing",
                    "width": None,
                    "height": None
                })
                if len(results) >= max_results:
                    break
        except Exception:
            continue

    return results


def parse_duckduckgo_images(soup: BeautifulSoup, max_results: int) -> List[Dict[str, Any]]:
    """Parse DuckDuckGo Images search results."""
    results = []
    
    # DuckDuckGo uses different structure
    img_elements = soup.select(".tile--img__img, .image__img, img.tile--img__img")
    
    for elem in img_elements[:max_results]:
        try:
            img_url = elem.get("data-src") or elem.get("src") or ""
            thumb_url = elem.get("src") or ""
            title = elem.get("alt") or ""
            
            parent_link = elem.find_parent("a", class_="image__link")
            source_url = parent_link.get("href") if parent_link else ""
            
            if img_url and img_url.startswith("http"):
                results.append({
                    "image_url": img_url,
                    "thumbnail_url": thumb_url or img_url,
                    "title": title,
                    "source_url": source_url,
                    "source_engine": "duckduckgo",
                    "width": None,
                    "height": None
                })
        except Exception:
            continue
    
    return results


def parse_google_images(soup: BeautifulSoup, max_results: int) -> List[Dict[str, Any]]:
    """Parse Google Images search results."""
    results = []
    
    # Google Images uses specific structure
    # Look for image containers
    img_containers = soup.select(".rg_i, .isv-r, [data-ri]")
    
    for container in img_containers[:max_results]:
        try:
            # Google often puts data in JSON within the element
            img_elem = container.select_one("img")
            if img_elem:
                img_url = img_elem.get("data-src") or img_elem.get("src") or ""
                thumb_url = img_elem.get("src") or ""
                title = img_elem.get("alt") or ""
                
                parent_link = container.find_parent("a")
                source_url = parent_link.get("href") if parent_link else ""
                
                if img_url and img_url.startswith("http"):
                    results.append({
                        "image_url": img_url,
                        "thumbnail_url": thumb_url or img_url,
                        "title": title,
                        "source_url": source_url,
                        "source_engine": "google",
                        "width": None,
                        "height": None
                    })
        except Exception:
            continue
    
    return results


async def search_images_multi_engine(query: str, engines: List[str] = None, max_results: int = 20,
                                     engine_errors: Optional[List[Dict[str, Any]]] = None) -> List[Dict[str, Any]]:
    """Merge actual engine results, retaining optional per-engine failure diagnostics."""
    if engines is None:
        engines = ["bing", "duckduckgo"]
    engines = list(dict.fromkeys(engines))
    diagnostics = [] if engine_errors is None else engine_errors
    all_results = await asyncio.gather(*[
        search_web_images(query, engine, max_results, engine_errors=diagnostics) for engine in engines
    ])
    seen_urls = set()
    merged = []
    for engine_results in all_results:
        for result in engine_results:
            url = result.get("image_url", "")
            if url and url not in seen_urls:
                seen_urls.add(url)
                merged.append(result)
    return merged[:max_results]


async def download_image(url: str, output_path: str) -> bool:
    """
    Download an image from URL and save to disk.
    Returns True on success.
    """
    from pathlib import Path
    import tempfile
    from PIL import Image
    from app.services.media_fetcher import download_image_to_disk, MAX_IMAGE_BYTES

    try:
        out_path = Path(output_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        # The collector's downloader validates every redirect and bounds the
        # streamed body. Use a distinct staging directory per request so failed
        # or overlapping downloads cannot replace an existing valid media file.
        with tempfile.TemporaryDirectory(prefix=".image_download_", dir=out_path.parent) as staging_dir:
            staged = Path(staging_dir) / "image"
            if not await download_image_to_disk(url, staged, max_bytes=MAX_IMAGE_BYTES):
                return False
            # Fully decode before publishing: a successful HTTP response or a
            # recognizable header alone does not prove the file is an image.
            with Image.open(staged) as image:
                image.load()
            staged.replace(out_path)
            return True
    except Exception as e:
        logger.error("Web image download failed (%s).", type(e).__name__)
    return False
