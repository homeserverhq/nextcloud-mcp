"""Direct backend helpers and disposable-tenant adapter for the audit suite.

Direct HTTP calls are limited to independent truth checks, pre/post snapshots,
tenant setup/teardown, residue scans, and fixture cleanup where the MCP surface
cannot perform them. They never replace an MCP call whose behaviour is under
test and never touch pre-existing data.
"""

from __future__ import annotations

import base64
import os
import secrets
import xml.etree.ElementTree as ET
from typing import Any
from urllib.parse import quote

import httpx


def _credentials() -> tuple[str, str]:
    token = os.getenv("API_KEY", "").strip()
    if not token:
        return (
            os.getenv("NEXTCLOUD_USER", ""),
            os.getenv("NEXTCLOUD_PASSWORD", ""),
        )
    decoded = base64.b64decode(token).decode("utf-8")
    user, _, password = decoded.partition(":")
    return user, password


class Backend:
    def __init__(self, base_url: str | None = None,
                 user: str | None = None, password: str | None = None):
        self.base_url = (
            base_url
            or os.getenv("NEXTCLOUD_BASE_URL")
            or "http://nextcloud-web:80"
        ).rstrip("/")
        if user is None:
            self.user, self.password = _credentials()
        else:
            self.user, self.password = user, password or ""
        self.auth = (self.user, self.password)

    def dav_path(self, path: str) -> str:
        return (
            f"/remote.php/dav/files/{quote(self.user, safe='')}/"
            f"{quote(path.lstrip('/'), safe='/')}"
        )

    def set_favorite(self, path: str, favorite: bool = True) -> None:
        body = f"""<?xml version="1.0" encoding="utf-8"?>
<d:propertyupdate xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns">
  <d:set>
    <d:prop>
      <oc:favorite>{1 if favorite else 0}</oc:favorite>
    </d:prop>
  </d:set>
</d:propertyupdate>"""
        response = httpx.request(
            "PROPPATCH",
            f"{self.base_url}{self.dav_path(path)}",
            auth=self.auth,
            headers={
                "Content-Type": "application/xml; charset=utf-8",
                "OCS-APIRequest": "true",
            },
            content=body,
            timeout=30.0,
        )
        response.raise_for_status()

    def put_bytes(self, path: str, data: bytes,
                  content_type: str = "application/octet-stream") -> None:
        """Upload a binary fixture that cannot be written as a string."""
        response = httpx.request(
            "PUT",
            f"{self.base_url}{self.dav_path(path)}",
            auth=self.auth,
            headers={"Content-Type": content_type},
            content=data,
            timeout=60.0,
        )
        response.raise_for_status()

    def fetch(self, url: str) -> httpx.Response:
        if url.startswith("/"):
            url = f"{self.base_url}{url}"
        return httpx.get(url, auth=self.auth, follow_redirects=True, timeout=60.0)

    def delete_mail_message(self, account_id: int, message_id: int) -> None:
        """Delete an audit-created mail message through the Mail app API."""
        response = httpx.request(
            "DELETE",
            f"{self.base_url}/index.php/apps/mail/api/messages/{message_id}",
            auth=self.auth,
            headers={"OCS-APIRequest": "true"},
            timeout=30.0,
        )
        if response.status_code not in (200, 202, 204, 404):
            response.raise_for_status()

    def sync_mailbox(self, mailbox_id: int) -> dict:
        # Mail app 6.x requires init=true to populate an uncached mailbox;
        # without it the endpoint returns 428 Precondition Required.
        response = httpx.request(
            "POST",
            f"{self.base_url}/index.php/apps/mail/api/mailboxes/{mailbox_id}/sync",
            params={"init": "true"},
            auth=self.auth,
            headers={"OCS-APIRequest": "true", "Accept": "application/json"},
            timeout=120.0,
        )
        response.raise_for_status()
        return response.json() if response.content else {}

    def talk_room(self, token: str) -> dict:
        response = httpx.get(
            f"{self.base_url}/ocs/v2.php/apps/spreed/api/v4/room/{token}",
            auth=self.auth,
            headers={"OCS-APIRequest": "true", "Accept": "application/json"},
            timeout=30.0,
        )
        response.raise_for_status()
        return (response.json().get("ocs") or {}).get("data") or {}


class NextcloudAdapter:
    """Disposable tenant setup/teardown plus pre/post snapshot + residue."""

    SNAPSHOT_RESOURCES = (
        "notes", "tables", "deck_boards", "collectives", "circles",
        "calendars", "addressbooks", "talk_rooms", "shares", "files",
        "notifications",
    )

    def __init__(self, token: str):
        self.base_url = (
            os.getenv("NEXTCLOUD_BASE_URL") or "http://nextcloud-web:80"
        ).rstrip("/")
        self.token = token
        try:
            decoded = base64.b64decode(token).decode("utf-8")
            self.user, _, self.password = decoded.partition(":")
        except Exception:
            self.user, self.password = "", ""
        self.own_user_id = self.user
        self.profile: dict[str, Any] = {}
        self.is_admin = False
        self.tenant: dict[str, Any] | None = None
        self.allowed_mutation_ids: set[str] = set()
        self.snapshot: dict[str, dict[str, Any]] = {}
        self.snapshot_errors: dict[str, str] = {}
        self.side_effects: dict[str, str] = {
            "activity": "Activity stream entries cannot be deleted and are not snapshotted.",
            "mail": "Mail delivery/IMAP cache is external state and is not snapshotted; audit mail fixtures are deleted through the Mail API.",
            "collaboration_collections": "Nextcloud exposes no delete endpoint for collaboration collections; create_collection is recorded as an explicit skipped tool.",
        }
        self.headers = {
            "Authorization": f"Basic {token}",
            "OCS-APIRequest": "true",
            "Accept": "application/json",
        }
        self.client = httpx.Client(headers=self.headers, timeout=60.0)

    # -- HTTP helpers ------------------------------------------------------

    def _ocs(self, method: str, path: str, *, params: dict[str, Any] | None = None,
             json: Any = None, data: Any = None) -> Any:
        query = {"format": "json"}
        if params:
            query.update(params)
        response = self.client.request(
            method, f"{self.base_url}{path}", params=query,
            json=json, data=data, timeout=60.0,
        )
        response.raise_for_status()
        payload = response.json() if response.content else {}
        ocs = payload.get("ocs") if isinstance(payload, dict) else None
        if isinstance(ocs, dict):
            meta = ocs.get("meta") or {}
            if int(meta.get("statuscode", 200)) >= 400:
                raise RuntimeError(f"OCS {meta.get('statuscode')}: {meta.get('message', '')}")
            return ocs.get("data")
        return payload

    def _raw(self, method: str, path: str, *, params: dict[str, Any] | None = None,
             json: Any = None, data: Any = None) -> Any:
        response = self.client.request(
            method, f"{self.base_url}{path}", params=params,
            json=json, data=data, timeout=90.0,
        )
        response.raise_for_status()
        if not response.content:
            return {}
        try:
            return response.json()
        except ValueError:
            return {}

    def _dav_list(self, path: str) -> list[dict[str, str]]:
        body = """<?xml version="1.0" encoding="utf-8"?>
<d:propfind xmlns:d="DAV:"><d:prop><d:resourcetype/><d:displayname/></d:prop></d:propfind>"""
        response = self.client.request(
            "PROPFIND", f"{self.base_url}{path}",
            headers={
                "Authorization": f"Basic {self.token}",
                "Depth": "1",
                "Content-Type": "application/xml; charset=utf-8",
            },
            content=body, timeout=60.0,
        )
        response.raise_for_status()
        root = ET.fromstring(response.text)
        ns = {"d": "DAV:"}
        base_path = path.rstrip("/")
        items: list[dict[str, str]] = []
        for entry in root.findall("d:response", ns):
            href = entry.findtext("d:href", "", ns)
            display = entry.findtext(".//d:displayname", "", ns)
            if href.rstrip("/") == base_path:
                continue
            # Nextcloud CalDAV keeps deleted calendars in a trashbin view under
            # the same collection; exclude them from live snapshots/residue.
            types = [
                el.tag.split("}")[-1]
                for el in entry.findall(".//d:resourcetype/*", ns)
            ]
            if "deleted-calendar" in types:
                continue
            leaf = href.rstrip("/").rsplit("/", 1)[-1]
            name = display or leaf
            items.append({"id": href.rstrip("/"), "name": name})
        return items

    # -- resource listing for snapshot / residue ---------------------------

    def _list_resource(self, resource: str) -> list[dict[str, Any]]:
        if resource == "notes":
            data = self._raw("GET", "/index.php/apps/notes/api/v1/notes")
            return [
                {"id": str(item.get("id")), "name": str(item.get("title") or item.get("category") or "")}
                for item in (data if isinstance(data, list) else [])
                if isinstance(item, dict)
            ]
        if resource == "tables":
            data = self._ocs("GET", "/ocs/v2.php/apps/tables/api/2/tables")
            return [
                {"id": str(item.get("id")), "name": str(item.get("title") or "")}
                for item in (data if isinstance(data, list) else [])
                if isinstance(item, dict)
            ]
        if resource == "deck_boards":
            data = self._raw("GET", "/index.php/apps/deck/api/v1.0/boards")
            # Deck soft-deletes boards (deletedAt != 0); they stay in the list
            # but are inaccessible. Exclude them from live snapshots/residue.
            return [
                {"id": str(item.get("id")), "name": str(item.get("title") or "")}
                for item in (data if isinstance(data, list) else [])
                if isinstance(item, dict) and not item.get("deletedAt")
            ]
        if resource == "collectives":
            items: list[dict[str, Any]] = []
            for path in (
                "/ocs/v2.php/apps/collectives/api/v1.0/collectives",
                "/ocs/v2.php/apps/collectives/api/v1.0/collectives/trash",
            ):
                data = self._ocs("GET", path)
                rows = data.get("collectives", data) if isinstance(data, dict) else data
                for item in rows if isinstance(rows, list) else []:
                    if isinstance(item, dict):
                        items.append({"id": str(item.get("id")), "name": str(item.get("name") or "")})
            return items
        if resource == "circles":
            data = self._ocs("GET", "/ocs/v2.php/apps/circles/circles")
            return [
                {"id": str(item.get("id")), "name": str(item.get("name") or item.get("displayName") or "")}
                for item in (data if isinstance(data, list) else [])
                if isinstance(item, dict)
            ]
        if resource == "calendars":
            return self._dav_list(f"/remote.php/dav/calendars/{quote(self.user, safe='')}/")
        if resource == "addressbooks":
            return self._dav_list(f"/remote.php/dav/addressbooks/users/{quote(self.user, safe='')}/")
        if resource == "talk_rooms":
            data = self._ocs("GET", "/ocs/v2.php/apps/spreed/api/v4/room")
            return [
                {"id": str(item.get("token")), "name": str(item.get("displayName") or item.get("name") or "")}
                for item in (data if isinstance(data, list) else [])
                if isinstance(item, dict)
            ]
        if resource == "shares":
            data = self._ocs("GET", "/ocs/v2.php/apps/files_sharing/api/v1/shares")
            return [
                {"id": str(item.get("id")), "name": str(item.get("path") or "")}
                for item in (data if isinstance(data, list) else [])
                if isinstance(item, dict)
            ]
        if resource == "files":
            return self._dav_list(f"/remote.php/dav/files/{quote(self.user, safe='')}/")
        if resource == "notifications":
            data = self._ocs("GET", "/ocs/v2.php/apps/notifications/api/v2/notifications")
            return [
                {"id": str(item.get("notification_id") or item.get("id")),
                 "name": str(item.get("subject") or "")}
                for item in (data if isinstance(data, list) else [])
                if isinstance(item, dict)
            ]
        raise ValueError(f"unknown resource {resource}")

    def _search_files(self, term: str) -> list[dict[str, Any]]:
        data = self._ocs(
            "GET", "/ocs/v2.php/search/providers/files/search",
            params={"term": term, "limit": 100},
        )
        if isinstance(data, dict):
            rows = data.get("entries") or data.get("results") or []
        else:
            rows = data or []
        out: list[dict[str, Any]] = []
        for item in rows if isinstance(rows, list) else []:
            if isinstance(item, dict):
                out.append({
                    "id": str(item.get("resourceUrl") or item.get("title") or ""),
                    "name": str(item.get("title") or item.get("subline") or ""),
                })
        return out

    # -- preflight / teardown ---------------------------------------------

    def preflight(self, run_id: str, full: bool = False) -> list[str]:
        warnings: list[str] = []
        try:
            self.profile = self._ocs(
                "GET", f"/ocs/v2.php/cloud/users/{quote(self.user, safe='')}"
            ) or {}
            groups = self.profile.get("groups") or []
            self.is_admin = "admin" in groups
        except Exception as exc:
            warnings.append(f"could not read admin profile: {exc}")
        self.own_user_id = str(self.profile.get("id") or self.user)
        self.allowed_mutation_ids.add(self.own_user_id)
        try:
            accounts = self._raw("GET", "/index.php/apps/mail/api/accounts")
            for account in accounts if isinstance(accounts, list) else []:
                if isinstance(account, dict):
                    for key in ("id", "accountId"):
                        if account.get(key) is not None:
                            self.allowed_mutation_ids.add(str(account[key]))
        except Exception as exc:
            warnings.append(f"could not list mail accounts: {exc}")

        tenant_enabled = os.getenv("AUDIT_TENANT", "true").lower() not in ("false", "0", "no")
        if tenant_enabled:
            user_id = f"mcpaudit{run_id}"
            password = f"McpAudit-{secrets.token_hex(12)}!"
            try:
                self._ocs(
                    "POST", "/ocs/v2.php/cloud/users",
                    data={"userid": user_id, "password": password,
                          "displayName": "Audit Tenant"},
                )
                self.tenant = {
                    "user_id": user_id,
                    "password": password,
                    "token": base64.b64encode(f"{user_id}:{password}".encode()).decode(),
                    "display_name": "Audit Tenant",
                    "created": True,
                }
                self.allowed_mutation_ids.add(user_id)
            except Exception as exc:
                warnings.append(f"could not create disposable tenant: {exc}")
                env_user = os.getenv("AUDIT_SECOND_USER", "").strip()
                env_password = os.getenv("AUDIT_SECOND_PASSWORD", "").strip()
                if env_user and env_password:
                    self.tenant = {
                        "user_id": env_user,
                        "password": env_password,
                        "token": base64.b64encode(f"{env_user}:{env_password}".encode()).decode(),
                        "display_name": "",
                        "created": False,
                    }
        if full:
            self.snapshot = {}
            self.snapshot_errors = {}
            for resource in self.SNAPSHOT_RESOURCES:
                try:
                    items = self._list_resource(resource)
                except Exception as exc:
                    self.snapshot_errors[resource] = str(exc)
                    continue
                self.snapshot[resource] = {
                    "count": len(items),
                    "ids": {str(item["id"]) for item in items},
                }
            if not self.is_admin:
                warnings.append("audit identity is not admin; tenant creation may be unavailable")
        return warnings

    def teardown_tenant(self) -> list[str]:
        if not self.tenant or not self.tenant.get("created"):
            return []
        errors: list[str] = []
        user_id = self.tenant["user_id"]
        try:
            self._ocs("DELETE", f"/ocs/v2.php/cloud/users/{quote(user_id, safe='')}")
        except Exception as exc:
            # Verify whether the user is actually gone.
            try:
                self._ocs("GET", f"/ocs/v2.php/cloud/users/{quote(user_id, safe='')}")
                errors.append(f"tenant {user_id} still present after delete: {exc}")
            except Exception:
                pass
        return errors

    def tenant_token(self) -> str:
        return self.tenant["token"] if self.tenant else ""

    # -- residue -----------------------------------------------------------

    def residue(self, run_id: str) -> dict[str, Any]:
        prefix = f"MCPAudit-{run_id}"
        counts: dict[str, int] = {}
        examples: dict[str, list[str]] = {}
        errors: dict[str, str] = {}
        count_diffs: dict[str, dict[str, int]] = {}
        missing_pre_existing: dict[str, list[str]] = {}
        for resource in self.SNAPSHOT_RESOURCES:
            try:
                items = self._list_resource(resource)
            except Exception as exc:
                errors[resource] = str(exc)
                continue
            matches = [
                item for item in items
                if prefix.lower() in str(item.get("name", "")).lower()
            ]
            counts[resource] = len(matches)
            examples[resource] = [str(item.get("name", ""))[:120] for item in matches[:5]]
            before = self.snapshot.get(resource)
            if before:
                after_ids = {str(item["id"]) for item in items}
                missing = sorted(before["ids"] - after_ids)
                if missing:
                    missing_pre_existing[resource] = missing[:5]
                if before["count"] != len(items):
                    count_diffs[resource] = {"before": before["count"], "after": len(items)}
        try:
            search_items = self._search_files(prefix)
            counts["files_search"] = len(search_items)
            examples["files_search"] = [
                str(item.get("name", ""))[:120] for item in search_items[:5]
            ]
        except Exception as exc:
            errors["files_search"] = str(exc)
        return {
            "prefix": prefix,
            "counts": counts,
            "examples": examples,
            "errors": errors,
            "count_diffs": count_diffs,
            "missing_pre_existing": missing_pre_existing,
            "side_effects": self.side_effects,
        }

    def close(self) -> None:
        self.client.close()
