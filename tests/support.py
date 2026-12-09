"""Shared helpers for the agent-monitor test suite.

``urllib.error.HTTPError`` derives from ``urllib.response.addbase``, which is a
``tempfile._TemporaryFileWrapper``. An instance that is never closed leaks its
temporary file and makes CPython emit ``ResourceWarning: Implicitly cleaning up
<HTTPError ...>`` at garbage collection, so every expected HTTP error must be
closed explicitly. :func:`assert_http_error` bundles the ``urlopen`` call, the
status assertion and the ``close()`` so a test cannot forget it.
"""

import urllib.error
import urllib.request

# Sentinel so an unset timeout is omitted entirely: passing ``timeout=None``
# to ``urlopen`` would mean "block forever" instead of "use the default".
_TIMEOUT_UNSET = object()


def assert_http_error(testcase, url, code, *, timeout=_TIMEOUT_UNSET, msg=None):
    """Assert that opening *url* fails with ``HTTPError`` carrying *code*.

    The caught exception is always closed before this returns (or raises), and
    is returned so callers can inspect headers or the body. When no error is
    raised the response is closed and ``AssertionError`` is raised instead.
    """
    kwargs = {}
    if timeout is not _TIMEOUT_UNSET:
        kwargs["timeout"] = timeout
    try:
        resp = urllib.request.urlopen(url, **kwargs)
    except urllib.error.HTTPError as exc:
        try:
            testcase.assertEqual(
                exc.code, code, msg or f"{url}: expected HTTP {code}"
            )
        finally:
            exc.close()
        return exc
    resp.close()
    raise AssertionError(msg or f"{url}: expected HTTP {code}")
