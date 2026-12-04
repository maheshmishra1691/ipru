"""Offline unit tests for sftp_handler helper logic (no GoAnywhere network)."""

import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock


def _install_stub_modules() -> None:
    """Provide lightweight stubs so sftp_handler can be imported without deps."""
    if "config" not in sys.modules:
        config = types.ModuleType("config")
        config.SFTP_HOST = "example.test"
        config.SFTP_PORT = "443"
        config.SFTP_USERNAME = "user"
        config.SFTP_PASSWORD = "pass"
        config.SFTP_BROWSER = "edge"
        config.SFTP_EDGE_DRIVER_PATH = ""
        config.SFTP_DATA_DIR = "/data"
        config.SFTP_ARCHIVE_DIR = "/archive"
        config.SFTP_FILE_PATTERN = "*"
        sys.modules["config"] = config

    for name in (
        "requests",
        "requests.adapters",
        "urllib3",
        "urllib3.util",
        "urllib3.util.retry",
        "urllib3.exceptions",
        "selenium",
        "selenium.webdriver",
        "selenium.webdriver.chrome",
        "selenium.webdriver.chrome.options",
        "selenium.webdriver.chrome.service",
        "selenium.webdriver.edge",
        "selenium.webdriver.edge.options",
        "selenium.webdriver.edge.service",
        "selenium.common",
        "selenium.common.exceptions",
        "selenium.webdriver.support",
        "selenium.webdriver.support.ui",
    ):
        if name not in sys.modules:
            sys.modules[name] = types.ModuleType(name)

    requests = sys.modules["requests"]
    if not hasattr(requests, "Session"):
        requests.Session = object
        requests.Response = type("Response", (), {})
        requests.exceptions = types.SimpleNamespace(
            ConnectionError=type("ConnectionError", (Exception,), {}),
            ChunkedEncodingError=type("ChunkedEncodingError", (Exception,), {}),
        )

    adapters = sys.modules["requests.adapters"]
    adapters.HTTPAdapter = lambda *a, **k: type("HTTPAdapter", (), {})()

    urllib3 = sys.modules["urllib3"]
    urllib3.disable_warnings = lambda *a, **k: None
    urllib3.exceptions = types.SimpleNamespace(InsecureRequestWarning=Warning)
    sys.modules["urllib3.util.retry"].Retry = (
        lambda *a, **k: type("Retry", (), {})()
    )

    opts = types.SimpleNamespace(Options=object)
    sys.modules["selenium.webdriver.chrome.options"].Options = object
    sys.modules["selenium.webdriver.edge.options"].Options = object
    sys.modules["selenium.webdriver.chrome.service"].Service = object
    sys.modules["selenium.webdriver.edge.service"].Service = object
    webdriver_exception = type("WebDriverException", (Exception,), {})
    sys.modules["selenium.common.exceptions"].WebDriverException = webdriver_exception
    sys.modules["selenium.common.exceptions"].TimeoutException = type(
        "TimeoutException", (webdriver_exception,), {}
    )
    sys.modules["selenium.webdriver.support.ui"].WebDriverWait = object
    sys.modules["selenium"].webdriver = types.SimpleNamespace(
        Chrome=object, Edge=object
    )


_install_stub_modules()

# Ensure local module import works when tests are run from repo root.
sys.path.insert(0, str(Path(__file__).resolve().parent))

import sftp_handler  # noqa: E402
from sftp_handler import (  # noqa: E402
    SFTPHandler,
    _ArchiveFileMissing,
    _ArchiveVerifyUnavailable,
    _BrowserTransport,
)

ConnError = sftp_handler.requests.exceptions.ConnectionError


class FakeResponse:
    def __init__(self, status_code=200, text="<partial-response/>"):
        self.status_code = status_code
        self.text = text
        self.content = text.encode("utf-8")


class HelperTests(unittest.TestCase):
    def test_normalize_remote_dir(self):
        self.assertEqual(SFTPHandler._normalize_remote_dir("data", "/"), "/data")
        self.assertEqual(SFTPHandler._normalize_remote_dir("/archive/", "/"), "/archive")
        self.assertEqual(SFTPHandler._normalize_remote_dir("", "/archive"), "/archive")

    def test_archive_destinations(self):
        handler = SFTPHandler()
        dests = handler._archive_destinations("file.PDF")
        self.assertEqual(dests[0], "/archive/file.PDF")
        self.assertIn("/archive/file.PDF", dests)

    def test_parse_file_rows(self):
        html = (
            '<tr data-ri="0" data-rk="keep.PDF" class="FileItem ui-widget-content">'
            '<tr data-ri="1" data-rk="data" class="FolderItem ui-widget-content">'
            '<tr data-ri="2" data-rk="other.PDF" class="FileItem">'
        )
        rows = SFTPHandler._parse_file_rows(html)
        self.assertEqual(rows, [(0, "keep.PDF"), (2, "other.PDF")])

    def test_extract_rename_vs_from_page(self):
        html = (
            '<form id="renameForm" name="renameForm">'
            '<input type="hidden" name="javax.faces.ViewState" '
            'id="j_id__v_10:javax.faces.ViewState:10" value="RENAME-VS-TOKEN">'
            "</form>"
        )
        self.assertEqual(SFTPHandler()._extract_rename_vs(html), "RENAME-VS-TOKEN")

    def test_flush_clears_data_folder_cache(self):
        handler = SFTPHandler()
        handler._data_html = "<table/>"
        handler._data_row_index = 3
        handler._invalidate_folder_cache()
        self.assertIsNone(handler._data_html)
        self.assertIsNone(handler._data_row_index)

    def test_recycle_adapters_preserves_folder_cache(self):
        handler = SFTPHandler()
        handler._session = type(
            "S",
            (),
            {"close": lambda self: None, "mount": lambda self, *a, **k: None},
        )()
        handler._data_html = "<table/>"
        handler._data_row_index = 3
        handler._vs = "main-vs"
        handler._rename_vs = "rename-vs"
        handler._recycle_http_adapters()
        self.assertEqual(handler._data_html, "<table/>")
        self.assertEqual(handler._data_row_index, 3)
        self.assertEqual(handler._vs, "main-vs")
        self.assertEqual(handler._rename_vs, "rename-vs")

    def test_recycle_adapters_is_noop_with_browser_transport(self):
        handler = SFTPHandler()
        handler._session = mock.Mock()
        handler._transport = object()
        handler._recycle_http_adapters()
        handler._session.close.assert_not_called()

    def test_adapters_do_not_replay_posts(self):
        handler = SFTPHandler()
        handler._session = mock.Mock()
        with mock.patch.object(sftp_handler, "Retry") as retry:
            handler._recycle_http_adapters()
        allowed = retry.call_args.kwargs["allowed_methods"]
        self.assertIn("GET", allowed)
        self.assertNotIn("POST", allowed)
        self.assertEqual(handler._session.mount.call_count, 2)

    def test_no_row_select_request_anywhere(self):
        self.assertFalse(hasattr(SFTPHandler, "_select_file_for_action"))
        source = Path(sftp_handler.__file__).read_text(encoding="utf-8")
        self.assertNotIn("rowSelect", source)

    def test_build_rename_payload_carries_selection(self):
        payload = SFTPHandler._build_rename_payload(
            "A.PDF", "/archive/A.PDF", 4, "VS-1"
        )
        self.assertEqual(payload["javax.faces.partial.execute"], "renameForm fileListForm")
        self.assertEqual(payload["javax.faces.source"], "renameForm:j_id_71:btnRename")
        self.assertEqual(payload["renameForm:renameGrid:changedName"], "/archive/A.PDF")
        self.assertEqual(payload["fileListForm:j_id_8w_selection"], "A.PDF")
        self.assertEqual(payload["fileListForm:j_id_8w_selectedRowIndex"], "4")
        self.assertEqual(payload["fileListForm_SUBMIT"], "1")
        self.assertEqual(payload["renameForm_SUBMIT"], "1")
        self.assertEqual(payload["javax.faces.ViewState"], "VS-1")
        self.assertNotIn("javax.faces.behavior.event", payload)
        all_payload = SFTPHandler._build_rename_payload("A.PDF", "/archive/A.PDF", 4, "VS", "@all")
        self.assertEqual(all_payload["javax.faces.partial.execute"], "@all")

    def test_server_message_text_and_error_detection(self):
        text = (
            '<partial-response><changes><update id="messages"><![CDATA['
            '<div><span class="ui-messages-error-summary">Rename failed:</span>'
            ' <span>access denied</span></div>]]></update></changes></partial-response>'
        )
        msg = SFTPHandler._server_message_text(text)
        self.assertEqual(msg, "Rename failed: access denied")
        self.assertTrue(SFTPHandler._message_indicates_error(msg))
        self.assertFalse(SFTPHandler._message_indicates_error("File renamed"))
        self.assertFalse(SFTPHandler._message_indicates_error(""))
        self.assertEqual(SFTPHandler._server_message_text("<partial-response/>"), "")

    def test_find_row_index(self):
        html = '<tr data-ri="7" data-rk="A.PDF" class="FileItem">'
        self.assertEqual(SFTPHandler._find_row_index(html, "A.PDF"), 7)
        self.assertIsNone(SFTPHandler._find_row_index(html, "B.PDF"))

    def test_resolve_edge_driver_path_prefers_config(self):
        with tempfile.NamedTemporaryFile(suffix=".exe") as fh, \
                mock.patch.object(sftp_handler.config, "SFTP_EDGE_DRIVER_PATH", f"  {fh.name} "):
            self.assertEqual(SFTPHandler._resolve_edge_driver_path(), fh.name)
        with mock.patch.object(sftp_handler.config, "SFTP_EDGE_DRIVER_PATH", ""), \
                mock.patch.object(sftp_handler.shutil, "which", return_value=None):
            self.assertEqual(SFTPHandler._resolve_edge_driver_path(), "")


class FakeDriver:
    def __init__(self, result):
        self.result = result
        self.calls = []
        self.script_timeout = None

    def set_script_timeout(self, seconds):
        self.script_timeout = seconds

    def execute_async_script(self, script, *args):
        self.calls.append(args)
        return self.result


class BrowserTransportTests(unittest.TestCase):
    def test_post_uses_in_page_xhr_without_forbidden_headers(self):
        driver = FakeDriver({"status": 200, "text": "<ok/>", "url": "u", "contentType": "text/xml"})
        response = _BrowserTransport(driver).post(
            "https://h/webclient/WebClient.xhtml",
            data={"a": "1", "b": "x y"},
            headers=sftp_handler._AJAX_HEADERS,
            timeout=20,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.text, "<ok/>")
        self.assertEqual(response.content, b"<ok/>")
        method, url, body, headers, timeout_ms = driver.calls[0]
        self.assertEqual(method, "POST")
        self.assertEqual(body, "a=1&b=x+y")
        self.assertEqual(timeout_ms, 20000)
        self.assertEqual(driver.script_timeout, 35)
        self.assertIn("Faces-Request", headers)
        self.assertNotIn("Origin", headers)
        self.assertNotIn("Referer", headers)

    def test_network_failure_raises_connection_error(self):
        driver = FakeDriver({"status": 0, "text": "", "error": "network error"})
        with self.assertRaises(ConnError):
            _BrowserTransport(driver).get("https://h/x", timeout=5)
        with self.assertRaises(ConnError):
            _BrowserTransport(FakeDriver(None)).get("https://h/x", timeout=5)


class RenameToArchiveTests(unittest.TestCase):
    def setUp(self):
        self.handler = SFTPHandler()
        self.handler._vs = "MAIN-VS"
        self.handler._rename_vs = "RENAME-VS"
        self.posts = []
        self.responses = []

        def fake_post(data, **kwargs):
            self.posts.append((data, kwargs))
            return self.responses.pop(0) if self.responses else FakeResponse()

        self.handler._post_ajax = fake_post
        self.handler._locate_file_in_data = lambda fn: ("", 4)

    def test_success_on_first_submit(self):
        self.handler._file_still_in_data = lambda fn: False
        self.handler._rename_to_archive("A.PDF")
        self.assertEqual(len(self.posts), 1)
        data, kwargs = self.posts[0]
        self.assertEqual(data["javax.faces.partial.execute"], "renameForm fileListForm")
        self.assertEqual(data["javax.faces.ViewState"], "RENAME-VS")
        self.assertEqual(kwargs["viewstate_attr"], "_rename_vs")
        self.assertTrue(self.handler._archive_submitted)

    def test_http_200_but_still_present_retries_with_main_viewstate(self):
        checks = iter([True, False])
        self.handler._file_still_in_data = lambda fn: next(checks)
        self.handler._rename_to_archive("A.PDF")
        self.assertEqual(len(self.posts), 2)
        data, kwargs = self.posts[1]
        self.assertEqual(data["javax.faces.partial.execute"], "@all")
        self.assertEqual(data["javax.faces.ViewState"], "MAIN-VS")
        self.assertEqual(kwargs["viewstate_attr"], "_vs")

    def test_still_present_after_both_viewstates_raises(self):
        self.handler._file_still_in_data = lambda fn: True
        with self.assertRaises(RuntimeError) as ctx:
            self.handler._rename_to_archive("A.PDF")
        self.assertEqual(len(self.posts), 2)
        self.assertIn("still present", str(ctx.exception))

    def test_f5_rejection_skips_main_viewstate_retry(self):
        self.responses = [FakeResponse(200, "<html>Request Rejected. support ID is: 123</html>")]
        self.handler._file_still_in_data = lambda fn: True
        with self.assertRaises(RuntimeError) as ctx:
            self.handler._rename_to_archive("A.PDF")
        self.assertEqual(len(self.posts), 1)
        self.assertIn("F5", str(ctx.exception))

    def test_unverifiable_rename_is_retryable(self):
        self.handler._file_still_in_data = lambda fn: None
        with self.assertRaises(_ArchiveVerifyUnavailable):
            self.handler._rename_to_archive("A.PDF")
        self.assertIsInstance(_ArchiveVerifyUnavailable("x"), sftp_handler._ARCHIVE_RETRYABLE)

    def test_missing_after_lost_response_counts_as_success(self):
        def missing(fn):
            raise _ArchiveFileMissing("gone")

        self.handler._locate_file_in_data = missing
        self.handler._archive_submitted = True
        self.handler._rename_to_archive("A.PDF")
        self.assertEqual(self.posts, [])

    def test_missing_before_any_submit_raises(self):
        def missing(fn):
            raise _ArchiveFileMissing("gone")

        self.handler._locate_file_in_data = missing
        with self.assertRaises(_ArchiveFileMissing):
            self.handler._rename_to_archive("A.PDF")


@mock.patch("sftp_handler.time.sleep", lambda *_: None)
class FileStillInDataTests(unittest.TestCase):
    def setUp(self):
        self.handler = SFTPHandler()
        self.handler._reload_client_page = mock.Mock()
        self.handler._recycle_http_adapters = mock.Mock()

    def test_absent_returns_false(self):
        self.handler._ajax_navigate_data = lambda: '<tr data-ri="0" data-rk="B.PDF" class="FileItem">'
        self.assertIs(self.handler._file_still_in_data("A.PDF"), False)
        self.handler._reload_client_page.assert_called_once()

    def test_present_every_check_returns_true(self):
        self.handler._ajax_navigate_data = lambda: '<tr data-ri="0" data-rk="A.PDF" class="FileItem">'
        self.assertIs(self.handler._file_still_in_data("A.PDF", checks=2), True)

    def test_connection_drops_return_none_without_relogin(self):
        self.handler._ajax_navigate_data = mock.Mock(side_effect=ConnError("broken"))
        self.handler.connect = mock.Mock()
        self.assertIsNone(self.handler._file_still_in_data("A.PDF"))
        self.handler.connect.assert_not_called()
        self.assertEqual(self.handler._recycle_http_adapters.call_count, 3)


class NavigateRecoveryTests(unittest.TestCase):
    def test_dropped_navigation_reloads_page_and_retries_once(self):
        handler = SFTPHandler()
        handler._flush_pool_and_refresh = mock.Mock()
        handler._ajax_navigate_data_once = mock.Mock(side_effect=[ConnError("x"), "<html/>"])
        self.assertEqual(handler._ajax_navigate_data(), "<html/>")
        handler._flush_pool_and_refresh.assert_called_once()

    def test_raw_windows_file_not_found_is_transient(self):
        self.assertIsInstance(
            FileNotFoundError(2, "No such file or directory"),
            sftp_handler._TRANSIENT_HTTP_ERRORS,
        )
        self.assertNotIsInstance(_ArchiveFileMissing("x"), sftp_handler._ARCHIVE_RETRYABLE)


@mock.patch("sftp_handler.time.sleep", lambda *_: None)
class MoveToArchiveTests(unittest.TestCase):
    def setUp(self):
        self.handler = SFTPHandler()
        self.handler._connected = True
        self.events = []

        def connect():
            self.events.append("connect")
            self.handler._connected = True

        def disconnect():
            self.events.append("disconnect")
            self.handler._connected = False

        self.handler.connect = connect
        self.handler.disconnect = disconnect
        self.handler._soft_recover = lambda: self.events.append("soft")
        self.handler._archive_via_browser = mock.Mock()

    def _script_rename(self, *outcomes):
        outcomes = list(outcomes)

        def rename(fn):
            self.events.append("rename")
            outcome = outcomes.pop(0)
            if outcome is not None:
                raise outcome

        self.handler._rename_to_archive = rename

    def test_fresh_login_before_first_rename(self):
        self._script_rename(None)
        self.handler.move_to_archive("A.PDF", Path("A.PDF"))
        self.assertEqual(self.events, ["disconnect", "connect", "rename"])
        self.handler._archive_via_browser.assert_not_called()

    def test_soft_retries_before_one_extra_login(self):
        self._script_rename(
            ConnError("FileNotFoundError(2)"), FileNotFoundError(2, "x"), ConnError("x"), None,
        )
        self.handler.move_to_archive("A.PDF", Path("A.PDF"))
        self.assertEqual(
            self.events,
            [
                "disconnect", "connect",
                "rename", "soft", "rename", "soft", "rename",
                "disconnect", "connect",
                "rename",
            ],
        )
        self.handler._archive_via_browser.assert_not_called()

    def test_browser_fallback_after_requests_exhausted(self):
        self._script_rename(*([ConnError("x")] * 6))
        self.handler.move_to_archive("A.PDF", Path("A.PDF"))
        self.assertEqual(self.events.count("connect"), 2)
        self.handler._archive_via_browser.assert_called_once_with("A.PDF")

    def test_non_transient_failure_goes_straight_to_browser(self):
        self._script_rename(RuntimeError("still present"))
        self.handler.move_to_archive("A.PDF", Path("A.PDF"))
        self.assertEqual(self.events.count("connect"), 1)
        self.handler._archive_via_browser.assert_called_once()

    def test_both_paths_failing_raises_with_both_errors(self):
        self._script_rename(RuntimeError("still present"))
        self.handler._archive_via_browser.side_effect = RuntimeError("browser broke")
        with self.assertRaises(RuntimeError) as ctx:
            self.handler.move_to_archive("A.PDF", Path("A.PDF"))
        self.assertIn("still present", str(ctx.exception))
        self.assertIn("browser broke", str(ctx.exception))

    def test_missing_file_is_not_retried(self):
        self._script_rename(_ArchiveFileMissing("not in /data"))
        with self.assertRaises(RuntimeError) as ctx:
            self.handler.move_to_archive("A.PDF", Path("A.PDF"))
        self.assertIn("not in /data", str(ctx.exception))
        self.assertEqual(self.events.count("rename"), 1)
        self.handler._archive_via_browser.assert_not_called()

    def test_failed_fresh_login_uses_browser_then_reconnects(self):
        attempts = []

        def flaky_connect():
            attempts.append("connect")
            if len(attempts) == 1:
                raise RuntimeError("F5 rejected login")
            self.handler._connected = True

        self.handler.connect = flaky_connect
        self._script_rename()
        self.handler.move_to_archive("A.PDF", Path("A.PDF"))
        self.handler._archive_via_browser.assert_called_once()
        self.assertEqual(attempts, ["connect", "connect"])
        self.assertTrue(self.handler._connected)
        self.assertFalse(self.handler._archive_submitted)

    def test_requires_connection(self):
        self.handler._connected = False
        with self.assertRaises(RuntimeError):
            self.handler.move_to_archive("A.PDF", Path("A.PDF"))


if __name__ == "__main__":
    unittest.main()
