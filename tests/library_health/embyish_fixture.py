"""A stand-in Emby or Jellyfin server for the Library Health tests."""

from __future__ import annotations

import requests

from media_preview_generator.servers._embyish import EmbyApiClient


class _Response:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}")


class FakeEmbyishServer:
    """Stands in for the Emby/Jellyfin client: pages of /Items and per-item segments.

    The paging and retry are the real client's; only its HTTP request is answered here.
    """

    iter_items = EmbyApiClient.iter_items
    vendor_name = "Jellyfin"

    vendor_name = "Jellyfin"
    iter_items = EmbyApiClient.iter_items
    _get_json_object = EmbyApiClient._get_json_object

    def __init__(self, items, segments=None, fail_status=None, fail_first=0, fail_parent=None):
        self.items = items
        self.fail_first = fail_first
        self.fail_parent = fail_parent
        self.segments = segments or {}
        self.fail_status = fail_status
        self.calls = []

    def _request(self, method, path, params=None, **kwargs):
        self.calls.append(dict(params or {}))
        self.timeouts = getattr(self, "timeouts", []) + [kwargs.get("timeout")]
        if self.fail_first:
            self.fail_first -= 1
            raise requests.Timeout("slow")
        if self.fail_parent and params["ParentId"] == self.fail_parent:
            return _Response({}, 500)
        if self.fail_status:
            return _Response({}, self.fail_status)
        start = params["StartIndex"]
        return _Response({"Items": self.items[start : start + params["Limit"]], "TotalRecordCount": len(self.items)})

    def get_media_segments(self, item_id):
        return self.segments.get(item_id)


def embyish_item(n, path=None, **extra):
    return {"Id": f"i{n}", "Name": f"Name{n}", "Path": path or f"/media/f{n}.mkv", **extra}
