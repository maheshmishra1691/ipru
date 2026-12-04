"""Offline unit tests for sftp_handler helper logic (no GoAnywhere network)."""

import sys
import types
import unittest
from pathlib import Path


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
    sys.modules["selenium.common.exceptions"].TimeoutException = type(
        "TimeoutException", (Exception,), {}
    )
    sys.modules["selenium.webdriver.support.ui"].WebDriverWait = object
    sys.modules["selenium"].webdriver = types.SimpleNamespace(
        Chrome=object, Edge=object
    )


_install_stub_modules()

# Ensure local module import works when tests are run from repo root.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from sftp_handler import SFTPHandler  # noqa: E402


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


if __name__ == "__main__":
    unittest.main()
