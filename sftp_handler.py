import logging
import re
import shutil
import tempfile
import time
from fnmatch import fnmatch
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from urllib.parse import urlencode

import requests
import urllib3
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.edge.options import Options as EdgeOptions
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.edge.service import Service as EdgeService
from selenium.common.exceptions import TimeoutException, WebDriverException
from selenium.webdriver.support.ui import WebDriverWait

import config

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

logger = logging.getLogger("crown_job.sftp_handler")

_CONNECTION_NAME = "ipru_it"

# ── WebClient constants (confirmed via live browser capture) ──────────────────
_WC_BASE    = f"https://{config.SFTP_HOST}:{config.SFTP_PORT}"
_LOGIN_URL  = _WC_BASE + "/webclient/Login.xhtml"
_CLIENT_URL = _WC_BASE + "/webclient/WebClient.xhtml"
_BULLETS    = "\u2022" * 8   # bullet display in password field; real password → value_hinput
_BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 "
    "Safari/537.36 Edg/124.0.0.0"
)

# JSF component IDs confirmed by live browser cURL capture
_NAV_RENDER   = (
    "@widgetVar(navFilesTree) messages fileListForm "
    "breadcrumbForm toolBarForm specialFooterUploader"
)
_NAV_ROW_SUFFIX = "j_id_93"
_DL_SUFFIX  = "j_id_96"   # per-row filename link (triggers download/open)
_F5_SUPPORT_ID_PATTERN = re.compile(
    r"support\s+ID\s+is\s*:\s*(?:<|&lt;)?\s*([0-9]+)",
    re.IGNORECASE,
)

# Transient connection failures worth retrying after a pool flush. The F5/proxy
# kills idle pooled sockets during the long Zoho upload/email phase, and the
# reset surfaces either as ConnectionError/ProxyError or as a broken chunked
# response (ChunkedEncodingError).
_CONN_ERRORS = (
    requests.exceptions.ConnectionError,
    requests.exceptions.ChunkedEncodingError,
)

_AJAX_HEADERS = {
    "Faces-Request":    "partial/ajax",
    "X-Requested-With": "XMLHttpRequest",
    "Content-Type":     "application/x-www-form-urlencoded; charset=UTF-8",
    "Accept":           "application/xml, text/xml, */*; q=0.01",
    "Origin":           _WC_BASE,
    "Referer":          _CLIENT_URL,
}

_ROOT_SOURCE       = "j_id_7j:j_id_7k"
_FILE_TABLE        = "fileListForm:j_id_8w"
_RENAME_BUTTON     = "renameForm:j_id_71:btnRename"
_RENAME_NAME_FIELD = "renameForm:renameGrid:changedName"
_RENAME_RENDER     = "renameForm:renamePanel fileListForm messages @widgetVar(navFilesTree)"

# Archive retry budget. Round 1 is the proactive fresh login at the start of
# move_to_archive; later rounds are additional hard re-logins. Each round runs
# soft attempts (socket recycle + page reload) before the next EdgeDriver login.
_ARCHIVE_LOGIN_ROUNDS   = 2
_ARCHIVE_SOFT_ATTEMPTS  = 3
_BROWSER_ARCHIVE_ATTEMPTS = 3
_MESSAGE_ERROR_TOKENS = ("failed", "error", "not allowed", "not found", "invalid")
_ADAPTER_RETRY_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

# Browsers refuse to let page scripts set these; the browser supplies them.
_BROWSER_FORBIDDEN_HEADERS = {"origin", "referer", "user-agent", "content-length", "cookie"}

_BROWSER_XHR_SCRIPT = """
var method = arguments[0], url = arguments[1], body = arguments[2],
    headers = arguments[3] || {}, timeoutMs = arguments[4];
var done = arguments[arguments.length - 1];
try {
  var xhr = new XMLHttpRequest();
  xhr.open(method, url, true);
  xhr.timeout = timeoutMs;
  Object.keys(headers).forEach(function (name) {
    try { xhr.setRequestHeader(name, headers[name]); } catch (e) {}
  });
  xhr.onload = function () {
    done({status: xhr.status, text: xhr.responseText || '', url: xhr.responseURL || url,
          contentType: xhr.getResponseHeader('Content-Type') || ''});
  };
  xhr.onerror = function () { done({status: 0, text: '', url: url, error: 'network error'}); };
  xhr.ontimeout = function () { done({status: 0, text: '', url: url, error: 'timeout'}); };
  xhr.send(body);
} catch (e) {
  done({status: 0, text: '', url: url, error: String(e)});
}
"""

# Mirrors the requests login POST: real password in value_hinput, bullets in
# the display field. The prototype submit() skips onsubmit handlers so page JS
# cannot overwrite value_hinput with the bullet characters.
_BROWSER_LOGIN_SCRIPT = """
var user = arguments[0], password = arguments[1], bullets = arguments[2];
function field(name) { var els = document.getElementsByName(name); return els.length ? els[0] : null; }
var userField = field('username');
var passwordField = field('value_hinput');
if (!userField || !passwordField) { return 'missing-login-fields'; }
var form = userField.form || document.getElementById('loginForm');
if (!form) { return 'missing-login-form'; }
userField.value = user;
passwordField.value = password;
var display = field('value');
if (display) { display.value = bullets; }
var otp = field('j_id_1y');
if (otp) { otp.value = ''; }
if (!form.querySelector('input[name="loginForm_SUBMIT"]')) {
  var flag = document.createElement('input');
  flag.type = 'hidden'; flag.name = 'loginForm_SUBMIT'; flag.value = '1';
  form.appendChild(flag);
}
HTMLFormElement.prototype.submit.call(form);
return 'submitted';
"""


class _ArchiveFileMissing(RuntimeError):
    """The file to archive is not listed in the data folder."""


class _ArchiveVerifyUnavailable(RuntimeError):
    """The data-folder listing could not be fetched to confirm a rename."""


# Requests exceptions subclass OSError; OSError also covers the raw Windows
# FileNotFoundError(2) that can escape urllib3 when a proxied socket is torn down.
_TRANSIENT_HTTP_ERRORS = _CONN_ERRORS + (OSError,)
_ARCHIVE_RETRYABLE = _TRANSIENT_HTTP_ERRORS + (_ArchiveVerifyUnavailable,)


class _BrowserResponse:
    """Minimal requests.Response stand-in for in-browser XHR results."""

    def __init__(self, status_code: int, text: str, url: str, content_type: str = "") -> None:
        self.status_code = status_code
        self.text = text
        self.content = text.encode("utf-8")
        self.url = url
        self.headers = {"Content-Type": content_type}


class _BrowserTransport:
    """
    Sends WebClient HTTP requests from inside a logged-in Selenium page via
    XMLHttpRequest, so they carry the browser's own TLS fingerprint, cookies
    and any F5 ASM hooks on XHR.
    """

    def __init__(self, driver) -> None:
        self._driver = driver

    @staticmethod
    def _browser_headers(headers: Optional[Dict[str, str]]) -> Dict[str, str]:
        return {
            name: value
            for name, value in (headers or {}).items()
            if name.lower() not in _BROWSER_FORBIDDEN_HEADERS
        }

    def _send(
        self,
        method: str,
        url: str,
        body: Optional[str],
        headers: Optional[Dict[str, str]],
        timeout: int,
    ) -> _BrowserResponse:
        try:
            self._driver.set_script_timeout(timeout + 15)
            result = self._driver.execute_async_script(
                _BROWSER_XHR_SCRIPT,
                method, url, body, self._browser_headers(headers), timeout * 1000,
            )
        except (TimeoutException, WebDriverException) as exc:
            raise requests.exceptions.ConnectionError(
                f"Browser XHR {method} {url} failed: {exc}"
            ) from exc
        if not result or not result.get("status"):
            error = (result or {}).get("error", "no response")
            raise requests.exceptions.ConnectionError(
                f"Browser XHR {method} {url} failed: {error}"
            )
        return _BrowserResponse(
            int(result["status"]),
            result.get("text") or "",
            result.get("url") or url,
            result.get("contentType") or "",
        )

    def post(self, url: str, data: dict, headers: Optional[Dict[str, str]] = None, timeout: int = 20):
        return self._send("POST", url, urlencode(data), headers, timeout)

    def get(self, url: str, timeout: int = 20):
        return self._send("GET", url, None, None, timeout)


class SFTPHandler:
    """
    Wraps GoAnywhere MFT WebClient (JSF session) for file listing,
    download, and archive operations.
    Use as a context manager:

        with SFTPHandler() as sftp:
            files = sftp.list_data_files()
    """

    def __init__(self) -> None:
        self._session: Optional[requests.Session] = None
        self._vs: str = ""          # current JSF ViewState token (fileListForm / toolBarForm)
        self._rename_vs: str = ""   # ViewState for renameForm (separate JSF view root)
        self._data_row_index: Optional[int] = None  # cached root-listing row index for data subfolder
        self._data_html: Optional[str] = None  # current data-folder listing
        self._connected: bool = False
        self._last_login_error: str = ""
        # When set, WebClient AJAX/GET traffic goes through a logged-in browser
        # page instead of the requests session (archive fallback only).
        self._transport: Optional[_BrowserTransport] = None
        # True once a rename POST for the current archive move has been sent;
        # the server may have applied it even if the response was lost.
        self._archive_submitted: bool = False

    # ── internal helpers ──────────────────────────────────────────────────────

    def _extract_vs(self, html: str) -> str:
        # In AJAX partial responses, ViewState comes as a dedicated CDATA update:
        # <update id="j_id__v_0:javax.faces.ViewState:1"><![CDATA[...]]></update>
        m = re.search(r'<update id="[^"]*ViewState[^"]*"><!\[CDATA\[([^\]]+)\]\]>', html)
        if m:
            return m.group(1).strip()
        # Fallback for full HTML pages: <input name="javax.faces.ViewState" value="...">
        m = re.search(r'javax\.faces\.ViewState[^>]+value="([^"]+)"', html)
        return m.group(1) if m else ""

    def _extract_rename_vs(self, html: str) -> str:
        """Extract renameForm's dedicated ViewState from a full WebClient page."""
        rename_vs_m = re.search(
            r'<form[^>]+id="renameForm".*?'
            r'name="javax\.faces\.ViewState"[^>]+value="([^"]+)"',
            html, re.DOTALL,
        )
        return rename_vs_m.group(1) if rename_vs_m else ""

    def _apply_viewstates_from_page(self, html: str) -> None:
        """Refresh main and rename ViewStates from a full WebClient HTML page."""
        vs = self._extract_vs(html)
        if vs:
            self._vs = vs
        rename_vs = self._extract_rename_vs(html)
        if rename_vs:
            self._rename_vs = rename_vs

    @staticmethod
    def _extract_f5_support_id(page_content: str) -> str:
        """Return the F5 support ID displayed on a WAF rejection page."""
        match = _F5_SUPPORT_ID_PATTERN.search(page_content)
        return match.group(1) if match else ""

    @staticmethod
    def _f5_rejection_message(response: requests.Response, stage: str) -> str:
        """Describe an F5 rejection response, including its support ID."""
        if "Request Rejected" not in response.text:
            return ""

        message = f"F5 WAF rejected the {stage} request."
        support_id = SFTPHandler._extract_f5_support_id(response.text)
        if support_id:
            message += f" F5 support ID: {support_id}."
        return message

    @staticmethod
    def _resolve_edge_driver_path() -> str:
        """Return the configured or first locally installed msedgedriver.exe, or ''."""
        configured = (getattr(config, "SFTP_EDGE_DRIVER_PATH", "") or "").strip()
        if configured:
            return configured
        candidates = (
            r"C:\SFTP\edgedriver\msedgedriver.exe",
            r"C:\WebDriver\msedgedriver.exe",
            shutil.which("msedgedriver.exe") or "",
        )
        return next(
            (candidate for candidate in candidates if candidate and Path(candidate).is_file()),
            "",
        )

    @staticmethod
    def _new_browser_driver():
        """Start the configured headless browser (Chrome or local EdgeDriver)."""
        browser = config.SFTP_BROWSER
        if browser not in {"chrome", "edge"}:
            raise RuntimeError(
                f"Unsupported SFTP_BROWSER '{browser}'. Use 'chrome' or 'edge'."
            )

        opts = Options() if browser == "chrome" else EdgeOptions()
        opts.add_argument("--headless=new")
        opts.add_argument("--no-sandbox")
        opts.add_argument("--disable-dev-shm-usage")
        opts.add_argument("--ignore-certificate-errors")
        opts.add_argument("--log-level=3")
        opts.add_argument(f"--user-agent={_BROWSER_USER_AGENT}")
        opts.add_experimental_option("excludeSwitches", ["enable-logging"])

        if browser == "chrome":
            return webdriver.Chrome(options=opts)

        edge_driver_path = SFTPHandler._resolve_edge_driver_path()
        if not edge_driver_path:
            raise RuntimeError(
                "Microsoft Edge is selected, but msedgedriver.exe was not found. "
                "Install a driver matching the installed Edge version and place it at "
                r"C:\SFTP\edgedriver\msedgedriver.exe, or set "
                "SFTP_EDGE_DRIVER_PATH in .env. Selenium Manager was not used "
                "because this VM cannot reach the driver download site."
            )
        logger.info("Using local EdgeDriver: %s", edge_driver_path)
        return webdriver.Edge(
            service=EdgeService(executable_path=edge_driver_path),
            options=opts,
        )

    @staticmethod
    def _harvest_f5_cookies() -> List[dict]:
        """
        Use a headless Chrome browser to load the GoAnywhere login page,
        let the F5 BIG-IP ASM JavaScript challenge execute fully, then
        return all resulting cookies, including their domain and path, for
        transfer to requests without changing the F5-bound session identity.
        """
        logger.debug("Launching headless browser to pass F5 WAF JS challenge …")

        last_support_id = ""
        for attempt in range(1, 4):
            driver = SFTPHandler._new_browser_driver()
            try:
                driver.get(_LOGIN_URL)
                # Wait until the real JSF login form is present (ViewState input)
                WebDriverWait(driver, 20).until(
                    lambda d: d.find_elements("name", "javax.faces.ViewState")
                )
                cookies = driver.get_cookies()
                logger.debug(
                    "F5 challenge passed on attempt %d. Cookies harvested: %s",
                    attempt,
                    [cookie["name"] for cookie in cookies],
                )
                return cookies
            except TimeoutException:
                last_support_id = SFTPHandler._extract_f5_support_id(
                    driver.page_source
                )
                logger.warning(
                    "F5 challenge attempt %d/3 did not return the login form%s.",
                    attempt,
                    f" (support ID: {last_support_id})" if last_support_id else "",
                )
                if attempt < 3:
                    time.sleep(5)
            finally:
                driver.quit()

        message = "F5 WAF did not allow the automated login page request after 3 attempts."
        if last_support_id:
            message += f" F5 support ID: {last_support_id}."
        raise RuntimeError(message)

    def _login(self) -> bool:
        """Perform WebClient JSF form login. Returns True on success."""
        s = self._session

        # Always harvest F5 cookies via headless browser first.
        # The WAF fingerprints the very first request and hard-blocks raw
        # requests sessions before serving the JS challenge page.
        logger.debug("Harvesting F5 WAF cookies via headless browser …")
        try:
            f5_cookies = self._harvest_f5_cookies()
        except RuntimeError as exc:
            self._last_login_error = str(exc)
            logger.error("%s", self._last_login_error)
            return False
        for cookie in f5_cookies:
            s.cookies.set(
                cookie["name"],
                cookie["value"],
                domain=cookie.get("domain"),
                path=cookie.get("path", "/"),
            )

        # Step 1 – GET Login page with F5 cookies already set
        r0 = s.get(_LOGIN_URL, timeout=10)

        vs = self._extract_vs(r0.text)
        if not vs:
            self._last_login_error = self._f5_rejection_message(
                r0, "GoAnywhere login page"
            )
            if not self._last_login_error:
                self._last_login_error = "GoAnywhere login page did not return a ViewState."
            preview = re.sub(r"\s+", " ", r0.text[:400]).strip()
            logger.error(
                "%s Login page did not return a ViewState | status=%s | url=%s | content-type=%s | body-preview=%s",
                self._last_login_error,
                r0.status_code,
                r0.url,
                r0.headers.get("Content-Type", ""),
                preview,
            )
            return False

        # Step 2 – POST credentials
        r1 = s.post(
            _LOGIN_URL,
            data={
                "username":              config.SFTP_USERNAME,
                "value_hinput":          config.SFTP_PASSWORD,  # actual password
                "value":                 _BULLETS,               # display-only field
                "j_id_1y":              "",                     # OTP field (2FA disabled)
                "loginForm_SUBMIT":      "1",
                "javax.faces.ViewState": vs,
            },
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Origin":       _WC_BASE,
                "Referer":      _LOGIN_URL,
            },
            allow_redirects=True,
            timeout=15,
        )

        self._last_login_error = self._f5_rejection_message(
            r1, "GoAnywhere credential submission"
        )
        if self._last_login_error:
            logger.error(
                "%s | status=%s | response-url=%s | content-type=%s",
                self._last_login_error,
                r1.status_code,
                r1.url,
                r1.headers.get("Content-Type", ""),
            )
            return False

        if "WebClient.xhtml" not in r1.url and "fileListForm" not in r1.text:
            self._last_login_error = (
                "GoAnywhere credential submission did not complete."
            )
            preview = re.sub(r"\s+", " ", r1.text[:400]).strip()
            logger.error(
                "%s Login may have failed | status=%s | response-url=%s | content-type=%s | body-preview=%s",
                self._last_login_error,
                r1.status_code,
                r1.url,
                r1.headers.get("Content-Type", ""),
                preview,
            )
            return False

        # Step 3 – fetch WebClient page for a fresh ViewState
        rwc = s.get(_CLIENT_URL, timeout=10)
        self._apply_viewstates_from_page(rwc.text)
        if not self._vs:
            self._last_login_error = self._f5_rejection_message(
                rwc, "GoAnywhere WebClient page"
            )
            if not self._last_login_error:
                self._last_login_error = "GoAnywhere WebClient page did not return a ViewState."
            logger.error(
                "%s Could not obtain ViewState from WebClient.xhtml | status=%s | url=%s",
                self._last_login_error,
                rwc.status_code,
                rwc.url,
            )
            return False

        if not self._rename_vs:
            logger.warning("Could not extract renameForm ViewState from WebClient.xhtml")

        logger.info("[%s] WebClient login successful (user: %s)", _CONNECTION_NAME, config.SFTP_USERNAME)
        return True

    def _ajax_root_listing(self) -> Optional[str]:
        """
        Fetch the root folder listing via JSF AJAX (up to 3 attempts).
        Returns the inner HTML of fileListForm on success, None on failure.
        """
        for attempt in range(1, 4):
            r_root = self._post_ajax(
                {
                    "javax.faces.partial.ajax":    "true",
                    "javax.faces.source":          _ROOT_SOURCE,
                    "javax.faces.partial.execute": "@all",
                    "javax.faces.partial.render":  (
                        "fileListForm breadcrumbForm toolBarForm specialFooterUploader"
                    ),
                    _ROOT_SOURCE:                  _ROOT_SOURCE,
                    "j_id_7j_SUBMIT":              "1",
                    "javax.faces.ViewState":       self._vs,
                },
                timeout=15,
                retries=2,
                label="rootListing",
            )
            root_vs = self._extract_vs(r_root.text)
            if root_vs:
                self._vs = root_vs

            root_cdata = re.search(
                r'<update id="fileListForm"><!\[CDATA\[(.*?)\]\]>',
                r_root.text, re.DOTALL,
            )
            if root_cdata:
                return root_cdata.group(1)

            logger.warning(
                "Root listing attempt %d/3: no fileListForm CDATA (HTTP %s, %d bytes)",
                attempt, r_root.status_code, len(r_root.text),
            )
            time.sleep(2)

        logger.error("Failed to retrieve root folder listing after 3 attempts.")
        return None

    def _ajax_navigate_data(self) -> Optional[str]:
        """
        Navigate into the configured data subfolder via JSF AJAX.
        Returns the inner HTML of fileListForm on success, None on failure.

        Step A (root listing) is only run once per session to discover the
        row index of the data folder. The result is cached in
        self._data_row_index so subsequent calls skip Step A entirely —
        the server returns an empty listing when already inside the folder.

        Step B: click into the data folder using the cached row index.

        A dropped connection is not replayed in place (the folder click may
        already have been applied server-side); instead the page is reloaded,
        which resets the listing to home, and the navigation runs once more.
        """
        if self._data_html is not None:
            return self._data_html
        try:
            return self._ajax_navigate_data_once()
        except _TRANSIENT_HTTP_ERRORS as exc:
            logger.warning(
                "Data-folder navigation dropped (%s); reloading WebClient and retrying once.",
                exc,
            )
            self._flush_pool_and_refresh()
            return self._ajax_navigate_data_once()

    def _ajax_navigate_data_once(self) -> Optional[str]:
        if self._data_html is not None:
            return self._data_html

        data_dir = self._normalize_remote_dir(config.SFTP_DATA_DIR, "/")
        if data_dir == "/":
            self._data_html = self._ajax_root_listing()
            return self._data_html

        target_folder = data_dir.split("/")[-1]

        # ── Step A: discover data-folder row index (once per session) ──
        if self._data_row_index is None:
            root_html = self._ajax_root_listing()
            if root_html is None:
                return None

            folder_rows = re.findall(
                r'<tr[^>]+data-ri="(\d+)"[^>]+data-rk="([^"]+)"[^>]+class="([^"]+)"',
                root_html,
            )
            for ri, rk, rc in folder_rows:
                if "FolderItem" in rc and rk.strip().lower() == target_folder.lower():
                    self._data_row_index = int(ri)
                    break

            if self._data_row_index is None:
                available = [rk for _, rk, rc in folder_rows if "FolderItem" in rc]
                # After some reconnect/login flows, the JSF table may already be
                # positioned inside the target folder; in that state there may be
                # no FolderItem rows at all, only FileItem rows. Treat that
                # listing as the target folder instead of failing and forcing the
                # upload fallback path.
                if not available:
                    file_rows = self._parse_file_rows(root_html)
                    if file_rows:
                        logger.warning(
                            "Data folder '%s' not visible in root tree; using current listing "
                            "as data folder context (%d file rows).",
                            target_folder,
                            len(file_rows),
                        )
                        self._data_html = root_html
                        return self._data_html
                logger.error(
                    "Configured data folder '%s' not found in root listing. Available folders: %s",
                    target_folder, available,
                )
                return None
            logger.debug("Resolved '%s' folder at row index %d.", target_folder, self._data_row_index)

        nav_data_src = f"{_FILE_TABLE}:{self._data_row_index}:{_NAV_ROW_SUFFIX}"

        # ── Step B: click into the data folder ──────────────────────────────
        r = self._post_ajax(
            {
                "javax.faces.partial.ajax":    "true",
                "javax.faces.source":          nav_data_src,
                "javax.faces.partial.execute": "@all",
                "javax.faces.partial.render":  _NAV_RENDER,
                nav_data_src:                  nav_data_src,
                "fileListForm_SUBMIT":         "1",
                "javax.faces.ViewState":       self._vs,
            },
            timeout=15,
            retries=1,
            label="navigateData",
        )
        cdata = re.search(
            r'<update id="fileListForm"><!\[CDATA\[(.*?)\]\]>',
            r.text, re.DOTALL,
        )
        if not cdata:
            logger.error(
                "No fileListForm CDATA in navigate-to-data-folder response "
                "(HTTP %s, %d bytes)", r.status_code, len(r.text)
            )
            return None
        new_vs = self._extract_vs(r.text)
        if new_vs:
            self._vs = new_vs
        self._data_html = cdata.group(1)
        return self._data_html

    @staticmethod
    def _parse_file_rows(html: str) -> List[tuple]:
        """Return [(row_index, filename), ...] for FileItem rows in fileListForm HTML."""
        return [
            (int(ri), rk)
            for ri, rk, cls in re.findall(
                r'<tr[^>]+data-ri="(\d+)"[^>]+data-rk="([^"]+)"[^>]+class="([^"]+)"',
                html,
            )
            if "FileItem" in cls
        ]

    @staticmethod
    def _normalize_remote_dir(path_value: str, default: str) -> str:
        value = (path_value or default).strip() or default
        if not value.startswith("/"):
            value = "/" + value
        if len(value) > 1:
            value = value.rstrip("/")
        return value

    def _archive_destinations(self, remote_filename: str) -> List[str]:
        """Build archive destination candidates for rename-based move."""
        archive_dir = self._normalize_remote_dir(config.SFTP_ARCHIVE_DIR, "/archive")

        candidates = [f"{archive_dir}/{remote_filename}"]
        # Relative parent traversal (`../archive/...`) gets blocked by F5 on
        # this endpoint. Keep root-absolute archive targets only.
        sibling_path = f"/archive/{remote_filename}"
        if sibling_path not in candidates:
            candidates.append(sibling_path)
        return candidates

    def _invalidate_folder_cache(self) -> None:
        """Drop cached data-folder state after the server-side listing context changes."""
        self._data_html = None
        self._data_row_index = None

    def _recycle_http_adapters(self) -> None:
        """
        Drop half-open pooled sockets and remount adapters.

        Does not touch ViewState or folder cache — safe for in-place AJAX
        retries when only the TCP connection is dead. No-op while traffic is
        routed through the browser transport.
        """
        if self._transport is not None or self._session is None:
            return
        try:
            self._session.close()
        except Exception:
            pass
        self._mount_http_adapters()

    def _mount_http_adapters(self) -> None:
        # Read/response failures are only replayed for idempotent methods: a
        # JSF POST replayed at the socket layer can re-run an action the server
        # already applied. POSTs are retried by _post_ajax and the archive loop,
        # which re-check folder state first. Connection-setup failures are
        # still retried for every method.
        _retry = Retry(
            total=3, read=3, connect=3,
            backoff_factor=0.5, allowed_methods=_ADAPTER_RETRY_METHODS,
            raise_on_status=False,
        )
        self._session.mount("https://", HTTPAdapter(max_retries=_retry))
        self._session.mount("http://", HTTPAdapter(max_retries=_retry))

    def _http_post(self, data: dict, *, timeout: int, headers: Optional[dict] = None):
        if self._transport is not None:
            return self._transport.post(
                _CLIENT_URL, data=data, headers=headers or _AJAX_HEADERS, timeout=timeout,
            )
        return self._session.post(
            _CLIENT_URL, headers=headers or _AJAX_HEADERS, timeout=timeout, data=data,
        )

    def _http_get(self, url: str, *, timeout: int):
        if self._transport is not None:
            return self._transport.get(url, timeout=timeout)
        return self._session.get(url, timeout=timeout)

    def _reload_client_page(self) -> None:
        """GET WebClient.xhtml and refresh both ViewStates."""
        rwc = self._http_get(_CLIENT_URL, timeout=15)
        # Force full body read so urllib3 does not keep a broken socket around.
        _ = rwc.content
        # A fresh WebClient.xhtml load resets the UI to the home/root listing.
        # Any previously cached /data navigation is therefore invalid.
        self._invalidate_folder_cache()
        self._apply_viewstates_from_page(rwc.text)

    def _flush_pool_and_refresh(self) -> None:
        """Replace adapters (flushes socket pool, preserves cookies) then refresh ViewStates."""
        self._recycle_http_adapters()
        self._reload_client_page()
        logger.debug("Connection pool flushed. ViewStates refreshed; data-folder cache cleared.")

    def _soft_recover(self) -> None:
        """Socket recycle + page reload without a new login. Never raises on transient errors."""
        try:
            self._flush_pool_and_refresh()
        except _TRANSIENT_HTTP_ERRORS as exc:
            logger.warning("Soft recovery page reload failed: %s", exc)
            self._recycle_http_adapters()
            self._invalidate_folder_cache()

    def _post_ajax(
        self,
        data: dict,
        *,
        timeout: int = 20,
        retries: int = 3,
        label: str = "AJAX",
        viewstate_attr: str = "_vs",
    ) -> requests.Response:
        """
        POST a JSF AJAX request with soft connection recovery.

        Fully reads the response body on success (avoids Windows tempfile /
        broken-chunk FileNotFoundError fallout). On connection drops, recycles
        sockets only (keeps ViewState + folder context) and retries.

        *viewstate_attr* names which instance attribute supplies ViewState on
        each attempt (``_vs`` or ``_rename_vs``).
        """
        last_exc: Optional[Exception] = None
        for attempt in range(1, retries + 1):
            payload = dict(data)
            if "javax.faces.ViewState" in payload:
                payload["javax.faces.ViewState"] = (
                    getattr(self, viewstate_attr, None) or self._vs
                )
            try:
                response = self._http_post(payload, timeout=timeout)
                # Eagerly materialize body while the socket is still alive.
                _ = response.content
                return response
            except _TRANSIENT_HTTP_ERRORS as exc:
                last_exc = exc
                logger.warning(
                    "%s connection dropped (attempt %d/%d): %s",
                    label, attempt, retries, exc,
                )
                if attempt >= retries:
                    break
                self._recycle_http_adapters()
                time.sleep(min(2 * attempt, 6))
        assert last_exc is not None
        raise last_exc

    def _locate_file_in_data(self, remote_filename: str) -> Tuple[str, int]:
        """
        Ensure the session is in the data folder and return (listing_html, row_index)
        for *remote_filename*.
        """
        html = self._ajax_navigate_data()
        if html is None:
            raise RuntimeError("Could not refresh file listing before move.")
        row_index = self._find_row_index(html, remote_filename)
        if row_index is None:
            raise _ArchiveFileMissing(
                f"File '{remote_filename}' not found in {config.SFTP_DATA_DIR}. "
                f"Available: {[rk for _, rk in self._parse_file_rows(html)]}"
            )
        return html, row_index

    @staticmethod
    def _find_row_index(html: str, remote_filename: str) -> Optional[int]:
        return next(
            (ri for ri, rk in SFTPHandler._parse_file_rows(html) if rk == remote_filename),
            None,
        )

    @staticmethod
    def _selection_fields(remote_filename: str, row_index: int) -> Dict[str, str]:
        """
        DataTable selection params for fileListForm. Sent inside the action
        request itself (with fileListForm in partial.execute) so JSF applies
        the selection in the same lifecycle; there is deliberately no separate
        row-selection AJAX call, which the F5/proxy kept tearing down.
        """
        return {
            f"{_FILE_TABLE}_instantSelectedRowKey": remote_filename,
            f"{_FILE_TABLE}_selection":             remote_filename,
            f"{_FILE_TABLE}_selectedRowKey":        remote_filename,
            f"{_FILE_TABLE}_selectedRowIndex":      str(row_index),
            "fileListForm_SUBMIT":                  "1",
        }

    @staticmethod
    def _build_rename_payload(
        remote_filename: str,
        new_path: str,
        row_index: int,
        viewstate: str,
        execute: str = "renameForm fileListForm",
    ) -> Dict[str, str]:
        """renameForm submit that moves *remote_filename* to *new_path*."""
        payload = {
            "javax.faces.partial.ajax":    "true",
            "javax.faces.source":          _RENAME_BUTTON,
            "javax.faces.partial.execute": execute,
            "javax.faces.partial.render":  _RENAME_RENDER,
            _RENAME_NAME_FIELD:            new_path,
            _RENAME_BUTTON:                _RENAME_BUTTON,
            "renameForm_SUBMIT":           "1",
        }
        payload.update(SFTPHandler._selection_fields(remote_filename, row_index))
        payload["javax.faces.ViewState"] = viewstate
        return payload

    @staticmethod
    def _server_message_text(response_text: str) -> str:
        """Plain text of the <update id="messages"> block of a JSF partial response."""
        msg_cdata = re.search(
            r'<update id="messages"><!\[CDATA\[(.*?)\]\]>', response_text, re.DOTALL
        )
        if not msg_cdata:
            return ""
        return " ".join(re.sub(r"<[^>]+>", " ", msg_cdata.group(1)).split())

    @staticmethod
    def _message_indicates_error(message: str) -> bool:
        lowered = message.lower()
        return bool(message) and any(token in lowered for token in _MESSAGE_ERROR_TOKENS)

    def _reload_rename_viewstate(self) -> None:
        """Pull a fresh renameForm ViewState without assuming current folder context."""
        self._reload_client_page()
        if not self._rename_vs:
            raise RuntimeError("renameForm ViewState not available after page refresh.")

    # ── public API ────────────────────────────────────────────────────────────

    def connect(self) -> None:
        """
        Establish and validate a WebClient session.
        Raises RuntimeError if login fails.
        """
        logger.info(
            "[%s] Connecting to GoAnywhere WebClient at %s as '%s' …",
            _CONNECTION_NAME, _WC_BASE, config.SFTP_USERNAME,
        )
        self._session = requests.Session()
        self._session.verify = False
        self._session.headers["User-Agent"] = _BROWSER_USER_AGENT
        # Keep environment proxy settings for the main session — login and
        # listing already work through them. The archive Upload request has
        # its own direct-connection fallback if the proxy resets it.
        self._session.proxies = {"https": None, "http": None}
        self._mount_http_adapters()
        if not self._login():
            raise RuntimeError(self._last_login_error or (
                "GoAnywhere WebClient login failed – "
                "check credentials and 2FA settings."
            ))
        # A (re-)login invalidates any cached folder state.
        self._invalidate_folder_cache()
        self._connected = True
        logger.info("[%s] GoAnywhere WebClient session established.", _CONNECTION_NAME)

    def disconnect(self) -> None:
        """Close the HTTP session."""
        if self._session:
            try:
                self._session.get(_WC_BASE + "/webclient/logout", timeout=5)
            except Exception:
                pass
            self._session.close()
            self._session = None
        self._connected = False
        logger.debug("GoAnywhere WebClient session closed.")

    def __enter__(self) -> "SFTPHandler":
        self.connect()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.disconnect()

    # ── File Operations ───────────────────────────────────────────────────────

    def list_data_files(self) -> List[str]:
        """
        List file names found in the configured data folder (SFTP_DATA_DIR).
        Folder entries are ignored — only FileItem rows are returned.
        Files starting with 'archive_' are skipped.
        """
        if not self._connected:
            raise RuntimeError("Not connected. Call connect() first.")

        html = self._ajax_navigate_data()
        if html is None:
            raise RuntimeError(f"Failed to retrieve {config.SFTP_DATA_DIR} listing.")

        all_files = [rk for _, rk in self._parse_file_rows(html)]
        pattern = (config.SFTP_FILE_PATTERN or "*").strip() or "*"

        filtered_files = [f for f in all_files if fnmatch(f, pattern)]
        filenames = [f for f in filtered_files if not f.lower().startswith("archive_")]
        skipped = [f for f in all_files if f not in filtered_files or f.lower().startswith("archive_")]

        if skipped:
            logger.info(
                "Skipping %d file(s) due to archive_ prefix or pattern '%s': %s",
                len(skipped),
                pattern,
                skipped,
            )
        logger.info(
            "Found %d file(s) to process in %s (pattern '%s'): %s",
            len(filenames),
            config.SFTP_DATA_DIR,
            pattern,
            filenames,
        )
        return filenames

    def download_file(self, remote_filename: str) -> Path:
        """
        Download *remote_filename* from the configured data location (root
        folder when SFTP_DATA_DIR is '/') into a local temp file.
        Returns the Path of the downloaded file.

        GoAnywhere WebClient downloads a file via full-page form submit:
          PrimeFaces.addSubmitParam('fileListForm', {<row_key>: <row_key>}).submit('fileListForm')
        The row key pattern is: fileListForm:j_id_8w:N:j_id_96
        """
        if not self._connected:
            raise RuntimeError("Not connected. Call connect() first.")

        html = self._ajax_navigate_data()
        if html is None:
            raise RuntimeError("Could not refresh file listing before download.")

        rows = self._parse_file_rows(html)
        row_index = next((ri for ri, rk in rows if rk == remote_filename), None)
        if row_index is None:
            raise FileNotFoundError(
                f"File '{remote_filename}' not found in {config.SFTP_DATA_DIR}. "
                f"Available: {[rk for _, rk in rows]}"
            )

        submit_key = f"fileListForm:j_id_8w:{row_index}:{_DL_SUFFIX}"
        logger.info(
            "Downloading '%s' (row %d, key %s)…",
            remote_filename, row_index, submit_key,
        )

        r = self._session.post(
            _CLIENT_URL,
            data={
                "fileListForm_SUBMIT":   "1",
                submit_key:              submit_key,
                "javax.faces.ViewState": self._vs,
            },
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Origin":       _WC_BASE,
                "Referer":      _CLIENT_URL,
            },
            stream=True,
            timeout=60,
        )

        # Determine local filename from Content-Disposition or fall back
        cd = r.headers.get("Content-Disposition", "")
        local_name = remote_filename
        m = re.search(
            r'filename[^;=\n]*=(?:(["\'])(.+?)\1|([^;\n]+))', cd, re.IGNORECASE
        )
        if m:
            local_name = (m.group(2) or m.group(3) or remote_filename).strip()

        tmp_dir = Path(tempfile.gettempdir()) / "crown_downloads"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        local_path = tmp_dir / local_name

        with open(local_path, "wb") as fh:
            for chunk in r.iter_content(chunk_size=65536):
                if chunk:
                    fh.write(chunk)

        logger.info(
            "Downloaded '%s' → %s (%d bytes)",
            remote_filename, local_path, local_path.stat().st_size,
        )
        return local_path

    def move_to_archive(self, remote_filename: str, local_path: Path) -> None:
        """
        Archive *remote_filename* by renaming it to <SFTP_ARCHIVE_DIR>/<filename>.

        1. Fresh WebClient login: the session that lived through the Zoho
           phase is discarded rather than reused.
        2. renameForm AJAX submit carrying the file selection itself (no
           separate row-selection request). Dropped connections are soft-retried
           (socket recycle + page reload) before one more fresh login.
        3. If the requests path cannot finish, the same rename runs from a
           headless browser logged in to WebClient.

        *local_path* is unused: the /webclient/Upload fallback stays disabled
        because the F5 blocks it.
        """
        if not self._connected:
            raise RuntimeError("Not connected. Call connect() first.")

        self._archive_submitted = False
        try:
            requests_error = self._archive_via_requests(remote_filename)
            if requests_error is None:
                return
            logger.warning(
                "Requests-based archive of '%s' did not complete (%s); "
                "falling back to a browser-driven rename.",
                remote_filename, requests_error,
            )
            try:
                self._archive_via_browser(remote_filename)
                return
            except _ArchiveFileMissing:
                raise
            except Exception as exc:
                browser_error = f"{type(exc).__name__}: {exc}"
                logger.error(
                    "Browser archive fallback failed for '%s': %s",
                    remote_filename, browser_error,
                )
            raise RuntimeError(
                f"Archive move failed for '{remote_filename}'. "
                f"Requests path: {requests_error}. Browser fallback: {browser_error}"
            )
        except _ArchiveFileMissing as exc:
            raise RuntimeError(
                f"Archive move failed for '{remote_filename}'. {exc}"
            ) from exc
        finally:
            self._archive_submitted = False
            if not self._connected:
                self._reconnect_quietly()

    def _archive_via_requests(self, remote_filename: str) -> Optional[str]:
        """Run the rename over requests. Returns None on success, else the last error."""
        last_error = ""
        for login_round in range(1, _ARCHIVE_LOGIN_ROUNDS + 1):
            reason = (
                "discarding the post-Zoho session"
                if login_round == 1
                else f"soft retries exhausted, re-login {login_round}/{_ARCHIVE_LOGIN_ROUNDS}"
            )
            if not self._fresh_login(reason):
                return f"fresh login failed: {self._last_login_error or 'unknown error'}"

            for soft_attempt in range(1, _ARCHIVE_SOFT_ATTEMPTS + 1):
                try:
                    self._rename_to_archive(remote_filename)
                    return None
                except _ArchiveFileMissing:
                    raise
                except _ARCHIVE_RETRYABLE as exc:
                    last_error = f"{type(exc).__name__}: {exc}"
                    logger.warning(
                        "Archive rename for '%s' hit a transient failure "
                        "(soft %d/%d, login %d/%d): %s",
                        remote_filename, soft_attempt, _ARCHIVE_SOFT_ATTEMPTS,
                        login_round, _ARCHIVE_LOGIN_ROUNDS, last_error,
                    )
                    if soft_attempt < _ARCHIVE_SOFT_ATTEMPTS:
                        time.sleep(2 * soft_attempt)
                        self._soft_recover()
                except Exception as exc:
                    # The server or F5 refused/ignored the rename; another
                    # requests login will not change that, the browser might.
                    return f"{type(exc).__name__}: {exc}"
        return last_error or "rename retries exhausted"

    def _fresh_login(self, reason: str) -> bool:
        """disconnect() + connect(). Returns False (and logs) if the login fails."""
        logger.info("[%s] Fresh WebClient login for archive (%s).", _CONNECTION_NAME, reason)
        try:
            self.disconnect()
        except Exception:
            pass
        self._vs = ""
        self._rename_vs = ""
        self._invalidate_folder_cache()
        try:
            self.connect()
        except Exception as exc:
            self._connected = False
            self._last_login_error = str(exc)
            logger.error("Fresh WebClient login failed: %s", exc)
            return False
        return True

    def _reconnect_quietly(self) -> None:
        """Best-effort reconnect so later list/download calls still have a session."""
        try:
            self.connect()
        except Exception as exc:
            logger.error("Could not re-establish the WebClient session after archiving: %s", exc)

    def _archive_via_browser(self, remote_filename: str) -> None:
        """
        Fallback: log a headless browser in to WebClient and run the same
        rename/verify sequence through in-page XMLHttpRequest calls.
        """
        logger.info("Starting browser-driven archive move for '%s' …", remote_filename)
        driver = self._new_browser_driver()
        saved_viewstates = (self._vs, self._rename_vs)
        try:
            self._browser_login(driver)
            self._transport = _BrowserTransport(driver)
            self._vs = ""
            self._rename_vs = ""
            self._invalidate_folder_cache()

            last_exc: Optional[Exception] = None
            for attempt in range(1, _BROWSER_ARCHIVE_ATTEMPTS + 1):
                try:
                    if not self._vs:
                        self._reload_client_page()
                        if not self._vs:
                            raise RuntimeError(
                                "Browser WebClient page did not expose a ViewState."
                            )
                    self._rename_to_archive(remote_filename)
                    logger.info("'%s' archived via browser fallback.", remote_filename)
                    return
                except _ARCHIVE_RETRYABLE as exc:
                    last_exc = exc
                    logger.warning(
                        "Browser archive attempt %d/%d for '%s' hit a transient failure: %s",
                        attempt, _BROWSER_ARCHIVE_ATTEMPTS, remote_filename, exc,
                    )
                    if attempt < _BROWSER_ARCHIVE_ATTEMPTS:
                        time.sleep(2 * attempt)
                        self._soft_recover()
            raise RuntimeError(f"browser rename retries exhausted: {last_exc}")
        finally:
            self._transport = None
            self._vs, self._rename_vs = saved_viewstates
            self._invalidate_folder_cache()
            try:
                driver.quit()
            except Exception:
                pass

    @staticmethod
    def _browser_has_client(driver) -> bool:
        return bool(driver.find_elements("id", "fileListForm"))

    def _browser_wait_for_client(self, driver, timeout: int) -> bool:
        """Wait until the browser shows the WebClient file list (or an F5 rejection)."""
        try:
            WebDriverWait(
                driver, timeout, ignored_exceptions=(WebDriverException,)
            ).until(
                lambda d: self._browser_has_client(d) or "Request Rejected" in d.page_source
            )
        except TimeoutException:
            return False
        return self._browser_has_client(driver)

    def _browser_adopt_session_cookies(self, driver) -> bool:
        """Copy the requests session cookies into the browser and open WebClient."""
        if self._session is None or not self._connected:
            return False
        try:
            for cookie in self._session.cookies:
                entry = {"name": cookie.name, "value": cookie.value, "path": cookie.path or "/"}
                if cookie.secure:
                    entry["secure"] = True
                try:
                    driver.add_cookie(entry)
                except WebDriverException as exc:
                    logger.debug("Browser refused cookie %s: %s", cookie.name, exc)
            driver.get(_CLIENT_URL)
        except WebDriverException as exc:
            logger.warning("Could not open WebClient with session cookies: %s", exc)
            return False
        return self._browser_wait_for_client(driver, 30)

    def _browser_login(self, driver) -> None:
        """Log *driver* in to WebClient and leave it on WebClient.xhtml."""
        driver.set_page_load_timeout(60)
        driver.get(_LOGIN_URL)
        try:
            WebDriverWait(driver, 30, ignored_exceptions=(WebDriverException,)).until(
                lambda d: d.find_elements("name", "username") or self._browser_has_client(d)
            )
        except TimeoutException:
            support_id = self._extract_f5_support_id(driver.page_source)
            raise RuntimeError(
                "Browser could not load the GoAnywhere login form"
                + (f" (F5 support ID: {support_id})" if support_id else "")
                + "."
            )

        if not self._browser_has_client(driver):
            outcome = driver.execute_script(
                _BROWSER_LOGIN_SCRIPT, config.SFTP_USERNAME, config.SFTP_PASSWORD, _BULLETS,
            )
            logged_in = outcome == "submitted" and self._browser_wait_for_client(driver, 45)
            if not logged_in:
                logger.warning(
                    "Browser form login did not reach WebClient (%s); "
                    "trying the requests session cookies.",
                    outcome,
                )
                if not self._browser_adopt_session_cookies(driver):
                    support_id = self._extract_f5_support_id(driver.page_source)
                    raise RuntimeError(
                        f"Browser WebClient login failed ({outcome})"
                        + (f"; F5 support ID: {support_id}" if support_id else "")
                        + "."
                    )

        if "WebClient.xhtml" not in driver.current_url:
            driver.get(_CLIENT_URL)
        if not self._browser_wait_for_client(driver, 30):
            raise RuntimeError("Browser login did not reach the WebClient file list.")
        logger.info("[%s] Browser WebClient login successful.", _CONNECTION_NAME)

    def _rename_to_archive(self, remote_filename: str) -> None:
        """
        Move *remote_filename* to the archive folder via the renameForm submit.

        Each destination is tried with the renameForm ViewState first and, if
        the server answers but the file is still in the data folder, once more
        with the main ViewState and ``@all`` execute. Transient failures raise
        an ``_ARCHIVE_RETRYABLE`` error; refused/ignored renames raise
        RuntimeError.
        """
        row_index = self._row_for_archive(remote_filename)
        if row_index is None:
            return
        if not self._rename_vs:
            self._reload_rename_viewstate()
            row_index = self._row_for_archive(remote_filename)
            if row_index is None:
                return

        destinations = self._archive_destinations(remote_filename)
        logger.info(
            "Moving '%s' via rename from row %d. Destination candidates: %s",
            remote_filename, row_index, destinations,
        )

        variants = (
            ("_rename_vs", "renameForm fileListForm", "renameForm ViewState"),
            ("_vs", "@all", "main ViewState"),
        )
        last_error = ""
        for new_path in destinations:
            for vs_attr, execute, vs_label in variants:
                viewstate = getattr(self, vs_attr)
                if not viewstate:
                    continue
                logger.info(
                    "Submitting rename for '%s' → '%s' (row %d, %s, execute=%s)",
                    remote_filename, new_path, row_index, vs_label, execute,
                )
                self._archive_submitted = True
                response = self._post_ajax(
                    self._build_rename_payload(
                        remote_filename, new_path, row_index, viewstate, execute,
                    ),
                    timeout=20,
                    retries=1,
                    label=f"rename[{remote_filename}→{new_path}, {vs_label}]",
                    viewstate_attr=vs_attr,
                )
                logger.debug(
                    "renameForm submit: HTTP %s, %d bytes",
                    response.status_code, len(response.text),
                )
                new_vs = self._extract_vs(response.text)
                if new_vs:
                    self._vs = new_vs
                rename_vs_after = self._extract_rename_vs(response.text)
                if rename_vs_after:
                    self._rename_vs = rename_vs_after

                msg_text = self._server_message_text(response.text)
                if msg_text:
                    log = logger.warning if self._message_indicates_error(msg_text) else logger.info
                    log("Server message after rename to '%s': %s", new_path, msg_text[:200])
                rejection = self._f5_rejection_message(
                    response, "GoAnywhere rename archive submission"
                )

                # Judge by the listing, not the response: a replayed submit can
                # report an error for a rename the first attempt already applied.
                still_present = self._file_still_in_data(remote_filename)
                if still_present is False:
                    logger.info(
                        "'%s' successfully moved to %s (%s).",
                        remote_filename, new_path.rsplit("/", 1)[0], vs_label,
                    )
                    return
                if still_present is None:
                    raise _ArchiveVerifyUnavailable(
                        f"Could not list {config.SFTP_DATA_DIR} to verify the rename of "
                        f"'{remote_filename}' to '{new_path}'."
                    )

                if rejection:
                    last_error = rejection
                elif response.status_code >= 400:
                    last_error = (
                        f"Rename-move attempt to '{new_path}' failed with "
                        f"HTTP {response.status_code}."
                    )
                else:
                    last_error = (
                        f"Rename-move attempt to '{new_path}' ({vs_label}) returned "
                        f"HTTP {response.status_code} but '{remote_filename}' is still "
                        f"present in {config.SFTP_DATA_DIR}."
                    )
                    if msg_text:
                        last_error += f" Server message: {msg_text[:200]}"
                logger.warning("%s", last_error)
                row_index = self._row_for_archive(remote_filename)
                if row_index is None:
                    return
                if rejection or response.status_code >= 400:
                    break

        raise RuntimeError(last_error or f"Archive move failed for '{remote_filename}'.")

    def _row_for_archive(self, remote_filename: str) -> Optional[int]:
        """
        Row index of *remote_filename* in the data folder, or None when it is
        already gone after a rename this archive move submitted (the response
        was lost but the server applied it).
        """
        try:
            _, row_index = self._locate_file_in_data(remote_filename)
        except _ArchiveFileMissing:
            if self._archive_submitted:
                logger.warning(
                    "'%s' is no longer in %s after an earlier rename submission whose "
                    "outcome was not confirmed; treating the archive move as complete.",
                    remote_filename, config.SFTP_DATA_DIR,
                )
                return None
            raise
        return row_index

    def _file_still_in_data(self, remote_filename: str, checks: int = 3) -> Optional[bool]:
        """
        True/False whether *remote_filename* is still listed in the data folder,
        or None if no listing could be fetched. Each check reloads
        WebClient.xhtml (resets to home) before navigating, so a stale folder
        context cannot hide the result. Connection drops only trigger a socket
        recycle here, never a new login.
        """
        listed = False
        for check in range(1, checks + 1):
            try:
                self._reload_client_page()
                html = self._ajax_navigate_data()
            except _TRANSIENT_HTTP_ERRORS as exc:
                logger.warning(
                    "Verification listing %d/%d for '%s' dropped: %s",
                    check, checks, remote_filename, exc,
                )
                self._recycle_http_adapters()
                self._invalidate_folder_cache()
                time.sleep(2 * check)
                continue
            if html is None:
                time.sleep(2)
                continue
            listed = True
            if self._find_row_index(html, remote_filename) is None:
                return False
            if check < checks:
                time.sleep(2)
        return True if listed else None

    def _upload_and_delete(self, remote_filename: str, local_path: Path) -> None:
        """
        Fallback archive: upload the local copy to SFTP_ARCHIVE_DIR, then
        delete the source file from SFTP_DATA_DIR via the delete toolbar action.
        """
        archive_dir = self._normalize_remote_dir(config.SFTP_ARCHIVE_DIR, "/archive")
        logger.info("Uploading '%s' to archive folder '%s' …", remote_filename, archive_dir)

        upload_url = _WC_BASE + "/webclient/Upload"
        r_up = None
        last_exc: Optional[Exception] = None
        for attempt in range(1, 4):
            try:
                with open(local_path, "rb") as fh:
                    r_up = self._session.post(
                        upload_url,
                        data={"uploadPath": archive_dir, "javax.faces.ViewState": self._vs},
                        files={"file": (remote_filename, fh, "application/octet-stream")},
                        headers={"Referer": _CLIENT_URL},
                        timeout=120,
                    )
                break
            except requests.exceptions.ConnectionError as exc:
                # ProxyError is a ConnectionError subclass — the corporate proxy
                # may reset large multipart uploads. Flush the pool and retry.
                last_exc = exc
                logger.warning(
                    "Archive upload attempt %d/3 for '%s' dropped: %s",
                    attempt, remote_filename, exc,
                )
                if attempt < 3:
                    self._flush_pool_and_refresh()
                    time.sleep(2)
        if r_up is None:
            # Final fallback: one direct request bypassing the proxy entirely.
            logger.warning(
                "Retrying archive upload for '%s' on a direct connection (proxy bypassed).",
                remote_filename,
            )
            with requests.Session() as direct:
                direct.verify = False
                direct.trust_env = False
                direct.cookies.update(self._session.cookies)
                direct.headers["User-Agent"] = _BROWSER_USER_AGENT
                with open(local_path, "rb") as fh:
                    try:
                        r_up = direct.post(
                            upload_url,
                            data={"uploadPath": archive_dir, "javax.faces.ViewState": self._vs},
                            files={"file": (remote_filename, fh, "application/octet-stream")},
                            headers={"Referer": _CLIENT_URL},
                            timeout=120,
                        )
                    except requests.exceptions.ConnectionError:
                        raise last_exc
        if r_up.status_code >= 400:
            raise RuntimeError(
                f"Upload to archive failed (HTTP {r_up.status_code}) for '{remote_filename}'."
            )
        logger.info("'%s' uploaded to '%s' (HTTP %s).", remote_filename, archive_dir, r_up.status_code)

        # Navigate into data folder and delete the source file.
        html = self._ajax_navigate_data()
        if html is None:
            raise RuntimeError("Could not refresh data folder listing before delete.")
        row_index = self._find_row_index(html, remote_filename)
        if row_index is None:
            logger.warning(
                "'%s' not found in data folder after upload — already removed.",
                remote_filename,
            )
            return

        delete_data = {
            "javax.faces.partial.ajax":    "true",
            "javax.faces.source":          "toolBarForm:btnDelete",
            "javax.faces.partial.execute": "@all",
            "javax.faces.partial.render":  _NAV_RENDER,
            "toolBarForm:btnDelete":        "toolBarForm:btnDelete",
            "toolBarForm_SUBMIT":           "1",
        }
        delete_data.update(self._selection_fields(remote_filename, row_index))
        delete_data["javax.faces.ViewState"] = self._vs
        r_del = self._post_ajax(
            delete_data, timeout=15, retries=2, label=f"delete[{remote_filename}]",
        )
        new_vs = self._extract_vs(r_del.text)
        if new_vs:
            self._vs = new_vs
        logger.debug("Delete submit: HTTP %s, %d bytes", r_del.status_code, len(r_del.text))

        self._invalidate_folder_cache()
        html_after = self._ajax_navigate_data()
        if html_after is not None:
            remaining = [rk for _, rk in self._parse_file_rows(html_after)]
            if remote_filename not in remaining:
                logger.info("'%s' deleted from data folder. Archive move complete.", remote_filename)
                return
            raise RuntimeError(
                f"Delete submitted (HTTP {r_del.status_code}) but '{remote_filename}' "
                f"is still present in {config.SFTP_DATA_DIR}."
            )
        logger.warning("Could not verify deletion of '%s' — listing unavailable.", remote_filename)
