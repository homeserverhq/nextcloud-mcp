"""Client-facing public URL contract (Section 3L)."""

from __future__ import annotations

import os
from urllib.parse import urlparse

from toon_mcp import toon_to_json

from ..expect import require
from ..harness import Scenario, scenario

URL_TOOLS = [
    "write_file", "delete_file", "list_folder_contents", "create_share",
    "get_share", "list_all_shares", "delete_share", "get_direct_download_url",
    "search_files",
]


def _origin() -> tuple[str, str, str]:
    public = os.getenv("NEXTCLOUD_PUBLIC_URL", "").strip().rstrip("/")
    base = os.getenv("NEXTCLOUD_BASE_URL", "").strip().rstrip("/")
    include = public or base
    if not include:
        raise AssertionError(
            "neither NEXTCLOUD_PUBLIC_URL nor NEXTCLOUD_BASE_URL is set in audit env"
        )
    return include, public, base


def _assert_url(sc: Scenario, label: str, url: object) -> None:
    expected_origin, public, base = _origin()
    value = str(url or "")
    sc.check(label, lambda: require(
        value.startswith(expected_origin),
        f"URL {value!r} does not start with expected origin {expected_origin!r}",
    ))
    if public and base and public != base:
        base_host = urlparse(base).netloc
        if base_host:
            sc.check(label + " hides internal host", lambda: require(
                base_host not in value,
                f"internal host {base_host!r} leaked into client-facing URL {value!r}",
            ))


@scenario("urls", "public_url_rewriting", tools=URL_TOOLS)
def public_url_rewriting(sc: Scenario) -> None:
    name = f"{sc.prefix}-url.txt"
    sc.call("write url fixture", "write_file", {"path": name, "content": "url fixture"})
    sc.cleanup("delete_file", {"path": name}, "cleanup url fixture")

    listing = sc.call("list root for url fixture", "list_folder_contents",
                      {"path": "", "include_all_fields": True})
    items = sc.items("root listing returns items", listing)
    match = [item for item in items if isinstance(item, dict)
             and item.get("displayname") == name]
    require(bool(match), f"url fixture {name} missing from root listing")
    file_id = match[0].get("fileid")
    sc.own(file_id)
    require(bool(file_id), "url fixture has no fileid")

    share = sc.call("create url share", "create_share", {
        "path": f"/{name}", "share_type": "public", "share_with": "",
        "permissions": "read",
    })
    share_id = share.data.get("id")
    sc.own(share_id)
    sc.cleanup("delete_share", {"id": share_id}, "cleanup url share")
    _assert_url(sc, "public share URL uses public origin", share.data.get("url"))

    got = sc.call("get url share", "get_share",
                  {"id": share_id, "include_all_fields": True})
    _assert_url(sc, "get_share URL uses public origin", got.data.get("url"))

    all_call = sc.call("list shares for url", "list_all_shares",
                       {"include_all_fields": True})
    shares = sc.items("list_all_shares returns items", all_call)
    found = [item for item in shares if isinstance(item, dict)
             and str(item.get("id")) == str(share_id)]
    require(bool(found), "url share missing from list_all_shares")
    _assert_url(sc, "list_all_shares URL uses public origin", found[0].get("url"))

    direct = sc.call("direct download url", "get_direct_download_url",
                     {"file_id": file_id})
    _assert_url(sc, "direct download URL uses public origin", direct.data.get("url"))

    search = sc.call("search files for url", "search_files",
                     {"query": name, "limit": 10, "include_all_fields": True})
    results = sc.items("search_files returns items", search)
    match = [item for item in results if isinstance(item, dict)
             and (item.get("resourceUrl") or item.get("title") == name)]
    require(bool(match), "url fixture missing from search_files")
    resource_url = match[0].get("resourceUrl") or ""
    if resource_url:
        _assert_url(sc, "search result resourceUrl uses public origin", resource_url)
    else:
        sc.skip("search result resourceUrl", "search_files",
                "Nextcloud search provider returned no resourceUrl for this result")

    sc.call("delete url share", "delete_share", {"id": share_id})
    sc.call("delete url fixture", "delete_file", {"path": name})
