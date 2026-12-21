"""Bounded SDDC Manager transport; never retry an ambiguous mutation."""

import logging
import time
from urllib.parse import urlsplit

import requests

try:
    from salt.exceptions import CommandExecutionError
except ImportError:

    class CommandExecutionError(Exception):
        """Execution failure when running outside Salt."""


SUCCESS_TASK = {"SUCCESSFUL", "COMPLETED_WITH_SUCCESS", "SUCCESS"}
FAIL_TASK = {
    "FAILED",
    "CANCELLED",
    "COMPLETED_WITH_FAILURE",
    "ERROR",
    "COMPLETED_WITH_WARNING",
    "SKIPPED",
}
TRANSIENT_HTTP = {408, 429, 500, 502, 503, 504}


class SddcConnectionError(CommandExecutionError):
    """A request failed before a usable HTTP response was received."""


class SddcHttpError(CommandExecutionError):
    """An HTTP failure with a status available to read-only polling policy."""

    def __init__(self, method, path, status_code, detail=None, *, error_code=None):
        self.error_code = error_code
        self.status_code = status_code
        message = f"SDDC Manager API {method} {path} failed: HTTP {status_code}"
        if detail:
            message = f"{message}: {detail}"
        super().__init__(message)


def boolean(value, name="value"):
    """Accept Salt/CLI booleans without treating the string 'false' as true."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.lower() in {"true", "false"}:
        return value.lower() == "true"
    raise CommandExecutionError(f"{name} must be a boolean")


def poll_settings(timeout, interval):
    timeout, interval = float(timeout), float(interval)
    if not (0 < timeout < float("inf") and 0 < interval < float("inf")):
        raise CommandExecutionError("Polling timeout and interval must be positive finite numbers")
    return time.monotonic() + timeout, interval


class SddcManagerClient:
    def __init__(
        self,
        host,
        username,
        password,
        protocol="https",
        port=443,
        verify_ssl=True,
        timeout=60,
        logger=None,
    ):
        self.log = logger or logging.getLogger(__name__)
        if not host or not username or not password:
            raise CommandExecutionError("host, username and password are required")
        self.base_url = (
            str(host).rstrip("/") if "://" in str(host) else f"{protocol}://{host}:{int(port)}"
        )
        url = urlsplit(self.base_url)
        if (
            url.scheme != "https"
            or not url.hostname
            or url.username
            or url.password
            or url.path
            or url.query
            or url.fragment
        ):
            raise CommandExecutionError(
                "SDDC Manager host must be an HTTPS origin without credentials or path"
            )
        self.username = username
        self.password = password
        self.verify_ssl = boolean(verify_ssl, "verify_ssl")
        self.timeout = float(timeout)
        if not 0 < self.timeout < float("inf"):
            raise CommandExecutionError("HTTP timeout must be a positive finite number")
        self.session = requests.Session()
        self.session.trust_env = False
        self._token = None

    def authenticate(self, force=False):
        if self._token and not force:
            return self._token
        data = self._request_raw(
            "POST",
            "/v1/tokens",
            json={"username": self.username, "password": self.password},
            auth=False,
            expected=(200, 201),
        )
        token = data.get("accessToken") if isinstance(data, dict) else None
        if not token:
            raise CommandExecutionError("SDDC Manager token response did not contain accessToken")
        self._token = token
        return token

    def _error_detail(self, path, response, data):
        """SDDC Manager's own error text; only whitelisted fields, never the request body."""
        if path.startswith("/v1/tokens"):
            return None
        if isinstance(data, dict):
            parts = [data.get("errorCode"), data.get("message"), data.get("remediationMessage")]
            for cause in data.get("causes") or []:
                if isinstance(cause, dict):
                    parts.append(cause.get("message"))
            text = "; ".join(str(x) for x in parts if x)
            if not text:
                # Gateway/validation errors use other keys; show them rather than nothing.
                text = "; ".join(
                    str(data[k])
                    for k in ("error", "error_description", "details", "errors")
                    if data.get(k)
                )
        else:
            text = ""
        if not text:
            # Last resort: a short slice of the raw body (credentials are redacted below).
            text = (response.text or "").strip()
        if self.password:
            text = text.replace(str(self.password), "***")
        return text[:500] or None

    def _request_raw(self, method, path, json=None, params=None, auth=True, expected=(200,)):
        if not str(path).startswith("/v1/") or "?" in path or "#" in path:
            raise CommandExecutionError("API path must be a relative /v1/ path")
        headers = {"Accept": "application/json"}
        if json is not None:
            headers["Content-Type"] = "application/json"
        for attempt in range(2):
            if auth:
                headers["Authorization"] = "Bearer " + self.authenticate(force=attempt == 1)
            self.log.debug("SDDC Manager API %s %s", method, path)
            try:
                response = self.session.request(
                    method,
                    self.base_url + path,
                    json=json,
                    params=params,
                    headers=headers,
                    verify=self.verify_ssl,
                    timeout=self.timeout,
                    allow_redirects=False,
                )
            except requests.RequestException:
                # Exception and response text can contain credentials; do not echo either.
                raise SddcConnectionError(
                    f"SDDC Manager API {method} {path} connection failed"
                ) from None
            if response.status_code == 401 and auth and attempt == 0:
                continue
            if response.status_code not in expected:
                try:
                    error = response.json()
                except ValueError:
                    error = None
                raise SddcHttpError(
                    method,
                    path,
                    response.status_code,
                    self._error_detail(path, response, error),
                    error_code=error.get("errorCode") if isinstance(error, dict) else None,
                )
            if not response.text.strip():
                return {}
            try:
                data = response.json()
            except ValueError:
                raise CommandExecutionError(
                    f"SDDC Manager API {method} {path} returned invalid JSON"
                ) from None
            if method == "GET" and path == "/v1/system/check-sets" and isinstance(data, list):
                return data
            if not isinstance(data, dict):
                raise CommandExecutionError(
                    f"SDDC Manager API {method} {path} returned a non-object response"
                )
            return data

    def get(self, path, params=None, expected=(200,)):
        return self._request_raw("GET", path, params=params, expected=expected)

    def post(self, path, body=None, expected=(200, 201, 202)):
        return self._request_raw("POST", path, json=body, expected=expected)

    def patch(self, path, body=None, expected=(200, 202)):
        return self._request_raw("PATCH", path, json=body, expected=expected)

    def elements(self, path, params=None):
        """Read all pages, using the first response to infer page numbering."""
        params = dict(params or {})
        out = []
        pages_read = 0
        total_pages = 1
        requested_page = params.pop("pageNumber", None)
        if requested_page is not None:
            requested_page = int(requested_page)
            metadata = self.get(path, params=params or None).get("pageMetadata") or {}
            first_page = int(metadata.get("pageNumber", 0))
            pages_read = requested_page - first_page
            total_pages = int(metadata.get("totalPages", 1))
            if not 0 <= pages_read < total_pages:
                raise CommandExecutionError(f"Invalid starting page in {path}")
            params["pageNumber"] = requested_page
        while True:
            data = self.get(path, params=params or None)
            rows = data.get("elements")
            if not isinstance(rows, list):
                raise CommandExecutionError(f"Missing elements list in {path}")
            metadata = data.get("pageMetadata") or {}
            page_number = metadata.get("pageNumber")
            page = int(page_number) if page_number is not None else requested_page
            if requested_page is not None and page != requested_page:
                raise CommandExecutionError(f"Invalid pagination in {path}")
            out.extend(rows)
            pages_read += 1
            total_pages = int(metadata.get("totalPages", total_pages))
            if pages_read >= total_pages:
                return out
            if page is None:
                raise CommandExecutionError(f"Missing pageNumber for paginated response in {path}")
            if not rows:
                raise CommandExecutionError(f"Invalid pagination in {path}")
            requested_page = page + 1
            params = {**params, "pageNumber": requested_page}

    def get_task(self, task_id, *, collection="/v1/tasks"):
        return self.get(f"{collection}/{task_id}")

    def wait_task(self, task_id, timeout=3600, interval=30, *, collection="/v1/tasks"):
        deadline, interval = poll_settings(timeout, interval)
        while time.monotonic() < deadline:
            last = self.get_task(task_id, collection=collection)
            status = str(last.get("status", "UNKNOWN")).upper()
            if status in SUCCESS_TASK:
                return last
            if status in FAIL_TASK:
                raise CommandExecutionError(f"SDDC task {task_id} ended with {status}")
            time.sleep(min(interval, max(0, deadline - time.monotonic())))
        raise CommandExecutionError(f"Timed out waiting for SDDC task {task_id}")
