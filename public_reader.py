"""本地语料引擎：匿名公开 Threads 采集模块（只读、无登录、无浏览器）。

只做两件事：
  collect(kind, value, cursor=None) -> {"groups": [[post, ...], ...], "cursor": str|None,
                                        "more": bool, "warnings": [str, ...]}
      kind="post"  value 为公开帖子链接或短码；返回该主帖及其作者续帖（self-thread），
                  首条为主帖；命中作者续帖时回溯主帖；不采普通评论。
      kind="user"  value 为用户名；返回主页 Threads 标签的一页（支持 cursor 续传）。
      post 结构与项目现有 threads_all.json 中的原始帖子结构一致（threads.parsers.post 输出）。

  download(url, directory, stem, kind) -> str
      仅允许 Meta/Threads 公开媒体 HTTPS 域名；流式下载到同目录临时文件，校验状态码、
      Content-Type、Content-Length 后原子落盘；不覆盖已存在的成功文件，返回最终 basename。

边界：
  - 仅复用工作区 本地工具/threads-scraper-master 的 threads 库及其 .venv；不启动常驻服务，
    不读写登录态、不处理 ZIP/个人点赞收藏、不调用模型。
  - 上游拒绝/限流/网络错误/非法 cursor 一律抛出 threads 库异常（ThreadsBlocked、
    ThreadsUpstreamError、ThreadsBadRequest、ThreadsNotFound 等），绝不当作抓取完成。
  - 本模块不内置代理；如需代理，沿用现有项目的 THREADS_PROXY 环境变量（线程库与下载共用）。
  - 请使用该库的隔离解释器运行：
      本地工具/threads-scraper-master/.venv/bin/python
"""
from __future__ import annotations

import errno
import os
import re
import sys
import tempfile
import unicodedata
from pathlib import Path
from urllib.parse import urljoin, urlsplit

_HERE = Path(__file__).resolve()
LIBRARY_ROOT = _HERE.parent


def _load_library():
    """把当前目录放到 sys.path 并导入 threads 库。"""
    root = str(LIBRARY_ROOT)
    if root not in sys.path:
        sys.path.insert(0, root)
    try:
        from threads import posts as library_posts
        from threads import users as library_users
        from threads import refs as library_refs
    except Exception as exc:
        raise ImportError(f"cannot import the threads library from {LIBRARY_ROOT}: {exc}")
    return library_posts, library_users, library_refs


posts, users, refs = _load_library()

# ---- input validation ---------------------------------------------------------------------

_POST_CODE_RE = re.compile(r"^[A-Za-z0-9_-]{5,20}$")
_POST_PATH_RE = re.compile(r"^/(?:@[A-Za-z0-9._]{1,30}/post|t)/([A-Za-z0-9_-]{5,20})(?:/media)?/?$")
_USERNAME_RE = re.compile(r"^[a-z0-9._]{1,30}$")
_LINK_HOSTS = {"threads.com", "www.threads.com", "threads.net", "www.threads.net"}

_MEDIA_HOST_SUFFIXES = ("cdninstagram.com", "fbcdn.net")
_IMAGE_TYPES = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "image/avif": ".avif",
    "image/heic": ".heic",
    "image/heif": ".heif",
}
_VIDEO_TYPES = {
    "video/mp4": ".mp4",
    "video/webm": ".webm",
    "video/quicktime": ".mov",
    "video/x-m4v": ".m4v",
}
_MAX_DOWNLOAD_BYTES = 512 * 1024 * 1024
_CHUNK_SIZE = 64 * 1024


class DownloadError(RuntimeError):
    """媒体下载失败（HTTP 状态、响应类型/长度、传输中断等）。"""


def _resolve_post_ref(value):
    """公开帖子链接或短码 -> 数字帖子 id（字符串）。"""
    if not isinstance(value, str):
        raise ValueError("post value must be a threads.com public post link or shortcode")
    text = value.strip()
    if not text:
        raise ValueError("post value must not be empty")
    low = text.lower()
    looks_like_link = (
        "://" in text
        or text.startswith("//")
        or any(low.startswith(host + "/") or low.startswith(host + "?") or low == host for host in _LINK_HOSTS)
    )
    if looks_like_link:
        candidate = text
        if candidate.startswith("//"):
            candidate = "https:" + candidate
        elif "://" not in candidate:
            candidate = "https://" + candidate
        parsed = urlsplit(candidate)
        if parsed.scheme.lower() != "https":
            raise ValueError("post link must use https")
        if parsed.username is not None or parsed.password is not None:
            raise ValueError("post link must not contain credentials")
        if parsed.port not in (None, 443):
            raise ValueError("post link must use the standard https port")
        if (parsed.hostname or "").lower() not in _LINK_HOSTS:
            raise ValueError(f"post link must be a public threads.com/threads.net link, got {value!r}")
        match = _POST_PATH_RE.match(parsed.path or "")
        if not match:
            raise ValueError(f"post link must be /@user/post/<code> or /t/<code>, got {value!r}")
        code = match.group(1)
        return refs.resolve_post(code)
    if not _POST_CODE_RE.match(text) or text.isdigit():
        raise ValueError(f"post value must be a public post link or shortcode, got {value!r}")
    return refs.resolve_post(text)


def _resolve_username(value):
    if not isinstance(value, str):
        raise ValueError("user value must be a Threads username")
    text = value.strip()
    if text.startswith("@"):
        text = text[1:]
    text = text.lower()
    if not _USERNAME_RE.match(text):
        raise ValueError(f"user value must be a Threads username, got {value!r}")
    return text


def _same_author(left, right):
    left = left if isinstance(left, dict) else {}
    right = right if isinstance(right, dict) else {}
    left_id, right_id = left.get("id"), right.get("id")
    if left_id and right_id:
        return str(left_id) == str(right_id)
    left_name, right_name = left.get("username"), right.get("username")
    return bool(left_name and right_name and str(left_name).lower() == str(right_name).lower())


# ---- collect -------------------------------------------------------------------------------

def collect(kind, value, cursor=None):
    """采集公开 Threads 数据的一页/一组。

    kind="post": 返回单个 group（主帖 + 作者续帖）；cursor 必须为 None。
    kind="user": 返回用户主页 Threads 标签的一页；cursor 为上一页返回的 cursor。
    """
    if kind == "post":
        return _collect_post(value, cursor)
    if kind == "user":
        return _collect_user(value, cursor)
    raise ValueError("kind must be 'post' or 'user'")


def _collect_post(value, cursor):
    if cursor is not None:
        raise ValueError("cursor is only supported for kind='user'")
    post_id = _resolve_post_ref(value)
    warnings = []

    details = posts.get_details(post_id)
    if not isinstance(details, dict) or not details.get("id"):
        raise RuntimeError(f"post {refs.id_to_code(post_id)} returned no data")
    if details.get("is_unavailable"):
        warnings.append(
            f"post {details.get('code') or refs.id_to_code(post_id)} is marked unavailable"
            + (f": {details.get('unavailable_reason')}" if details.get("unavailable_reason") else "")
        )

    target = details
    target_id = str(details["id"])
    author = details.get("author")
    main = details
    chain_same = []
    backtracked = False

    if details.get("is_reply") is not False:
        parents_doc = posts.get_parent_posts(post_id)
        parent_posts = [
            p for p in ((parents_doc or {}).get("parent_posts") or [])
            if isinstance(p, dict) and p.get("id")
        ]
        if not parent_posts:
            raise ValueError(
                f"post {details.get('code') or refs.id_to_code(post_id)} is a reply whose parent chain "
                "is unavailable; cannot trace it to an original post"
            )
        remaining = list(parent_posts)
        while remaining and _same_author(remaining[-1].get("author"), author):
            chain_same.insert(0, remaining.pop())
        if remaining:
            raise ValueError(
                f"post {details.get('code') or refs.id_to_code(post_id)} is an ordinary reply/comment "
                "in another author's thread; only original posts and author continuations are collected"
            )
        main = chain_same[0]
        if str(main["id"]) != target_id:
            full_main = posts.get_details(main["id"])
            if isinstance(full_main, dict) and full_main.get("id"):
                main = full_main
            backtracked = True

    main_id = str(main["id"])
    main_code = main.get("code") or refs.id_to_code(main_id)
    if backtracked:
        warnings.append(
            f"input post {details.get('code') or refs.id_to_code(post_id)} is an author continuation; "
            f"traced back to main post {main_code}"
        )

    page = posts.get_replies(main_id)
    continuations = []
    seen = {main_id}
    for candidate in (page or {}).get("self_thread") or []:
        if not isinstance(candidate, dict) or not candidate.get("id"):
            continue
        candidate_id = str(candidate["id"])
        if candidate_id in seen:
            continue
        if not _same_author(candidate.get("author"), main.get("author")):
            warnings.append(
                f"ignored non-author post {candidate.get('code') or candidate_id} in self_thread"
            )
            continue
        seen.add(candidate_id)
        continuations.append(candidate)

    if backtracked and target_id not in seen:
        warnings.append(
            f"main post page did not include continuation {details.get('code') or target_id}; "
            "reconstructed it from the parent chain"
        )
        for candidate in chain_same[1:]:
            candidate_id = str(candidate["id"])
            if candidate_id not in seen and _same_author(candidate.get("author"), main.get("author")):
                seen.add(candidate_id)
                continuations.append(candidate)
        if target_id not in seen:
            seen.add(target_id)
            continuations.append(target)

    return {
        "groups": [[main] + continuations],
        "cursor": None,
        "more": False,
        "warnings": warnings,
    }


def _collect_user(value, cursor):
    username = _resolve_username(value)
    if cursor is not None:
        if not isinstance(cursor, str) or not cursor.strip():
            raise ValueError("cursor must be a non-empty string returned by a previous page")
    page = users.get_threads({"id": None, "username": username}, cursor=cursor)
    if not isinstance(page, dict):
        raise RuntimeError(f"user @{username} returned no page")
    warnings = []
    groups = []
    for thread in page.get("threads") or []:
        if not isinstance(thread, dict):
            continue
        members = [p for p in (thread.get("posts") or []) if isinstance(p, dict) and p.get("id")]
        if members:
            groups.append(members)
        else:
            warnings.append("skipped an empty thread in the profile page")
    next_cursor = page.get("next_cursor")
    more = bool(page.get("has_more"))
    if more and (not isinstance(next_cursor, str) or not next_cursor):
        warnings.append("upstream reported more pages but returned no cursor")
        more = False
        next_cursor = None
    if not more:
        next_cursor = None
    return {
        "groups": groups,
        "cursor": next_cursor,
        "more": more,
        "warnings": warnings,
    }


# ---- download ------------------------------------------------------------------------------

def _validate_media_url(url):
    if not isinstance(url, str):
        raise ValueError("media url must be a string")
    text = url.strip()
    if not text or len(text) > 8192:
        raise ValueError("media url is empty or too long")
    if any(ch in text for ch in "\r\n\t\x00"):
        raise ValueError("media url contains control characters")
    parsed = urlsplit(text)
    if parsed.scheme.lower() != "https":
        raise ValueError("media url must use https")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("media url must not contain credentials")
    if parsed.port not in (None, 443):
        raise ValueError("media url must use the standard https port")
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host or not all(part and part.replace("-", "").isalnum() for part in host.split(".")):
        raise ValueError("media url has an invalid host")
    if not any(host == suffix or host.endswith("." + suffix) for suffix in _MEDIA_HOST_SUFFIXES):
        raise ValueError(
            f"media url host {host!r} is not an allowed public Threads media domain "
            f"({', '.join(_MEDIA_HOST_SUFFIXES)})"
        )
    return text


def _safe_stem(stem):
    text = unicodedata.normalize("NFKC", "" if stem is None else str(stem))
    text = re.sub(r"[^A-Za-z0-9._-]+", "_", text)
    text = re.sub(r"_+", "_", text).strip("._-")
    if len(text) > 80:
        text = text[:80].rstrip("._-")
    return text or "media"


def _extension_for(kind, content_type):
    mapping = _IMAGE_TYPES if kind == "image" else _VIDEO_TYPES
    extension = mapping.get(content_type)
    if not extension:
        raise DownloadError(f"unexpected Content-Type {content_type!r} for kind={kind!r}")
    return extension


class _MediaStream:
    def __init__(self, response, session, url):
        self.response = response
        self.session = session
        self.url = url

    @property
    def status_code(self):
        return self.response.status_code

    @property
    def headers(self):
        return self.response.headers

    def iter_content(self, size):
        return self.response.iter_content(size)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False

    def close(self):
        for obj in (self.response, self.session):
            try:
                obj.close()
            except Exception:
                pass


def _open_media_stream(url):
    """打开 HTTPS 流；手动跟随重定向并逐跳校验域名。"""
    from curl_cffi import requests as curl_requests

    session = curl_requests.Session(impersonate="chrome")
    proxy = os.environ.get("THREADS_PROXY") or None
    if proxy:
        session.proxies = {"http": proxy, "https": proxy}
    current = url
    try:
        for _ in range(5):
            try:
                response = session.get(
                    current,
                    headers={"accept": "*/*", "accept-encoding": "identity"},
                    stream=True,
                    timeout=60,
                    allow_redirects=False,
                )
            except Exception as exc:
                raise DownloadError(f"media request failed: {type(exc).__name__}: {exc}") from exc
            status = response.status_code
            if status in (301, 302, 303, 307, 308):
                location = response.headers.get("Location") or response.headers.get("location")
                try:
                    response.close()
                except Exception:
                    pass
                if not location:
                    raise DownloadError(f"redirect without Location (HTTP {status})")
                current = urljoin(current, location)
                _validate_media_url(current)
                continue
            return _MediaStream(response, session, current)
        raise DownloadError("too many redirects")
    except BaseException:
        try:
            session.close()
        except Exception:
            pass
        raise


def _publish_no_clobber(temp_path, directory, stem, extension):
    """把完整临时文件原子地发布为不冲突的最终文件名（不覆盖已有文件）。"""
    index = 1
    while True:
        suffix = "" if index == 1 else f"_{index}"
        name = f"{stem}{suffix}{extension}"
        final_path = os.path.join(directory, name)
        try:
            os.link(temp_path, final_path)
        except FileExistsError:
            index += 1
            continue
        except OSError as exc:
            if exc.errno not in (errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EXDEV):
                raise
            # 文件系统不支持硬链接：先用 O_EXCL 占名，再原子替换占位文件。
            try:
                claim_fd = os.open(final_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                index += 1
                continue
            os.close(claim_fd)
            try:
                os.replace(temp_path, final_path)
            except BaseException:
                try:
                    os.unlink(final_path)
                except OSError:
                    pass
                raise
        else:
            try:
                os.unlink(temp_path)
            except OSError:
                pass
        try:
            dir_fd = os.open(directory, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass
        return name


def download(url, directory, stem, kind):
    """下载公开 Threads 媒体到 directory，返回最终本地文件 basename。

    kind 为 'image' 或 'video'。只接受 HTTPS 的 cdninstagram.com / fbcdn.net 域名；
    失败抛出 ValueError（参数/域名）或 DownloadError（HTTP/响应/传输）。
    """
    if kind not in ("image", "video"):
        raise ValueError("kind must be 'image' or 'video'")
    safe_url = _validate_media_url(url)
    if not isinstance(directory, (str, os.PathLike)):
        raise ValueError("directory must be a path")
    directory = os.fspath(directory)
    if not directory:
        raise ValueError("directory must not be empty")
    os.makedirs(directory, exist_ok=True)
    if not os.path.isdir(directory):
        raise NotADirectoryError(directory)
    base = _safe_stem(stem)

    with _open_media_stream(safe_url) as stream:
        if stream.status_code != 200:
            raise DownloadError(f"media download failed with HTTP {stream.status_code}")
        content_type = (stream.headers.get("content-type") or "").split(";")[0].strip().lower()
        extension = _extension_for(kind, content_type)
        length_header = stream.headers.get("content-length")
        expected = None
        if length_header is not None:
            try:
                expected = int(str(length_header).strip())
            except ValueError as exc:
                raise DownloadError(f"invalid Content-Length {length_header!r}") from exc
            if expected <= 0:
                raise DownloadError("media response declared an empty body")
            if expected > _MAX_DOWNLOAD_BYTES:
                raise DownloadError("media response is larger than the download limit")

        temp_fd, temp_path = tempfile.mkstemp(prefix=f".{base}.", suffix=".part", dir=directory)
        total = 0
        try:
            with os.fdopen(temp_fd, "wb") as handle:
                for chunk in stream.iter_content(_CHUNK_SIZE):
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > _MAX_DOWNLOAD_BYTES:
                        raise DownloadError("media download exceeded the size limit")
                    handle.write(chunk)
                handle.flush()
                os.fsync(handle.fileno())
            if total == 0:
                raise DownloadError("media response body was empty")
            if expected is not None and total != expected:
                raise DownloadError(
                    f"incomplete media download: got {total} bytes, expected {expected}"
                )
            return _publish_no_clobber(temp_path, directory, base, extension)
        except BaseException:
            try:
                os.unlink(temp_path)
            except OSError:
                pass
            raise


__all__ = ["collect", "download", "DownloadError", "LIBRARY_ROOT"]
