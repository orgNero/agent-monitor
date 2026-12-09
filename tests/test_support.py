"""Tests for ``tests/support.py`` helpers and the leak meta-guard."""

import pathlib
import tempfile
import unittest
import urllib.error
from unittest import mock

try:
    from . import support
    from .support import assert_http_error
except ImportError:  # pragma: no cover - discovery-mode import
    import support
    from support import assert_http_error

TESTS_DIR = pathlib.Path(__file__).resolve().parent


class _CountingFile:
    """File proxy whose ``close()`` calls are counted (for leak assertions)."""

    def __init__(self):
        self._tmp = tempfile.NamedTemporaryFile()
        self.close_calls = 0

    def close(self):
        self.close_calls += 1
        self._tmp.close()

    def __getattr__(self, name):
        return getattr(self._tmp, name)


class _CountingResponse:
    def __init__(self):
        self.close_calls = 0
        self.status = 200

    def close(self):
        self.close_calls += 1


def _http_error(url, code, fp):
    return urllib.error.HTTPError(url, code, "boom", {}, fp)


class AssertHttpErrorTest(unittest.TestCase):
    def test_returns_error_and_closes_once_on_match(self):
        fp = _CountingFile()
        error = _http_error("http://example.invalid/x", 403, fp)
        with mock.patch.object(
            support.urllib.request, "urlopen", side_effect=error
        ) as urlopen:
            exc = assert_http_error(self, "http://example.invalid/x", 403)
        self.assertIs(exc, error)
        self.assertEqual(urlopen.call_count, 1)
        self.assertEqual(fp.close_calls, 1)

    def test_closes_once_on_code_mismatch(self):
        fp = _CountingFile()
        error = _http_error("http://example.invalid/x", 500, fp)
        with mock.patch.object(support.urllib.request, "urlopen", side_effect=error):
            with self.assertRaises(AssertionError):
                assert_http_error(self, "http://example.invalid/x", 403)
        self.assertEqual(fp.close_calls, 1)

    def test_omits_timeout_kwarg_by_default(self):
        fp = _CountingFile()
        error = _http_error("http://example.invalid/x", 403, fp)
        with mock.patch.object(
            support.urllib.request, "urlopen", side_effect=error
        ) as urlopen:
            assert_http_error(self, "http://example.invalid/x", 403)
        self.assertEqual(urlopen.call_args.kwargs, {})

    def test_passes_explicit_timeout(self):
        fp = _CountingFile()
        error = _http_error("http://example.invalid/x", 400, fp)
        with mock.patch.object(
            support.urllib.request, "urlopen", side_effect=error
        ) as urlopen:
            assert_http_error(self, "http://example.invalid/x", 400, timeout=5)
        self.assertEqual(urlopen.call_args.kwargs, {"timeout": 5})

    def test_closes_response_and_raises_when_no_error(self):
        resp = _CountingResponse()
        with mock.patch.object(support.urllib.request, "urlopen", return_value=resp):
            with self.assertRaises(AssertionError) as ctx:
                assert_http_error(self, "http://example.invalid/x", 403)
        self.assertEqual(resp.close_calls, 1)
        self.assertIn("expected HTTP 403", str(ctx.exception))


class MetaGuardTest(unittest.TestCase):
    def test_no_bare_http_error_assert_raises_in_suite(self):
        # Built by concatenation so this file does not match its own needle.
        needle = "assertRaises(" + "urllib.error.HTTPError"
        offenders = []
        for path in sorted(TESTS_DIR.glob("test_*.py")):
            if path.name == "test_support.py":
                continue
            if needle in path.read_text(encoding="utf-8"):
                offenders.append(path.name)
        self.assertEqual(
            offenders,
            [],
            "use tests.support.assert_http_error instead of a bare assert; "
            "an unclosed HTTPError leaks a file and emits ResourceWarning",
        )
