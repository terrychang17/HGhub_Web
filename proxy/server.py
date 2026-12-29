#!/usr/bin/env python3
"""HGhub playback parse proxy (学长香港服务器, 8080 端口).

Pure Python 3 stdlib, no third-party dependencies.

Why this exists
---------------
The old playback endpoint GET /api/videos/:id/play now returns an empty
video_url. The current upstream flow is:

    POST https://huangguoai.com/api/videos/:id/episodes/:ep/playback
    Content-Type: application/json
    Body: {}          <- must be an EMPTY JSON object; sending id/ep in the
                        body makes upstream answer {"status":0,"msg":"播放参数无效"}

On success data.streams.main is the HLS manifest URL, data.cdn.authKey is
"x-cdn-auth", manifest_method is "GET". The manifest is AES-128 encrypted
(16-byte key). The manifest lives on yd-lphu-long.hzjvlo.cn while the key
and .ts segments live on tp4.drleao.cn (HEVC: tp8.drleao.cn), so a browser
that cannot reach those CDN domains cannot play even though the API works.

This proxy therefore does two things:
  1. POST /api/play -- calls upstream playback server-side and returns data.
  2. GET  /proxy?url=... -- fetches a manifest / key / segment server-side
     and relays it with CORS headers, so the client only talks to this host.

Run on your own server (YOUR_SERVER_IP) on port 8080. Do NOT touch the
Xray VLESS listener on port 80 or the mtg MTProto listener on port 443.

Endpoints (与部署版一致，2026-11-10 实测)
---------
  GET  /health            -> {"status": "ok"}（部署版返回纯文本 ok，本版返回
                             JSON，二者都被 /health 检查接受）
  POST /api/play          {"id": 12, "ep": 1} -> 上游 playback 的完整响应
                             （含 data.streams / data.cdn / data.manifest_method，
                             原样返回，不拆包）
  POST /api/missav/play   {"url": "https://missav.ai/..."} -> 還原雲端影片
                             的 HLS 地址，並回傳 data.streams.main
  GET  /proxy/m3u8?url=<完整地址>  代理拉 HLS 清单
  GET  /proxy/key?url=<完整地址>   代理拉 AES-128 密钥（16 字节）
  GET  /proxy/ts?url=<完整地址>    代理拉 .ts 分片
  GET  /proxy?url=<完整地址>       以上三者的统一入口（兼容别名）
     全部带 Access-Control-Allow-Origin: *；只放行白名单域名
"""

import html as _html
import json
import logging
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HOST = os.environ.get("HOST", "0.0.0.0")
PORT = int(os.environ.get("PORT", "8080"))

UPSTREAM = "https://huangguoai.com"
USER_AGENT = "Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 Chrome/120 Mobile Safari/537.36"

# Only these hosts may be relayed through /proxy.
ALLOWED_HOSTS = {
    "huangguoai.com",
    "huangguoai.ai",
    "pic.drleao.cn",
    "pic.hfdqcn.cn",
    "pic.xafakw.cn",
    "yd-lphu-long.hzjvlo.cn",
    "yd-lphu-hls.bustvg.cn",
    "tp1.drleao.cn",
    "tp4.drleao.cn",
    "tp8.drleao.cn",
    "tp2.hfdqcn.cn",
    "tp1.xafakw.cn",
    "tp2.xafakw.cn",
}
ALLOWED_SUFFIXES = (".hzjvlo.cn", ".drleao.cn", ".bustvg.cn", ".hfdqcn.cn", ".xafakw.cn")
DYNAMIC_HOSTS = set()

# MissAV 頁面與 HLS 務必分開白名單。預設沿用參考專案的 missav.ai，
# 也可透過環境變數加入鏡像網域，例如 MISSAV_DOMAINS=missav.ai,missav.com。
MISSAV_PAGE_HOSTS = {
    h.strip().lower().lstrip(".")
    for h in os.environ.get(
        "MISSAV_DOMAINS", "missav.ai,missav.ws,missav.live,missav.com,missav123.com"
    ).split(",")
    if h.strip()
}
MISSAV_FALLBACK_HOSTS = [
    h.strip().lower().lstrip(".")
    for h in os.environ.get("MISSAV_FALLBACK_DOMAINS", "missav.live").split(",")
    if h.strip()
]
MISSAV_STREAM_HOST = os.environ.get("MISSAV_STREAM_HOST", "surrit.com").strip().lower().lstrip(".")

# 只拒絕請求網址中出現的 token；MissAV 頁面回應裡的 token 仍需解析。
MISSAV_TOKEN_URL_RE = re.compile(r"m3u8\|[^/\s]+?\|com\|surrit\|https\|video", re.IGNORECASE)


def _is_missav_token_url(url: str) -> bool:
    decoded = urllib.parse.unquote(url or "")
    return bool(MISSAV_TOKEN_URL_RE.search(decoded))


def _is_missav_page_host(host: str) -> bool:
    host = (host or "").lower().rstrip(".")
    return any(host == domain or host.endswith("." + domain) for domain in MISSAV_PAGE_HOSTS)


def _is_missav_stream_host(host: str) -> bool:
    host = (host or "").lower().rstrip(".")
    return host == MISSAV_STREAM_HOST or host.endswith("." + MISSAV_STREAM_HOST)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=[logging.StreamHandler()],
)
log = logging.getLogger("hghub-proxy")


def _host_allowed(host: str) -> bool:
    host = (host or "").lower().rstrip(".")
    return (_is_missav_stream_host(host) or host in ALLOWED_HOSTS
            or host in DYNAMIC_HOSTS or host.endswith(ALLOWED_SUFFIXES))


def _learn_hosts(text: str) -> None:
    for m in re.findall(r'https?://([A-Za-z0-9.-]+)', text or ""):
        h = m.lower()
        if h and h not in ("127.0.0.1", "localhost") and len(DYNAMIC_HOSTS) < 200:
            DYNAMIC_HOSTS.add(h)


def _rewrite_m3u8(body: bytes, base_url: str) -> bytes:
    """Rewrite key, map, variant playlist, and segment URLs in m3u8 to local /proxy/* routes."""
    text = body.decode("utf-8", "replace")
    out = []
    for line in text.splitlines():
        s = line.strip()
        if not s:
            out.append(line)
            continue
        if s.startswith("#"):
            if 'URI="' in line:
                route = "/proxy/key" if s.startswith("#EXT-X-KEY") else "/proxy/ts"
                line = re.sub(
                    r'URI="([^"]+)"',
                    lambda m: f'URI="{route}?url={urllib.parse.quote(urllib.parse.urljoin(base_url, m.group(1)), safe="")}"',
                    line,
                )
            out.append(line)
            continue
        abs_url = urllib.parse.urljoin(base_url, s)
        route = "/proxy/m3u8" if urllib.parse.urlsplit(abs_url).path.lower().endswith(".m3u8") else "/proxy/ts"
        out.append(f"{route}?url={urllib.parse.quote(abs_url, safe='')}")
    return ("\n".join(out) + ("\n" if text.endswith("\n") else "")).encode("utf-8")


class _RedirectHostFilter(urllib.request.HTTPRedirectHandler):
    """Replay redirects only when the destination host passes the same policy."""

    def __init__(self, host_predicate):
        self._host_predicate = host_predicate

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        destination = urllib.parse.urljoin(req.full_url, newurl)
        host = urllib.parse.urlparse(destination).hostname or ""
        if not self._host_predicate(host):
            raise urllib.error.URLError("redirect host not allowed")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _fetch(url: str, data: bytes | None = None, headers: dict | None = None,
           timeout: int = 20, allowed_host=None) -> tuple[int, bytes, str]:
    req = urllib.request.Request(url, data=data, method="POST" if data is not None else "GET")
    req.add_header("User-Agent", USER_AGENT)
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        if allowed_host:
            opener = urllib.request.build_opener(_RedirectHostFilter(allowed_host))
            with opener.open(req, timeout=timeout) as resp:
                return resp.status, resp.read(), resp.headers.get_content_type()
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read(), resp.headers.get_content_type()
    except urllib.error.HTTPError as e:
        return e.code, e.read(), "text/plain"
    except urllib.error.URLError as e:
        if "redirect host not allowed" in str(e.reason):
            log.warning("Blocked redirect for %s: %s", url, e.reason)
            return 403, b"redirect host not allowed", "text/plain"
        log.warning("Upstream request failed for %s: %s", url, e.reason)
        return 502, b"", "text/plain"
    except (TimeoutError, OSError) as e:
        log.warning("Upstream request error for %s: %s", url, e)
        return 502, b"", "text/plain"


def _base36(n: int) -> str:
    chars = "0123456789abcdefghijklmnopqrstuvwxyz"
    if n < 36:
        return chars[n]
    out = []
    while n:
        n, r = divmod(n, 36)
        out.append(chars[r])
    return "".join(reversed(out))


def _unpack_packer_source(html_text: str):
    """Unpack Dean Edwards p,a,c,k,e,d block containing the MissAV playlist URL."""
    pattern = re.compile(
        r"\}\('([^']+)',\s*(\d+),\s*(\d+),\s*'([^']*)'\.split\('\|'\)",
        re.DOTALL,
    )
    for m in pattern.finditer(html_text or ""):
        payload, base_s, count_s, words_s = m.group(1), m.group(2), m.group(3), m.group(4)
        if "surrit" not in words_s or "playlist" not in words_s:
            continue
        base = int(base_s)
        count = int(count_s)
        words = words_s.split("|")
        mapping = {}
        for i in range(count):
            key = _base36(i) if base <= 36 else str(i)
            mapping[key] = words[i] if i < len(words) and words[i] else key
        unpacked = re.sub(r"\b[0-9a-zA-Z]+\b", lambda mm: mapping.get(mm.group(0), mm.group(0)), payload)
        src_m = re.search(r"source\s*=\s*\\?'(https?://[^'\\]+/playlist\.m3u8)\\?'", unpacked)
        if src_m:
            return src_m.group(1)
    return None


def _extract_missav_uuid(html_text: str):
    """還原參考專案 configs.py 中 m3u8|<五段 UUID>|com|surrit|https|video 的編碼。"""
    match = re.search(
        r"m3u8\|([a-f0-9|]+)\|com\|surrit\|https\|video",
        html_text or "", re.IGNORECASE,
    )
    if not match:
        return None
    parts = match.group(1).split("|")
    if len(parts) != 5 or any(not re.fullmatch(r"[a-f0-9]+", part, re.IGNORECASE) for part in parts):
        return None
    uuid = "-".join(reversed(parts)).lower()
    if not re.fullmatch(
        r"[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}", uuid
    ):
        return None
    return uuid


def _choose_missav_playlist(playlist_text: str, playlist_url: str):
    """依照參考專案，選 BANDWIDTH 最大者；屬性順序與相對 URI 都要支援。"""
    lines = [line.strip() for line in (playlist_text or "").splitlines()]
    best_url = None
    best_bandwidth = -1
    for index, line in enumerate(lines):
        if not line.startswith("#EXT-X-STREAM-INF:"):
            continue
        attrs = {
            key.upper(): value
            for key, value in re.findall(r'([A-Z0-9-]+)=("[^"]*"|[^,]*)', line, re.IGNORECASE)
        }
        try:
            bandwidth = int(attrs.get("BANDWIDTH", "0"))
        except ValueError:
            bandwidth = 0
        uri = next((item for item in lines[index + 1:] if item and not item.startswith("#")), "")
        if not uri:
            continue
        absolute = urllib.parse.urljoin(playlist_url, uri)
        if not _is_missav_stream_host(urllib.parse.urlparse(absolute).hostname or ""):
            continue
        if bandwidth > best_bandwidth:
            best_bandwidth = bandwidth
            best_url = absolute
    if best_url:
        return best_url
    # 少數頁面直接回傳媒體清單，而非多重畫質主清單。
    if "#EXTINF:" in playlist_text or "#EXT-X-TARGETDURATION:" in playlist_text:
        return playlist_url
    return None


def _fetch_missav_page(page_url: str, parsed):
    """Fetch a MissAV video page; on HTTP 403, retry the same path on fallback mirrors."""
    status, body, _ = _fetch(
        page_url, timeout=25, allowed_host=_is_missav_page_host,
    )
    if status != 403:
        return status, body, parsed

    current_host = (parsed.hostname or "").lower().rstrip(".")
    for fb_host in MISSAV_FALLBACK_HOSTS:
        if fb_host == current_host or not _is_missav_page_host(fb_host):
            continue
        fb_url = urllib.parse.urlunparse(
            (parsed.scheme, fb_host, parsed.path, parsed.params, parsed.query, "")
        )
        log.warning("MissAV page %s returned 403; trying mirror %s", current_host, fb_host)
        fb_status, fb_body, _ = _fetch(
            fb_url, timeout=25, allowed_host=_is_missav_page_host,
        )
        if fb_status == 200:
            return fb_status, fb_body, urllib.parse.urlparse(fb_url)
        status, body = fb_status, fb_body
    return status, body, parsed


MISSAV_SORT_PATHS = {
    "new": "new",
    "today-hot": "today-hot",
    "weekly-hot": "weekly-hot",
    "monthly-hot": "monthly-hot",
    "uncensored": "uncensored-leak",
    "uncensored-leak": "uncensored-leak",
}

MISSAV_CARD_RE = re.compile(
    r'<a[^>]+href="(https?://[^"]+?)"[^>]*>(?:(?!</a>)[\s\S]){0,1500}?'
    r'data-src="(https?://[^"]+/cover-[a-z]\.(?:jpg|jpeg|webp))"(?:(?!</a>)[\s\S]){0,400}?'
    r'alt="([^"]*)"',
    re.IGNORECASE,
)


def _parse_missav_cards(html_text: str) -> list[dict]:
    items = []
    seen = set()
    for url, cover, raw_title in MISSAV_CARD_RE.findall(html_text or ""):
        u = _html.unescape(url).strip()
        if u in seen:
            continue
        host = urllib.parse.urlparse(u).hostname or ""
        if not _is_missav_page_host(host):
            continue
        seen.add(u)
        code = (urllib.parse.urlparse(u).path.strip("/").split("/")[-1] or "").upper()
        title = _html.unescape(raw_title).strip() or code
        items.append({
            "url": u,
            "code": code,
            "title": title,
            "cover": _html.unescape(cover).strip(),
        })
    return items


def fetch_missav_catalog(path: str, page: int = 1) -> dict:
    page = max(1, int(page or 1))
    base_host = MISSAV_FALLBACK_HOSTS[0] if MISSAV_FALLBACK_HOSTS else "missav.live"
    url = f"https://{base_host}/{path.lstrip('/')}"
    if page > 1 or "?" not in url:
        sep = "&" if "?" in url else "?"
        url = f"{url}{sep}page={page}"
    parsed = urllib.parse.urlparse(url)
    status, body, _ = _fetch_missav_page(url, parsed)
    if status != 200:
        raise RuntimeError(f"MissAV catalog returned HTTP {status}")
    items = _parse_missav_cards(body.decode("utf-8", "replace"))
    return {
        "items": items,
        "page": page,
        "has_more": len(items) >= 12,
    }


def resolve_missav_stream(page_url: str) -> str:
    page_url = (page_url or "").strip()
    if _is_missav_token_url(page_url):
        host = urllib.parse.urlparse(page_url).hostname or "unknown"
        log.warning("Rejected MissAV stream token URL (host=%s)", host)
        raise ValueError("MissAV stream token URLs are not allowed; use a video page URL")
    parsed = urllib.parse.urlparse(page_url)
    if parsed.scheme not in ("http", "https") or not _is_missav_page_host(parsed.hostname or ""):
        log.warning("Rejected MissAV page URL (scheme=%s host=%s)", parsed.scheme, parsed.hostname or "")
        raise ValueError(
            f"only configured MissAV page URLs are allowed (got {parsed.hostname or 'invalid'}; "
            f"allowed: {', '.join(sorted(MISSAV_PAGE_HOSTS))})"
        )

    status, body, active_parsed = _fetch_missav_page(page_url, parsed)
    if status != 200:
        raise RuntimeError(f"MissAV page returned HTTP {status}")
    html_text = body.decode("utf-8", "replace")
    origin = f"{active_parsed.scheme}://{active_parsed.netloc}"
    stream_headers = {"Origin": origin, "Referer": origin + "/"}

    playlist_url = _unpack_packer_source(html_text)
    if playlist_url:
        pl_host = urllib.parse.urlparse(playlist_url).hostname or ""
        if not _is_missav_stream_host(pl_host):
            playlist_url = None
    if not playlist_url:
        uuid = _extract_missav_uuid(html_text)
        if not uuid:
            raise RuntimeError("MissAV stream token not found")
        playlist_url = f"https://c.{MISSAV_STREAM_HOST}/{uuid}/playlist.m3u8"

    status, body, _ = _fetch(
        playlist_url, headers=stream_headers, timeout=25, allowed_host=_is_missav_stream_host,
    )
    if status != 200 and playlist_url.startswith(f"https://c.{MISSAV_STREAM_HOST}/"):
        alt_url = playlist_url.replace(f"https://c.{MISSAV_STREAM_HOST}/", f"https://{MISSAV_STREAM_HOST}/", 1)
        status, body, _ = _fetch(
            alt_url, headers=stream_headers, timeout=25, allowed_host=_is_missav_stream_host,
        )
        if status == 200:
            playlist_url = alt_url
    if status != 200:
        raise RuntimeError(f"MissAV playlist returned HTTP {status}")
    stream_url = _choose_missav_playlist(body.decode("utf-8", "replace"), playlist_url)
    if not stream_url:
        raise RuntimeError("MissAV playlist has no playable variants")
    return stream_url


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # keep logs in our own format
        log.info("%s - %s", self.address_string(), fmt % args)

    def _send(self, status: int, body: bytes, content_type: str = "application/json"):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, x-cdn-auth")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status: int, obj) -> None:
        self._send(status, json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    def do_OPTIONS(self):
        self._send(204, b"")

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/health":
            self._json(200, {"status": "ok"})
            return
        if parsed.path == "/proxy":
            qs = urllib.parse.parse_qs(parsed.query)
            url = (qs.get("url") or [""])[0]
            self._proxy(url)
            return
        if parsed.path in ("/proxy/m3u8", "/proxy/key", "/proxy/ts"):
            # 与部署版一致的分路径入口：m3u8 / key / ts 各走各的。
            qs = urllib.parse.parse_qs(parsed.query)
            url = (qs.get("url") or [""])[0]
            self._proxy(url)
            return
        if parsed.path == "/api/missav/list":
            qs = urllib.parse.parse_qs(parsed.query)
            sort = (qs.get("sort") or ["new"])[0].strip().lower()
            route = MISSAV_SORT_PATHS.get(sort, "new")
            try:
                page = max(1, int((qs.get("page") or ["1"])[0]))
            except ValueError:
                page = 1
            try:
                data = fetch_missav_catalog(route, page)
            except RuntimeError as exc:
                log.warning("MissAV list failed (sort=%s page=%d): %s", route, page, exc)
                self._json(502, {"status": 0, "msg": str(exc)})
                return
            self._json(200, {"status": 1, "data": data})
            return
        if parsed.path == "/api/missav/search":
            qs = urllib.parse.parse_qs(parsed.query)
            q = (qs.get("q") or [""])[0].strip()
            if not q:
                self._json(400, {"status": 0, "msg": "missing q"})
                return
            try:
                page = max(1, int((qs.get("page") or ["1"])[0]))
            except ValueError:
                page = 1
            try:
                route = "search/" + urllib.parse.quote(q, safe="")
                data = fetch_missav_catalog(route, page)
            except RuntimeError as exc:
                log.warning("MissAV search failed (q=%s page=%d): %s", q, page, exc)
                self._json(502, {"status": 0, "msg": str(exc)})
                return
            self._json(200, {"status": 1, "data": data})
            return
        self._json(404, {"status": 0, "msg": "not found"})

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/api/missav/play":
            try:
                length = int(self.headers.get("Content-Length") or 0)
                payload = json.loads(self.rfile.read(length) or b"{}")
                page_url = payload["url"]
                if not isinstance(page_url, str):
                    raise TypeError("url must be a string")
            except Exception as exc:
                self._json(400, {"status": 0, "msg": f"invalid body: {exc}"})
                return
            try:
                stream_url = resolve_missav_stream(page_url)
            except ValueError as exc:
                self._json(400, {"status": 0, "msg": str(exc)})
                return
            except RuntimeError as exc:
                log.warning("MissAV resolve failed for %s: %s", page_url, exc)
                self._json(502, {"status": 0, "msg": str(exc)})
                return
            self._json(200, {
                "status": 1,
                "data": {
                    "source": "missav",
                    "streams": {"main": stream_url},
                    "url": stream_url,
                },
            })
            return
        if parsed.path != "/api/play":
            self._json(404, {"status": 0, "msg": "not found"})
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
            payload = json.loads(self.rfile.read(length) or b"{}")
            video_id = int(payload["id"])
            ep = int(payload.get("ep", 1))
        except Exception as exc:
            self._json(400, {"status": 0, "msg": f"invalid body: {exc}"})
            return

        # Upstream playback: POST with an EMPTY JSON body. Any id/ep in the
        # body makes upstream reject the request ("播放参数无效").
        url = f"{UPSTREAM}/api/videos/{video_id}/episodes/{ep}/playback"
        status, body, _ = _fetch(
            url, data=b"{}", headers={"Content-Type": "application/json"})
        if status != 200:
            self._json(status, {"status": 0, "msg": f"upstream HTTP {status}"})
            return
        try:
            data = json.loads(body)
        except Exception:
            self._json(502, {"status": 0, "msg": "upstream returned non-JSON"})
            return
        _learn_hosts(body.decode("utf-8", "ignore"))
        # 与部署版一致：把上游响应原样返回（含 data 包装），不拆包。
        # 前端两种形状都兼容：(d.data && d.data.streams) || d.streams。
        self._json(200, data)

    def _proxy(self, url: str) -> None:
        if not url.startswith(("http://", "https://")):
            self._json(400, {"status": 0, "msg": "url must be http(s)"})
            return
        host = urllib.parse.urlparse(url).hostname or ""
        if not _host_allowed(host):
            self._json(403, {"status": 0, "msg": f"host not allowed: {host}"})
            return
        req_headers = None
        if _is_missav_stream_host(host):
            req_headers = {"Origin": "https://missav.live", "Referer": "https://missav.live/"}
        status, body, ctype = _fetch(url, headers=req_headers, timeout=30, allowed_host=_host_allowed)
        # 注意：清单地址后面带 ?auth_key=... 签名参数，要先去掉查询串再判断后缀。
        url_path = urllib.parse.urlsplit(url).path.lower()
        if url_path.endswith(".m3u8") or "mpegurl" in ctype or "x-mpegurl" in ctype:
            ctype = "application/vnd.apple.mpegurl"
            if status == 200:
                # surrit 清单只信任固定的 MissAV 串流白名单，不再從內容動態加入主機。
                if not _is_missav_stream_host(host):
                    _learn_hosts(body.decode("utf-8", "ignore"))
                body = _rewrite_m3u8(body, url)
        elif url_path.endswith(".ts"):
            ctype = "video/MP2T"
        elif url_path.endswith(".key") or "crypt.key" in url:
            ctype = "application/octet-stream"
        self._send(status, body, content_type=ctype)


if __name__ == "__main__":
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    log.info("hghub-proxy listening on %s:%d", HOST, PORT)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.shutdown()
