"""Tests talk to the app as a local browser would: Host localhost (local mode rejects unknown Host headers)."""

import starlette.testclient as _t

_init = _t.TestClient.__init__


def _patched(self, app, base_url="http://localhost", *a, **k):
    _init(self, app, base_url, *a, **k)


_t.TestClient.__init__ = _patched
