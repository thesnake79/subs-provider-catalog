#!/usr/bin/env python3
"""
SubsLand Provider for Bazarr Provider Hub v1 (bazarr.provider-hub.v1)

Searches Bulgarian subtitles only (category=1) on subsland.com.
The site serves Windows-1251 HTML, so queries are cp1251-encoded and
responses are decoded as cp1251.

Auth: a logged-in session cookie pair (uid + pass, optionally PHPSESSID /
cf_clearance) is supplied via the `cookie` config field (JSON array or
"name=value; ..." string). If absent, the provider logs in once via a
TRAWL-compatible /scrape endpoint that solves the Cloudflare Turnstile
widget on /login, then caches the resulting cookies in-process.

Downloads are cookie-authenticated GETs of /downloadsubtitles/<file>.zip;
the first .srt member is returned raw (the host wraps it as content_b64).
"""

import base64
import http.cookiejar
import io
import json
import logging
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
from typing import Any, Dict, List, Optional, Tuple

log = logging.getLogger("subsland")
if not log.handlers:
    _h = logging.StreamHandler()
    _h.setFormatter(logging.Formatter("%(levelname)s subsland %(message)s"))
    log.addHandler(_h)
log.setLevel(logging.INFO)

BASE_URL = "https://subsland.com"
LOGIN_PATH = "/login"
TAKELOGIN_PATH = "/takelogin"
DEFAULT_TRAWL_URL = ""  # Set trawl_url in provider config (e.g. http://host:8191)
CATEGORY_BULGARIAN = "1"
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
MAX_PAGES = 3
REQUEST_TIMEOUT = 45

ARTICLE_RE = re.compile(r'<article class="sub">.*?</article>', re.S)


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", text or "")).strip()


def _norm(text: str) -> str:
    return re.sub(r"[^\w]+", " ", (text or "").lower(), flags=re.UNICODE).strip()


_STOPWORDS = {"the", "a", "an", "of", "and", "in", "to"}


def _tokens(text: str) -> List[str]:
    return [t for t in _norm(text).split() if t not in _STOPWORDS and (len(t) > 1 or t.isdigit())]


class SubsLandProvider:
    def __init__(self, config: Optional[Dict[str, Any]] = None) -> None:
        self.config: Dict[str, Any] = dict(config or {})
        self.cookie_header: Optional[str] = None
        self._last_request_at = 0.0
        self._parse_cookie_config()

    # ------------------------------------------------------------------ config
    def _parse_cookie_config(self) -> None:
        raw = str(self.config.get("cookie") or "").strip()
        if not raw:
            return
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, list):
            pairs = []
            for c in parsed:
                if isinstance(c, dict) and c.get("name") and c.get("value"):
                    pairs.append(str(c["name"]) + "=" + str(c["value"]))
            self.cookie_header = "; ".join(pairs) or None
        elif isinstance(parsed, dict):
            self.cookie_header = "; ".join(f"{k}={v}" for k, v in parsed.items() if v) or None
        elif "=" in raw:
            self.cookie_header = raw

    # ------------------------------------------------------------------ http
    def _throttle(self) -> None:
        delay = float(self.config.get("request_delay_ms") or 1200) / 1000.0
        wait = self._last_request_at + delay - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        self._last_request_at = time.monotonic()

    def _request(self, url: str, data: Optional[bytes] = None, extra_headers: Optional[Dict[str, str]] = None) -> Tuple[int, Dict[str, str], bytes]:
        self._throttle()
        headers = {
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "bg-BG,bg;q=0.9,en;q=0.8",
        }
        if self.cookie_header:
            # Ensure cookie header is latin-1 safe
            cookie_ascii = "".join(c for c in self.cookie_header if ord(c) < 128)
            headers["Cookie"] = cookie_ascii
        if extra_headers:
            headers.update(extra_headers)
        req = urllib.request.Request(url, data=data, headers=headers, method="POST" if data is not None else "GET")
        resp = urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT)
        return resp.status, dict(resp.headers), resp.read()

    def _get_html(self, url: str) -> str:
        status, _, body = self._request(url)
        if status != 200:
            raise RuntimeError(f"HTTP {status} for {url}")
        return body.decode("cp1251", errors="replace")

    # ------------------------------------------------------------------ auth
    def _is_logged_in(self) -> bool:
        if not self.cookie_header:
            return False
        try:
            html = self._get_html(BASE_URL + "/")
            return ("Изход" in html) or ("/logout" in html) or ("Моят профил" in html)
        except Exception:
            return False

    def _trawl_scrape(self, url: str, max_timeout_ms: int = 90000) -> Dict[str, Any]:
        trawl = str(self.config.get("trawl_url") or DEFAULT_TRAWL_URL).rstrip("/")
        payload = json.dumps({
            "url": url,
            "maxTimeout": max_timeout_ms,
            "session": f"subsland-{uuid.uuid4()}",
            "screenshot": False,
        }).encode()
        req = urllib.request.Request(trawl + "/scrape", data=payload, headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=max_timeout_ms // 1000 + 30) as r:
            return json.load(r)

    def _login_via_trawl(self) -> bool:
        username = self.config.get("username")
        password = self.config.get("password")
        if not username or not password:
            log.warning("no username/password configured and no cookie: cannot log in")
            return False
        trawl = str(self.config.get("trawl_url") or "").rstrip("/")
        if not trawl:
            log.warning("trawl_url not configured: cannot auto-login via TRAWL")
            return False
        log.info("logging in via TRAWL-solved Turnstile as %s", username)
        scraped = self._trawl_scrape(BASE_URL + LOGIN_PATH)
        html = scraped.get("html") or ""
        m = re.search(r'name="cf-turnstile-response"[^>]*value="([^"]+)"', html)
        token = m.group(1) if m else ""
        if not token:
            log.error("TRAWL did not produce a Turnstile token on the login page")
            return False
        cj = http.cookiejar.CookieJar()
        for c in scraped.get("cookies", []):
            cj.set_cookie(http.cookiejar.Cookie(
                version=0, name=c["name"], value=c["value"], port=None, port_specified=False,
                domain=c.get("domain", "subsland.com"), domain_specified=bool(c.get("domain")),
                domain_initial_dot=str(c.get("domain", "")).startswith("."),
                path=c.get("path", "/"), path_specified=bool(c.get("path")),
                secure=bool(c.get("secure")), expires=c.get("expires"), discard=False,
                comment=None, comment_url=None, rest={}, rfc2109=False,
            ))
        data = urllib.parse.urlencode({
            "username": username, "password": password, "cf-turnstile-response": token,
        }).encode()
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
        opener.addheaders = [
            ("User-Agent", USER_AGENT), ("Referer", BASE_URL + LOGIN_PATH),
            ("Origin", BASE_URL), ("Content-Type", "application/x-www-form-urlencoded"),
        ]
        resp = opener.open(BASE_URL + TAKELOGIN_PATH, data=data, timeout=REQUEST_TIMEOUT)
        body = resp.read().decode("cp1251", errors="replace")
        self.cookie_header = "; ".join(c.name + "=" + c.value for c in cj) or None
        ok = ("Изход" in body) or ("/logout" in body)
        log.info("login result: %s (cookies: %s)", "ok" if ok else "FAILED",
                 "; ".join(sorted(c.name for c in cj)))
        return ok

    def _ensure_session(self) -> None:
        if self.cookie_header and self._is_logged_in():
            return
        if self.cookie_header:
            log.info("cookie session not valid, trying TRAWL login")
        if not self._login_via_trawl():
            raise RuntimeError("subsland: no valid session (cookie rejected and TRAWL login failed)")

    # ------------------------------------------------------------------ search
    def _search_url(self, query: str, page: int) -> str:
        encoded = urllib.parse.quote(query.encode("cp1251", errors="replace"))
        base = f"{BASE_URL}/?s={encoded}&w=name&category={CATEGORY_BULGARIAN}"
        if page > 1:
            return base + f"&page={page}"
        return base

    def _parse_rows(self, html: str) -> List[Dict[str, Any]]:
        rows = []
        for art in ARTICLE_RE.findall(html):
            title_link = re.search(r'<a class="sub-title" href="([^"]+)"', art)
            if not title_link:
                continue
            href = title_link.group(1)
            sid = re.search(r'-(\d+)\.html', href)
            ten = re.search(r'<span class="t-en">(.*?)<span class="t-code">', art, re.S)
            tcode = re.search(r'<span class="t-code">([^<]*)</span>', art)
            tbg = re.search(r'<span class="t-bg">([^<]*)</span>', art, re.S)
            year = re.search(r'<span class="mut sub-year">([^<]*)</span>', art)
            code = re.search(r'<span class="badge b-gray mono-b sub-code">([^<]*)</span>', art)
            rel = re.search(r'<div class="mono sub-rel">(.*?)</div>', art, re.S)
            releases = [_clean(x) for x in re.split(r"·", rel.group(1))] if rel else []
            releases = [r for r in releases if r]
            uploader = re.search(r'<a href="/user/[^"]*">([^<]*)</a>', art)
            date = re.search(r'<span class="d-full">([^<]*)</span>', art)
            fps = re.search(r'<span>([\d.]+) fps</span>', art)
            imdb = re.search(r'imdb\.com/title/(tt\d+)', art)
            dl = re.search(r'<a class="btn soft sub-dl" href="([^"]+)"', art)
            rows.append({
                "sub_id": sid.group(1) if sid else "",
                "page_path": href,
                "title_en": _clean(ten.group(1)) if ten else "",
                "title_bg": _clean(tbg.group(1)) if tbg else "",
                "code": (code.group(1).strip() if code else (tcode.group(1).strip() if tcode else "")),
                "year": year.group(1).strip() if year else "",
                "is_bg": 'badge b-bg' in art,
                "releases": releases,
                "uploader": _clean(uploader.group(1)) if uploader else "",
                "date": date.group(1).strip() if date else "",
                "fps": fps.group(1) if fps else "",
                "imdb_id": imdb.group(1) if imdb else "",
                "download_path": dl.group(1) if dl else "",
            })
        return rows

    def _code_parts(self, code: str) -> Tuple[Optional[int], Optional[int]]:
        m = re.match(r"S(\d+)(?:E(\d+))?", code or "", re.I)
        if not m:
            return None, None
        return int(m.group(1)), (int(m.group(2)) if m.group(2) else None)

    def _to_candidate(self, video: Dict[str, Any], row: Dict[str, Any], config: Optional[Dict[str, Any]] = None) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        """Strict row filter. Returns (candidate, None) or (None, reject_reason).

        Gates, in order:
          1. Bulgarian badge only.
          2. IMDb: if the video carries an imdb id and the row carries one, they
             must be equal. An exact IMDb match is authoritative and bypasses the
             title/series and year gates. Rows without an IMDb link fall through
             to the title/series + year gates (rejected outright when
             config require_imdb=true).
          3. Movie: every significant token of the video title must appear in the
             row text; if both years are known they must be equal.
             Episode: every significant token of the series title must appear in
             the row text (or the row's own series tokens must be a subset of the
             video's), then the season/episode code must match exactly (a bare
             Sxx season pack counts for any episode of that season).
        """
        if not row.get("is_bg"):
            return None, "not_bg"
        kind = video.get("kind")
        cfg = config or {}
        want_imdb = (video.get("series_imdb_id") or video.get("imdb_id")) if kind == "episode" else video.get("imdb_id")
        require_imdb = str(cfg.get("require_imdb", "false")).strip().lower() in ("1", "true", "yes", "on")
        row_imdb = row.get("imdb_id") or ""
        ntext = row.get("_ntext") or _norm(" ".join([row.get("title_en", ""), row.get("title_bg", "")] + row.get("releases", []) + [row.get("code", "")]))
        ntokens = set(ntext.split())

        matches: List[str] = []
        reject: Optional[str] = None
        imdb_ok = False

        if want_imdb:
            if row_imdb:
                if row_imdb != want_imdb:
                    reject = "imdb_mismatch(row=%s want=%s)" % (row_imdb, want_imdb)
                else:
                    imdb_ok = True
                    matches.append("imdb")
                    # An exact IMDb link identifies the title/series outright;
                    # credit the corresponding match so scoring reflects it.
                    matches.append("series" if kind == "episode" else "title")
            elif require_imdb:
                reject = "imdb_missing_strict"

        if not reject and not imdb_ok:
            if kind == "episode":
                vtoks = _tokens(str(video.get("series") or ""))
                if not vtoks:
                    reject = "no_video_series"
                elif all(t in ntokens for t in vtoks):
                    matches.append("series")
                else:
                    rtoks = _tokens(re.sub(r"(?i)\s*S\d{1,2}(?:E\d{1,3})?\s*$", "", row.get("title_en") or ""))
                    if rtoks and set(rtoks) <= set(vtoks):
                        matches.append("series")
                    else:
                        reject = "series_mismatch"
            else:
                vtoks = _tokens(str(video.get("title") or video.get("name") or ""))
                if not vtoks:
                    reject = "no_video_title"
                elif all(t in ntokens for t in vtoks):
                    matches.append("title")
                else:
                    reject = "title_mismatch"
            if not reject and kind == "movie":
                vy = video.get("year")
                if vy and row.get("year") and str(row["year"]).strip() != str(vy).strip():
                    reject = "year_mismatch(row=%s want=%s)" % (row["year"], vy)

        season, episode = self._code_parts(row.get("code", ""))
        if not reject and kind == "episode":
            ws = video.get("season")
            we = video.get("episode")
            if ws is None:
                reject = "no_season_in_video"
            elif season is None or int(ws) != season:
                reject = "season_mismatch(row=%s want=%s)" % (season, ws)
            elif we is not None and episode is not None and int(we) != episode:
                reject = "episode_mismatch(row=%s want=%s)" % (episode, we)
            else:
                matches.append("season")
                if episode is not None:
                    matches.append("episode")
                elif we is not None:
                    matches.append("season_pack")

        if reject:
            return None, reject

        rel = _norm(" ".join(row.get("releases", [])))
        if video.get("release_group") and _norm(str(video["release_group"])) in rel:
            matches.append("release_group")
        if video.get("resolution") and _norm(str(video["resolution"])) in rel:
            matches.append("resolution")
        if video.get("source") and _norm(str(video["source"])) in rel:
            matches.append("source")
        if video.get("video_codec") and _norm(str(video["video_codec"])) in rel:
            matches.append("video_codec")
        if kind == "movie" and video.get("year") and row.get("year") and str(row["year"]).strip() == str(video["year"]).strip():
            matches.append("year")

        score = 0
        score += 15 if "imdb" in matches else 0
        score += 30 if ("title" in matches or "series" in matches) else 0
        score += 20 if "episode" in matches else 0
        score += 10 if "season" in matches else 0
        score += 10 if "year" in matches else 0
        score += 5 if "release_group" in matches else 0
        score += 5 if "resolution" in matches else 0
        score += 5 if "source" in matches else 0
        score += 5 if "video_codec" in matches else 0
        score = min(100, score)
        release = " · ".join(row.get("releases") or []) or row.get("title_en", "")
        code = row.get("code") or ""
        base_title = row.get("title_en") or row.get("title_bg") or "subtitle"
        if kind == "episode" and code:
            filename = f"{base_title} {code}.srt"
        elif kind == "movie" and row.get("year"):
            filename = f"{base_title} ({row['year']}).srt"
        else:
            filename = f"{base_title}.srt"
        page_url = BASE_URL + row["page_path"] if row.get("page_path") else None
        download_url = BASE_URL + row["download_path"] if row.get("download_path") else None
        return {
            "id": f"subsland-{row.get('sub_id') or row.get('download_path', '')}",
            "language": {"alpha3": "bul", "alpha2": "bg", "hi": False, "forced": False},
            "provider_payload": {
                "provider": "subsland",
                "sub_id": row.get("sub_id"),
                "page_url": page_url,
                "download_url": download_url,
                "release": release,
                "title": base_title,
                "title_bg": row.get("title_bg"),
                "year": row.get("year"),
                "code": code,
                "season": season,
                "episode": episode,
                "releases": row.get("releases"),
                "uploader": row.get("uploader"),
                "fps": row.get("fps"),
                "imdb_id": row.get("imdb_id"),
            },
            "page_link": page_url,
            "release_info": release,
            "filename": filename,
            "uploader": row.get("uploader"),
            "matches": matches,
            "score": score,
            "score_out_of": 100,
            "hearing_impaired": False,
            "hash_verifiable": False,
            "display": {
                "source": "subsland.com",
                "title": f"{base_title}{(' ' + code) if code else ''}",
                "release": release,
                "uploader": row.get("uploader"),
                "fps": float(row["fps"]) if row.get("fps") else None,
                "date": row.get("date"),
            },
        }, None

    # ------------------------------------------------------------------ ops
    def health(self) -> Dict[str, Any]:
        return {"initialized": bool(self.cookie_header)}

    def search(self, video: Dict[str, Any], languages: List[Dict[str, Any]], config: Dict[str, Any]) -> List[Dict[str, Any]]:
        if config:
            merged = dict(self.config)
            merged.update(config)
            self.config = merged
            self._parse_cookie_config()

        wanted = {str(l.get("alpha3") or l.get("alpha2") or "").lower() for l in (languages or [])}
        if wanted and "bul" not in wanted and "bg" not in wanted:
            log.info("languages %s requested, subsland only provides bul -> no results", wanted)
            return []

        video = video or {}
        if video.get("kind") == "episode":
            raw_query = str(video.get("series") or video.get("title") or "").strip()
        else:
            raw_query = str(video.get("title") or video.get("name") or "").strip()
        # Bare lowercase words only: the site indexes on stripped tokens, so
        # sending "Dune: Part Three" narrows recall; strict matching is done
        # client-side in _to_candidate.
        query = _norm(raw_query)
        if not query:
            return []

        log.info("SEARCH query=%r raw=%r (cp1251, category=1 BG) video=%s", query, raw_query, {k: video.get(k) for k in ("kind", "season", "episode", "imdb_id", "series_imdb_id", "year")})

        # Search itself is public; session only needed for downloads. Still
        # ensure a session so we don't hammer the site anonymously if creds exist.
        try:
            self._ensure_session()
        except Exception as e:
            log.warning("session ensure failed (%s); continuing anonymous search", e)

        candidates: List[Dict[str, Any]] = []
        seen = set()
        try:
            max_pages = min(10, max(1, int(self.config.get("max_pages") or MAX_PAGES)))
        except (TypeError, ValueError):
            max_pages = MAX_PAGES
        for page in range(1, max_pages + 1):
            url = self._search_url(query, page)
            log.info("GET %s", url)
            try:
                html = self._get_html(url)
            except Exception as e:
                log.warning("search page %d failed: %s", page, e)
                break
            rows = self._parse_rows(html)
            for row in rows:
                row["_ntext"] = _norm(" ".join([row.get("title_en", ""), row.get("title_bg", "")] + row.get("releases", []) + [row.get("code", "")]))
            log.info("page %d: %d rows parsed", page, len(rows))
            if not rows:
                break
            added = 0
            rejected: Dict[str, int] = {}
            samples: List[str] = []
            for row in rows:
                cand, reason = self._to_candidate(video, row, self.config)
                if reason:
                    key = reason.split("(")[0]
                    rejected[key] = rejected.get(key, 0) + 1
                    if len(samples) < 5:
                        samples.append("%s | row_title=%r imdb=%s code=%s rel=%r" % (
                            reason, row.get("title_en") or row.get("title_bg"), row.get("imdb_id") or "-",
                            row.get("code") or "-", (row.get("releases") or [""])[0][:60]))
                    continue
                if cand and cand["id"] not in seen:
                    seen.add(cand["id"])
                    candidates.append(cand)
                    added += 1
            log.info("page %d: %d kept (total %d), rejected: %s", page, added, len(candidates), rejected or "none")
            for s in samples:
                log.info("  reject: %s", s)
            if len(rows) < 10:
                break

        candidates.sort(key=lambda c: -(c.get("score") or 0))
        log.info("RESULT query=%r raw=%r -> %d candidates; top 5:", query, raw_query, len(candidates))
        for c in candidates[:5]:
            p = c.get("provider_payload") or {}
            log.info("  score=%s matches=%s imdb=%s year=%s code=%s title=%r release=%r uploader=%s",
                     c.get("score"), c.get("matches"), p.get("imdb_id") or "-", p.get("year") or "-",
                     p.get("code") or "-", p.get("title"), c.get("release_info"), c.get("uploader"))
        if candidates:
            top = candidates[0]
            log.info("TOP PICK id=%s score=%s matches=%s release=%r uploader=%s",
                     top.get("id"), top.get("score"), top.get("matches"), top.get("release_info"), top.get("uploader"))
        else:
            log.info("TOP PICK none - no candidate passed the strict filter")
        return candidates

    def download(self, provider_payload: Dict[str, Any], language: Dict[str, Any], config: Dict[str, Any]) -> bytes:
        if config:
            merged = dict(self.config)
            merged.update(config)
            self.config = merged
            self._parse_cookie_config()

        payload = provider_payload or {}
        url = payload.get("download_url")
        if not url:
            raise ValueError("provider_payload.download_url missing")
        log.info("DOWNLOAD %s", url)
        self._ensure_session()
        # Use ASCII-safe referer (page_url may contain non-latin1 chars)
        referer = BASE_URL + "/"
        try:
            status, headers, body = self._request(
                url,
                extra_headers={"Referer": referer, "Accept": "*/*"},
            )
        except urllib.error.HTTPError as e:
            if e.code in (403, 401) and self.config.get("username"):
                log.warning("download got HTTP %d, re-logging in once via TRAWL", e.code)
                self.cookie_header = None
                self._login_via_trawl()
                status, headers, body = self._request(
                    url, extra_headers={"Referer": referer, "Accept": "*/*"}
                )
            else:
                raise
        if status != 200:
            raise RuntimeError(f"download HTTP {status}")
        ct = headers.get("Content-Type", "")
        log.info("download response: %d bytes, content-type=%s, magic=%r", len(body), ct, body[:4])
        if body[:2] == b"PK":
            with zipfile.ZipFile(io.BytesIO(body)) as zf:
                names = zf.namelist()
                subs = [n for n in names if n.lower().endswith((".srt", ".ass", ".ssa", ".vtt", ".sub", ".smi"))]
                pool = subs or names
                if not pool:
                    raise RuntimeError("archive contains no subtitle files")
                member = pool[0]
                code = str(payload.get("code") or "").replace(" ", "").lower()
                if len(pool) > 1 and code:
                    for n in pool:
                        if code in n.lower().replace(" ", ""):
                            member = n
                            break
                log.info("archive members=%s -> picked %r", names, member)
                return zf.read(member)
        # Some servers hand back the raw srt directly
        if b"-->" in body[:4096] or ct.startswith("text"):
            return body
        raise RuntimeError(f"unexpected download body ({len(body)} bytes, ct={ct})")

    def select_archive_member(self, provider_payload: Dict[str, Any], members: List[str]) -> str:
        for m in members or []:
            if m.lower().endswith((".srt", ".ass", ".ssa", ".vtt")):
                return m
        return (members or [""])[0]


# The host worker_runner drives the class directly; this main() is a
# standalone JSON-lines fallback for manual testing.
def main() -> None:
    import sys
    provider = SubsLandProvider()
    for line in sys.stdin:
        request = None
        try:
            request = json.loads(line)
            op = request.get("op")
            payload = request.get("payload") or {}
            if op == "health":
                result = provider.health()
            elif op == "shutdown":
                result = {"accepted": True}
            elif op == "search":
                result = {"candidates": provider.search(payload.get("video") or {}, payload.get("languages") or [], payload.get("config") or {})}
            elif op == "download":
                data = provider.download(payload.get("provider_payload") or {}, payload.get("language") or {}, payload.get("config") or {})
                result = {"content_b64": base64.b64encode(data).decode("ascii"), "empty": False} if isinstance(data, bytes) else data
            else:
                raise ValueError(f"unknown op {op}")
            response = {"abi": "bazarr.provider-worker.v1", "id": request.get("id"), "ok": True, "payload": result, "events": []}
        except Exception as e:
            import traceback
            traceback.print_exc(file=sys.stderr)
            response = {"abi": "bazarr.provider-worker.v1", "id": request.get("id") if request else None, "ok": False, "error": {"message": str(e)}}
        sys.stdout.write(json.dumps(response, separators=(",", ":")) + "\n")
        sys.stdout.flush()
        if response.get("ok") and request and request.get("op") == "shutdown":
            break


if __name__ == "__main__":
    main()