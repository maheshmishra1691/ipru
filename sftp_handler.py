import logging
import re
import shutil
import tempfile
import time
from fnmatch import fnmatch
from pathlib import Path
from typing import List, Optional, Tuple

import requests
import urllib3
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.edge.options import Options as EdgeOptions
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.edge.service import Service as EdgeService
from selenium.common.exceptions import TimeoutException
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
    def _harvest_f5_cookies() -> List[dict]:
        """
        Use a headless Chrome browser to load the GoAnywhere login page,
        let the F5 BIG-IP ASM JavaScript challenge execute fully, then
        return all resulting cookies, including their domain and path, for
        transfer to requests without changing the F5-bound session identity.
        """
        logger.debug("Launching headless browser to pass F5 WAF JS challenge …")
        browser = config.SFTP_BROWSER
        if browser not in {"chrome", "edge"}:
            raise RuntimeError(
                f"Unsupported SFTP_BROWSER '{browser}'. Use 'chrome' or 'edge'."
            )

        last_support_id = ""
        for attempt in range(1, 4):
            opts = Options() if browser == "chrome" else EdgeOptions()
            opts.add_argument("--headless=new")
            opts.add_argument("--no-sandbox")
            opts.add_argument("--disable-dev-shm-usage")
            opts.add_argument("--ignore-certificate-errors")
            opts.add_argument("--log-level=3")
            opts.add_argument(f"--user-agent={_BROWSER_USER_AGENT}")
            opts.add_experimental_option("excludeSwitches", ["enable-logging"])

            if browser == "chrome":
                driver = webdriver.Chrome(options=opts)
            else:
                edge_driver_path = config.SFTP_EDGE_DRIVER_PATH.strip()
                if not edge_driver_path:
                    edge_driver_candidates = (
                        r"C:\SFTP\edgedriver\msedgedriver.exe",
                        r"C:\WebDriver\msedgedriver.exe",
                        shutil.which("msedgedriver.exe") or "",
                    )
                    edge_driver_path = next(
                        (
                            candidate
                            for candidate in edge_driver_candidates
                            if candidate and Path(candidate).is_file()
                        ),
                        "",
                    )
                if not edge_driver_path:
                    raise RuntimeError(
                        "Microsoft Edge is selected, but msedgedriver.exe was not found. "
                        "Install a driver matching the installed Edge version and place it at "
                        r"C:\SFTP\edgedriver\msedgedriver.exe, or set "
                        "SFTP_EDGE_DRIVER_PATH in .env. Selenium Manager was not used "
                        "because this VM cannot reach the driver download site."
                    )
                logger.info("Using local EdgeDriver: %s", edge_driver_path)
                driver = webdriver.Edge(
                    service=EdgeService(executable_path=edge_driver_path),
                    options=opts,
                )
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
            r_root = self._session.post(
                _CLIENT_URL,
                headers=_AJAX_HEADERS,
                timeout=15,
                data={
                    "javax.faces.partial.ajax":    "true",
                    "javax.faces.source":          "j_id_7j:j_id_7k",
                    "javax.faces.partial.execute": "@all",
                    "javax.faces.partial.render":  (
                        "fileListForm breadcrumbForm toolBarForm specialFooterUploader"
                    ),
                    "j_id_7j:j_id_7k":            "j_id_7j:j_id_7k",
                    "j_id_7j_SUBMIT":              "1",
                    "javax.faces.ViewState":       self._vs,
                },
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
        """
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

        nav_data_src = f"fileListForm:j_id_8w:{self._data_row_index}:{_NAV_ROW_SUFFIX}"

        # ── Step B: click into the data folder ──────────────────────────────
        r = self._session.post(
            _CLIENT_URL,
            headers=_AJAX_HEADERS,
            timeout=15,
            data={
                "javax.faces.partial.ajax":    "true",
                "javax.faces.source":          nav_data_src,
                "javax.faces.partial.execute": "@all",
                "javax.faces.partial.render":  _NAV_RENDER,
                nav_data_src:                  nav_data_src,
                "fileListForm_SUBMIT":         "1",
                "javax.faces.ViewState":       self._vs,
            },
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
        retries when only the TCP connection is dead.
        """
        _retry = Retry(
            total=3, read=3, connect=3,
            backoff_factor=0.5, allowed_methods=False, raise_on_status=False,
        )
        try:
            self._session.close()
        except Exception:
            pass
        self._session.mount("https://", HTTPAdapter(max_retries=_retry))
        self._session.mount("http://", HTTPAdapter(max_retries=_retry))

    def _flush_pool_and_refresh(self) -> None:
        """Replace adapters (flushes socket pool, preserves cookies) then refresh ViewStates."""
        self._recycle_http_adapters()
        rwc = self._session.get(_CLIENT_URL, timeout=15)
        # Force full body read so urllib3 does not keep a broken socket around.
        _ = rwc.content
        # A fresh WebClient.xhtml load resets the UI to the home/root listing.
        # Any previously cached /data navigation is therefore invalid.
        self._invalidate_folder_cache()
        self._apply_viewstates_from_page(rwc.text)
        logger.debug("Connection pool flushed. ViewStates refreshed; data-folder cache cleared.")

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
                response = self._session.post(
                    _CLIENT_URL,
                    headers=_AJAX_HEADERS,
                    timeout=timeout,
                    data=payload,
                )
                # Eagerly materialize body while the socket is still alive.
                _ = response.content
                return response
            except _CONN_ERRORS as exc:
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
        rows = self._parse_file_rows(html)
        row_index = next((ri for ri, rk in rows if rk == remote_filename), None)
        if row_index is None:
            raise FileNotFoundError(
                f"File '{remote_filename}' not found in {config.SFTP_DATA_DIR}. "
                f"Available: {[rk for _, rk in rows]}"
            )
        return html, row_index

    def _select_file_for_action(
        self,
        remote_filename: str,
        row_index: Optional[int] = None,
    ) -> int:
        """
        Select a file row so subsequent actions target the right entry.

        Returns the row index actually used. Soft-retries connection drops via
        pool flush + re-entering /data (no EdgeDriver re-login here).
        """
        if row_index is None or self._data_html is None:
            _, row_index = self._locate_file_in_data(remote_filename)

        select_data = {
            "javax.faces.partial.ajax": "true",
            "javax.faces.source": "fileListForm:j_id_8w",
            "javax.faces.partial.execute": "fileListForm:j_id_8w",
            "javax.faces.partial.render": "toolBarForm messages fileListForm",
            "javax.faces.behavior.event": "rowSelect",
            "javax.faces.partial.event": "rowSelect",
            "fileListForm:j_id_8w_instantSelectedRowKey": remote_filename,
            "fileListForm:j_id_8w_selection": remote_filename,
            "fileListForm:j_id_8w_selectedRowKey": remote_filename,
            "fileListForm:j_id_8w_selectedRowIndex": str(row_index),
            "fileListForm_SUBMIT": "1",
            "javax.faces.ViewState": self._vs,
        }
        try:
            r_sel = self._post_ajax(
                select_data,
                timeout=15,
                retries=3,
                label=f"rowSelect[{remote_filename}]",
                viewstate_attr="_vs",
            )
        except _CONN_ERRORS:
            # Socket recycle was not enough; refresh page state and re-enter /data.
            self._flush_pool_and_refresh()
            _, row_index = self._locate_file_in_data(remote_filename)
            select_data["fileListForm:j_id_8w_selectedRowIndex"] = str(row_index)
            select_data["javax.faces.ViewState"] = self._vs
            r_sel = self._post_ajax(
                select_data,
                timeout=15,
                retries=2,
                label=f"rowSelect-retry[{remote_filename}]",
                viewstate_attr="_vs",
            )

        new_vs = self._extract_vs(r_sel.text)
        if new_vs:
            self._vs = new_vs
        logger.debug("rowSelect: HTTP %s", r_sel.status_code)
        return row_index

    def _reload_rename_viewstate(self) -> None:
        """Pull a fresh renameForm ViewState without assuming current folder context."""
        rwc = self._session.get(_CLIENT_URL, timeout=15)
        _ = rwc.content
        # GET WebClient.xhtml resets listing context to home/root.
        self._invalidate_folder_cache()
        self._apply_viewstates_from_page(rwc.text)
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
        _retry = Retry(
            total=3, read=3, connect=3,
            backoff_factor=0.5, allowed_methods=False, raise_on_status=False,
        )
        _adapter = HTTPAdapter(max_retries=_retry)
        self._session.mount("https://", _adapter)
        self._session.mount("http://", _adapter)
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
        Archive *remote_filename*.

        Primary: renameForm move to /archive/<filename> — a small JSF AJAX
        request that the F5/proxy allows.
        Soft-retries connection drops with a pool flush first; only then does a
        full EdgeDriver re-login. Upload fallback stays disabled on this path.
        """
        if not self._connected:
            raise RuntimeError("Not connected. Call connect() first.")

        # Flush stale sockets left by the file download and refresh ViewStates.
        self._flush_pool_and_refresh()

        rename_exc: Optional[Exception] = None
        for hard_attempt in range(1, 4):
            # Soft attempts: pool flush only (no EdgeDriver). The rowSelect
            # endpoint is especially flaky after Zoho; rename itself often
            # succeeds once sockets are replaced.
            for soft_attempt in range(1, 4):
                try:
                    self._rename_to_archive(remote_filename)
                    return
                except _CONN_ERRORS as exc:
                    rename_exc = exc
                    logger.warning(
                        "Rename archive soft-retry %d/3 (hard %d/3) for '%s' "
                        "hit a dropped connection: %s",
                        soft_attempt, hard_attempt, remote_filename, exc,
                    )
                    if soft_attempt < 3:
                        self._flush_pool_and_refresh()
                        time.sleep(2 * soft_attempt)
                        continue
                    break
                except Exception as exc:
                    rename_exc = exc
                    logger.warning(
                        "Rename-based archive move failed for '%s': %s.",
                        remote_filename, exc,
                    )
                    raise RuntimeError(
                        f"Archive move failed for '{remote_filename}'. "
                        f"Last error: {rename_exc}"
                    ) from exc

            if hard_attempt >= 3:
                break

            logger.warning(
                "Rename archive hard-retry %d/3 for '%s' — reconnecting with a "
                "fresh login after soft retries exhausted. Last error: %s",
                hard_attempt, remote_filename, rename_exc,
            )
            try:
                self.disconnect()
            except Exception:
                pass
            self._invalidate_folder_cache()
            self.connect()
            time.sleep(3 * hard_attempt)

        raise RuntimeError(
            f"Archive move failed for '{remote_filename}' after rename retries. "
            f"Last error: {rename_exc}"
        )

    def _rename_to_archive(self, remote_filename: str) -> None:
        """Move *remote_filename* to the archive folder via the renameForm dialog."""
        _, row_index = self._locate_file_in_data(remote_filename)

        destinations = self._archive_destinations(remote_filename)
        logger.info(
            "Moving '%s' via rename from row %d. Destination candidates: %s",
            remote_filename, row_index, destinations,
        )

        if not self._rename_vs:
            self._reload_rename_viewstate()
            _, row_index = self._locate_file_in_data(remote_filename)

        last_error = ""
        for new_path in destinations:
            # Re-resolve in case a prior soft flush cleared the listing cache.
            if self._data_html is None:
                _, row_index = self._locate_file_in_data(remote_filename)

            rename_vs = self._rename_vs
            if not rename_vs:
                raise RuntimeError(
                    f"renameForm ViewState not available for '{remote_filename}'."
                )

            # Skip the fragile standalone rowSelect AJAX call. Include the
            # selection fields and execute fileListForm in the same rename
            # request so JSF applies selection + rename together. Logs showed
            # navigate POSTs succeeding while rowSelect immediately broke the
            # socket with Windows FileNotFoundError under a dropped connection.
            logger.info(
                "Submitting rename for '%s' → '%s' (row %d, no separate rowSelect)",
                remote_filename, new_path, row_index,
            )
            r_rename = self._post_ajax(
                {
                    "javax.faces.partial.ajax": "true",
                    "javax.faces.source": "renameForm:j_id_71:btnRename",
                    # Execute both forms so selection is applied with rename.
                    "javax.faces.partial.execute": "renameForm fileListForm",
                    "javax.faces.partial.render": (
                        "renameForm:renamePanel fileListForm messages "
                        "@widgetVar(navFilesTree)"
                    ),
                    "renameForm:renameGrid:changedName": new_path,
                    "renameForm:j_id_71:btnRename": "renameForm:j_id_71:btnRename",
                    "renameForm_SUBMIT": "1",
                    "fileListForm:j_id_8w_instantSelectedRowKey": remote_filename,
                    "fileListForm:j_id_8w_selection": remote_filename,
                    "fileListForm:j_id_8w_selectedRowKey": remote_filename,
                    "fileListForm:j_id_8w_selectedRowIndex": str(row_index),
                    "fileListForm_SUBMIT": "1",
                    "javax.faces.ViewState": rename_vs,
                },
                timeout=20,
                retries=3,
                label=f"rename[{remote_filename}→{new_path}]",
                viewstate_attr="_rename_vs",
            )
            logger.debug(
                "renameForm submit: HTTP %s, %d bytes", r_rename.status_code, len(r_rename.text)
            )
            new_vs = self._extract_vs(r_rename.text)
            if new_vs:
                self._vs = new_vs
            rename_vs_after = self._extract_rename_vs(r_rename.text)
            if rename_vs_after:
                self._rename_vs = rename_vs_after

            msg_text = ""
            msg_cdata = re.search(
                r'<update id="messages"><!\[CDATA\[(.*?)\]\]>', r_rename.text, re.DOTALL
            )
            if msg_cdata:
                msg_text = " ".join(re.sub(r"<[^>]+>", " ", msg_cdata.group(1)).split())
                if msg_text:
                    logger.info("Server message after rename to '%s': %s", new_path, msg_text[:200])

            rejection_msg = self._f5_rejection_message(
                r_rename, "GoAnywhere rename archive submission"
            )
            if rejection_msg:
                last_error = rejection_msg
                continue
            if r_rename.status_code >= 400:
                last_error = (
                    f"Rename-move attempt to '{new_path}' failed with "
                    f"HTTP {r_rename.status_code}."
                )
                continue
            msg_lower = msg_text.lower()
            if msg_text and any(
                token in msg_lower
                for token in ("failed", "error", "not allowed", "not found", "invalid")
            ):
                last_error = (
                    f"Rename-move attempt to '{new_path}' returned server error text: "
                    f"{msg_text[:200]}"
                )
                continue

            # If rename with renameForm ViewState was a silent no-op, try once
            # more with the main page ViewState (some GoAnywhere builds share it).
            remaining: Optional[List[str]] = None
            for verify_attempt in range(1, 6):
                self._invalidate_folder_cache()
                try:
                    html_after = self._ajax_navigate_data()
                except _CONN_ERRORS:
                    self._flush_pool_and_refresh()
                    try:
                        html_after = self._ajax_navigate_data()
                    except _CONN_ERRORS:
                        self.disconnect()
                        self.connect()
                        html_after = self._ajax_navigate_data()
                if html_after is None:
                    time.sleep(1)
                    continue
                remaining = [rk for _, rk in self._parse_file_rows(html_after)]
                if remote_filename not in remaining:
                    break
                time.sleep(2)

            if remaining is None:
                last_error = (
                    f"Could not verify move for '{remote_filename}' after '{new_path}'."
                )
                continue
            if remote_filename in remaining:
                # Fallback: retry this destination once using main ViewState.
                if rename_vs != self._vs and self._vs:
                    logger.warning(
                        "Rename to '%s' left file in /data; retrying with main ViewState.",
                        new_path,
                    )
                    r_retry = self._post_ajax(
                        {
                            "javax.faces.partial.ajax": "true",
                            "javax.faces.source": "renameForm:j_id_71:btnRename",
                            "javax.faces.partial.execute": "@all",
                            "javax.faces.partial.render": (
                                "renameForm:renamePanel fileListForm messages "
                                "@widgetVar(navFilesTree)"
                            ),
                            "renameForm:renameGrid:changedName": new_path,
                            "renameForm:j_id_71:btnRename": "renameForm:j_id_71:btnRename",
                            "renameForm_SUBMIT": "1",
                            "fileListForm:j_id_8w_instantSelectedRowKey": remote_filename,
                            "fileListForm:j_id_8w_selection": remote_filename,
                            "fileListForm:j_id_8w_selectedRowKey": remote_filename,
                            "fileListForm:j_id_8w_selectedRowIndex": str(row_index),
                            "fileListForm_SUBMIT": "1",
                            "javax.faces.ViewState": self._vs,
                        },
                        timeout=20,
                        retries=2,
                        label=f"rename-mainvs[{remote_filename}]",
                        viewstate_attr="_vs",
                    )
                    new_vs = self._extract_vs(r_retry.text)
                    if new_vs:
                        self._vs = new_vs
                    self._invalidate_folder_cache()
                    html_after = self._ajax_navigate_data()
                    if html_after is not None:
                        remaining = [rk for _, rk in self._parse_file_rows(html_after)]
                        if remote_filename not in remaining:
                            logger.info(
                                "'%s' successfully moved to %s (main ViewState).",
                                remote_filename,
                                new_path.rsplit("/", 1)[0],
                            )
                            return

                last_error = (
                    f"Rename-move attempt to '{new_path}' completed (HTTP {r_rename.status_code}) "
                    f"but '{remote_filename}' is still present in {config.SFTP_DATA_DIR}."
                )
                if msg_text:
                    last_error += f" Server message: {msg_text[:200]}"
                self._invalidate_folder_cache()
                continue

            logger.info(
                "'%s' successfully moved to %s.",
                remote_filename,
                new_path.rsplit("/", 1)[0],
            )
            return

        raise RuntimeError(last_error or f"Archive move failed for '{remote_filename}'.")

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
        rows = self._parse_file_rows(html)
        row_index = next((ri for ri, rk in rows if rk == remote_filename), None)
        if row_index is None:
            logger.warning(
                "'%s' not found in data folder after upload — already removed.",
                remote_filename,
            )
            return

        self._select_file_for_action(remote_filename)

        r_del = self._session.post(
            _CLIENT_URL,
            headers=_AJAX_HEADERS,
            timeout=15,
            data={
                "javax.faces.partial.ajax":    "true",
                "javax.faces.source":          "toolBarForm:btnDelete",
                "javax.faces.partial.execute": "@all",
                "javax.faces.partial.render":  _NAV_RENDER,
                "toolBarForm:btnDelete":        "toolBarForm:btnDelete",
                "toolBarForm_SUBMIT":           "1",
                "javax.faces.ViewState":        self._vs,
            },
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
