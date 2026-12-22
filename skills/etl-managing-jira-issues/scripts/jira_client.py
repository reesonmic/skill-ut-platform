"""Transport and identity binding for the Jira REST v2 skill."""

import json
import mimetypes
import os
import re
import secrets
import socket
import stat
import time
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, unquote, urlencode, urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from skillhub_secrets import read_skill_secret


DEFAULT_BASE_URL = "https://cnpmp.amway.com.cn/jira"
MAX_ATTACHMENT_BYTES = 32 * 1024 * 1024
KEY = re.compile(r"[A-Z][A-Z0-9_]*-[1-9][0-9]*")


class JiraError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class CredentialError(ValueError):
    """The bound Jira credential cannot be resolved before any request is sent.

    Kept apart from input mistakes: a missing credential is a configuration
    failure. Reporting it as a wrong argument sends the reader to the issue
    number or the filter instead of the package manifest.
    """


class TemporaryJiraError(JiraError):
    """A transport or temporary HTTP failure. Writes may already have taken effect."""


class UnsentRequest(TemporaryJiraError):
    """DNS or connection refusal prevented the request from reaching Jira."""


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def bound_token():
    name = "JIRA_TOKEN_REQUIREMENT"
    try:
        value = read_skill_secret(name)
    except FileNotFoundError:
        value = None
        reason = "技能包内缺少 .skillhub/secrets.json，逻辑名无法映射到会话注入的变量名"
    except KeyError:
        value = None
        reason = "清单映射的变量名不在当前会话环境中"
    else:
        reason = "清单映射的变量名为空"
    if not value:
        path = Path(__file__).resolve().parents[1] / ".skillhub/secrets.json"
        mapping = json.loads(path.read_text()).get("secrets", {}) if path.is_file() else {}
        value = os.environ.get(mapping.get(name, "")) or os.environ.get(name)
        if value:
            reason = ""
    if not isinstance(value, str) or not value.strip():
        raise CredentialError(f"缺少绑定的 Jira 凭据 {name}：{reason}")
    return value.strip()


def origin(url):
    parts = urlsplit(url)
    if parts.username is not None or parts.password is not None:
        raise ValueError("Jira URL 不应包含身份信息")
    port = parts.port or (443 if parts.scheme == "https" else 80)
    return parts.scheme, parts.hostname, port


def _multipart_chunks(source, size, prefix, suffix):
    yield prefix
    remaining = size
    while remaining:
        chunk = source.read(min(remaining, 64 * 1024))
        if not chunk:
            raise JiraError(None, "上传期间本地文件长度发生变化，附件结果待核实")
        remaining -= len(chunk)
        yield chunk
    if source.read(1):
        raise JiraError(None, "上传期间本地文件长度发生变化，附件结果待核实")
    yield suffix


class JiraClient:
    def __init__(self, base_url, token, timeout=90):
        self.base_url = base_url.rstrip("/")
        self.origin = origin(self.base_url)
        base = urlsplit(self.base_url)
        if base.scheme not in {"http", "https"} or not base.hostname or base.query or base.fragment:
            raise ValueError("JIRA_BASE_URL 应是完整的 Jira 服务根地址")
        self.base_path = base.path
        self.token = token
        self.timeout = timeout
        self.opener = build_opener(NoRedirect())
        self.retry_failure = None

    def _with_retries(self, operation, *args, read_only=False):
        if self.retry_failure:
            raise self.retry_failure
        for attempt in range(4):
            try:
                return operation(*args)
            except TemporaryJiraError as exc:
                # A 429 rejected the request. A timeout or server error does not
                # prove that a create, transition, comment or upload was rejected.
                if not read_only and exc.status != 429 and not isinstance(exc, UnsentRequest):
                    raise
                if attempt == 3:
                    self.retry_failure = JiraError(exc.status, f"重试 3 次仍失败：{exc}")
                    raise self.retry_failure from exc
                time.sleep(2 ** attempt)

    def issue_key(self, value):
        value = value.strip() if isinstance(value, str) else ""
        if KEY.fullmatch(value.upper()):
            return value.upper()
        if origin(value) != self.origin:
            raise ValueError("请提供单一工单编号，或当前绑定 Jira 的工单链接")
        parts = urlsplit(value)
        path = unquote(parts.path).rstrip("/")
        if self.base_path and not path.startswith(self.base_path + "/") and path != self.base_path:
            raise ValueError("工单链接与 Jira 服务路径不一致")
        match = re.fullmatch(r"/browse/([^/]+)", path[len(self.base_path):], re.I)
        candidates = parse_qs(parts.query).get("selectedIssue", [])
        if match:
            candidates.append(match[1])
        keys = {item.upper() for item in candidates}
        if len(keys) != 1 or not KEY.fullmatch(next(iter(keys))):
            raise ValueError("链接中缺少唯一、有效的 Jira 工单编号")
        return keys.pop()

    def _open(self, method, url, payload=None, binary=False):
        headers = {"Authorization": "Bearer " + self.token, "Accept": "*/*" if binary else "application/json"}
        body = None
        if payload is not None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = Request(url, data=body, headers=headers, method=method)
        return self._send(request, binary)

    def _send(self, request, binary=False):
        try:
            return self.opener.open(request, timeout=self.timeout)
        except HTTPError as exc:
            # Follow only same-origin attachment redirects, handled by attachment().
            if binary and exc.code in (301, 302, 303, 307, 308):
                raise
            with exc:
                raw = exc.read(8192)
            detail = ""
            try:
                result = json.loads(raw)
                if isinstance(result, dict):
                    detail = json.dumps({k: result[k] for k in ("errors", "errorMessages") if k in result},
                                        ensure_ascii=False)
            except (ValueError, UnicodeError):
                pass
            error = TemporaryJiraError if exc.code in {408, 429, 500, 502, 503, 504} else JiraError
            raise error(exc.code, f"Jira HTTP {exc.code} {detail.replace(self.token, '***')[:1500]}".strip()) from exc
        except (URLError, OSError, HTTPException) as exc:
            cause = getattr(exc, "reason", exc)
            if isinstance(cause, ConnectionRefusedError) or (
                isinstance(cause, socket.gaierror) and cause.errno == socket.EAI_AGAIN
            ):
                raise UnsentRequest(None, "无法建立 Jira 连接，请求尚未发送") from exc
            raise TemporaryJiraError(None, "Jira 连接或响应超时，未取得可核实的回执") from exc

    def _request(self, method, path, payload=None, params=None):
        url = self.base_url + "/rest/api/2" + path
        if params:
            url += "?" + urlencode(params)
        try:
            with self._open(method, url, payload) as response:
                if response.status == 204:
                    return {}
                raw = response.read()
            if not raw and method != "GET":
                return {}
            return json.loads(raw)
        except (OSError, HTTPException) as exc:
            raise TemporaryJiraError(None, "未取得完整的 Jira HTTP 响应") from exc
        except ValueError as exc:
            raise JiraError(None, "未取得完整的 Jira JSON 回执") from exc

    def get(self, path, params=None):
        return self._with_retries(self._request, "GET", path, None, params, read_only=True)

    def post(self, path, payload):
        return self._with_retries(self._request, "POST", path, payload)

    def put(self, path, payload):
        return self._with_retries(self._request, "PUT", path, payload)

    def upload_attachment(self, key, path):
        return self._with_retries(self._upload_attachment, key, path)

    def _upload_attachment(self, key, path):
        key = self.issue_key(key)
        path = Path(path)
        if not path.is_file():
            raise ValueError("上传附件需要可读的普通文件")
        if any(ord(char) < 32 or ord(char) == 127 for char in path.name):
            raise ValueError("附件名称含控制字符")
        name = path.name.replace("\\", "\\\\").replace('"', '\\"')
        boundary = secrets.token_hex(24)
        mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        prefix = (f"--{boundary}\r\n"
                  f'Content-Disposition: form-data; name="file"; filename="{name}"\r\n'
                  f"Content-Type: {mime}\r\n\r\n").encode("utf-8")
        suffix = f"\r\n--{boundary}--\r\n".encode("ascii")
        url = f"{self.base_url}/rest/api/2/issue/{key}/attachments"
        with path.open("rb") as source:
            info = os.fstat(source.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise ValueError("上传附件需要普通文件")
            request = Request(url, method="POST",
                              data=_multipart_chunks(source, info.st_size, prefix, suffix),
                              headers={"Authorization": "Bearer " + self.token,
                                       "Accept": "application/json",
                                       "X-Atlassian-Token": "no-check",
                                       "Content-Type": f"multipart/form-data; boundary={boundary}",
                                       "Content-Length": str(len(prefix) + info.st_size + len(suffix))})
            with self._send(request) as response:
                try:
                    attachments = json.loads(response.read())
                except (ValueError, OSError, HTTPException) as exc:
                    raise JiraError(None, "附件提交后未取得完整 JSON 回执") from exc
        if not isinstance(attachments, list) or not attachments or not all(isinstance(a, dict) for a in attachments):
            raise JiraError(None, "附件提交后未取得有效附件列表")
        return attachments

    def attachment(self, content_url):
        return self._with_retries(self._download, content_url, read_only=True)

    def _download(self, content_url):
        url = urljoin(self.base_url + "/", content_url)
        for _ in range(6):
            if origin(url) != self.origin:
                raise JiraError(None, "附件下载地址超出已绑定的 Jira 站点")
            try:
                with self._open("GET", url, binary=True) as response:
                    content = response.read(MAX_ATTACHMENT_BYTES + 1)
                    if len(content) > MAX_ATTACHMENT_BYTES:
                        raise JiraError(None, "附件超过单文件 32 MiB 读取上限")
                    return content
            except HTTPError as exc:
                with exc:
                    location = exc.headers.get("Location")
                if not location:
                    raise JiraError(exc.code, "附件跳转缺少目标地址") from exc
                url = urljoin(url, location)
            except (OSError, HTTPException) as exc:
                raise TemporaryJiraError(None, "附件下载中断") from exc
        raise JiraError(None, "附件下载重定向次数过多")
