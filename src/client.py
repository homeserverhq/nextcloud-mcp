import asyncio
import contextlib
import mimetypes
import os
import re
import datetime as dt
import tempfile
import uuid
import xml.etree.ElementTree as ET
from typing import Any, Optional
from urllib.parse import quote, urlparse

import httpx
from icalendar import Calendar as ICal, Event, Todo, vCalAddress, vText
import vobject
from vobject import vCard as VCard, readOne as vcard_read
from vobject.vcard import Address as VCardAddress

from .extract import extract_content


# DAV XML namespaces
NS_DAV = "DAV:"
NS_CAL = "urn:ietf:params:xml:ns:caldav"
NS_CARD = "urn:ietf:params:xml:ns:carddav"


ISO_8601_HINT = "ISO 8601 (YYYY-MM-DDTHH:MM:SS+HH:MM or ...Z, e.g. 2026-06-22T15:00:00-04:00)"


def _parse_iso_datetime(value: str, field: str = "datetime") -> dt.datetime:
    """Parse the one ISO 8601 format accepted by every tool.

    Tools accept only strings with an explicit UTC offset. Naive datetimes,
    date-only values, epoch numbers, and other types are rejected so a
    timestamp is never silently interpreted in the server's local timezone.
    """
    if not isinstance(value, str):
        raise ValueError(
            f"Invalid {field}: expected an ISO 8601 string, got {type(value).__name__}. "
            f"Use {ISO_8601_HINT}."
        )
    text = value.strip()
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(
            f"Invalid {field}: {value!r} is not a valid ISO 8601 datetime. "
            f"Use {ISO_8601_HINT}."
        ) from exc
    if "T" not in text:
        raise ValueError(
            f"Invalid {field}: {value!r} must be a full date and time separated by 'T'. "
            f"Use {ISO_8601_HINT}."
        )
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(
            f"Invalid {field}: {value!r} is missing a UTC offset. "
            f"Use {ISO_8601_HINT}."
        )
    return parsed


def _to_utc_datetime(value: str, field: str = "datetime") -> dt.datetime:
    """Parse an ISO 8601 datetime, normalizing offset-aware values to UTC.

    icalendar otherwise serializes numeric offsets such as -06:00 as
    TZID="UTC-06:00", which CalDAV clients using node-ical (e.g. Twenty)
    cannot parse, causing the event to be skipped during sync.
    """
    return _parse_iso_datetime(value, field).astimezone(dt.timezone.utc)


def _to_utc_iso(value: str, field: str = "datetime") -> str:
    """Return the UTC ISO 8601 representation used by JSON APIs."""
    return _to_utc_datetime(value, field).isoformat()


def _to_dav_datetime(value: str, field: str = "datetime") -> str:
    """Convert an ISO 8601 date-time string to DAV/ICAL format."""
    return _to_utc_datetime(value, field).strftime("%Y%m%dT%H%M%SZ")


def _to_date(value: str, field: str = "datetime") -> str:
    """Return the calendar date as written in the supplied offset."""
    return _parse_iso_datetime(value, field).strftime("%Y-%m-%d")


def _parse_date_only(value: str, field: str = "date") -> dt.date:
    """Parse an ISO 8601 calendar date (YYYY-MM-DD); reject datetime/epoch input."""
    if not isinstance(value, str):
        raise ValueError(
            f"Invalid {field}: expected an ISO 8601 date string, got {type(value).__name__}. "
            "Use ISO 8601 date format (2026-06-22)."
        )
    text = value.strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        raise ValueError(
            f"Invalid {field}: {value!r} is not a date-only ISO 8601 value. "
            "Use ISO 8601 date format (2026-06-22)."
        )
    try:
        return dt.date.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(
            f"Invalid {field}: {value!r} is not a valid ISO 8601 date. "
            "Use ISO 8601 date format (2026-06-22)."
        ) from exc


def _to_date_only(value: str, field: str = "date") -> str:
    """Validate and return an ISO 8601 date-only (YYYY-MM-DD) string."""
    return _parse_date_only(value, field).isoformat()


def _to_epoch(value: str, field: str = "datetime") -> int:
    """Return the Unix timestamp in seconds for an ISO 8601 datetime."""
    return int(_to_utc_datetime(value, field).timestamp())


ICAL_DATETIME_KEYS = {"DTSTART", "DTEND", "DUE", "DTSTAMP", "CREATED",
                      "LAST-MODIFIED", "RECURRENCE-ID"}


def _ical_value_to_iso(value: Any) -> Optional[str]:
    """Normalize an icalendar date/datetime property to UTC ISO 8601.

    Tools return the same ISO 8601 shape they accept so values can be read
    back and passed straight into another call without reformatting.
    """
    dt_obj = getattr(value, "dt", None)
    if isinstance(dt_obj, dt.datetime):
        if dt_obj.tzinfo is None or dt_obj.utcoffset() is None:
            dt_obj = dt_obj.replace(tzinfo=dt.timezone.utc)
        return dt_obj.astimezone(dt.timezone.utc).isoformat()
    if isinstance(dt_obj, dt.date):
        return dt.datetime(dt_obj.year, dt_obj.month, dt_obj.day,
                           tzinfo=dt.timezone.utc).isoformat()
    return None


def _strip_dav_prefix(uri: str, resource: str) -> str:
    """Strip /remote.php/dav/{resource}/ prefix from a URI if it's already present.
    Allows callers to pass either short form (user/cal) or full DAV href
    (/remote.php/dav/calendars/user/cal/)."""
    prefix = f"/remote.php/dav/{resource}/"
    if uri.startswith(prefix):
        return uri[len(prefix):].rstrip("/")
    return uri


COMMON_FIELDS: dict[str, set[str] | None] = {
    "calendar":         {"href", "displayname", "resourcetype", "calendar_uri"},
    "event":            {"summary", "dtstart", "dtend", "location", "uid", "event_uid", "status"},
    "todo":             {"summary", "due", "priority", "status", "uid", "todo_uid"},
    "addressbook":      {"href", "displayname", "resourcetype", "addressbook_uri"},
    "contact":          {"fn", "email", "telephone", "organization", "contact_uid"},
    "note":             {"id", "title", "category", "favorite", "content"},
    "file":             {"href", "displayname", "getcontenttype", "getcontentlength", "resourcetype", "fileid"},
    "share":            {"id", "share_type", "path", "uid_owner", "displayname_owner", "share_with", "permissions", "file_source", "token", "url"},
    "notification":     {"id", "notification_id", "app", "subject"},
    "activity":         {"activity_id", "type", "user", "subject", "object_type", "datetime"},
    "user":             {"id", "display-name", "email", "groups", "enabled"},
    "user_status":      {"userId", "status", "icon", "messageId", "message", "clearAt"},
    "ooo":              {"userId", "firstDay", "lastDay", "status", "message"},
    "capabilities":     {"core", "dav", "files", "files_sharing", "theming", "provisioning_api", "systemtags", "user_status", "weather_status"},
    "board":            {"id", "title", "color", "archived"},
    "stack":            {"id", "title", "order"},
    "card":             {"id", "title", "description", "duedate", "startdate", "type", "archived", "done", "labels", "assignedUsers"},
    "label":            {"id", "title", "color"},
    "mail_account":     {"id", "accountId", "name", "emailAddress"},
    "mailbox":          {"databaseId", "id", "name", "unread", "specialUse"},
    "mail_message":     {"id", "databaseId", "uid", "subject", "from", "to", "flags"},
    "talk_message":     {"id", "actorDisplayName", "timestamp", "message", "messageType"},
    "talk_room":        {"token", "displayName", "type", "participantType", "name"},
    "talk_participant": {"attendeeId", "displayName", "participantType", "actorType", "actorId"},
    "table":            {"id", "title", "emoji", "description"},
    "table_schema":     {"title", "emoji", "columns"},
    "row":              {"id", "tableId", "createdBy", "data"},
    "collective":       {"id", "name", "emoji", "collective"},
    "collective_page":  {"id", "title", "emoji", "parentId", "subpageOrder", "page"},
    "collective_tag":   {"id", "name", "color", "tag"},
    "collection":       {"id", "name", "resources"},
    "search_result":    {"title", "subline", "resourceUrl", "attributes"},
    "search_provider":  {"id", "name", "inAppSearch"},
    "file_reminder":    {"dueDate"},
    "activity_filter":  {"id", "name"},
    "predefined_status": {"id", "icon", "message"},
    "circle":           {"id", "name", "displayName", "source", "population"},
    "folder_tree":      {"id", "basename", "displayName", "children"},
    "group":            {"id", "displayname"},
    "group_member":     {"id", "displayname"},
    "direct_download":  {"url"},
    "freebusy":         None,
}


class NextcloudClient:
    _URL_FIELD_NAMES = {"url", "resourceUrl", "link", "downloadUrl"}

    def __init__(self, base_url: Optional[str] = None):
        self.base_url = (base_url or os.getenv("NEXTCLOUD_BASE_URL", "")).rstrip("/")
        if not self.base_url:
            raise ValueError(
                "NEXTCLOUD_BASE_URL required. Set NEXTCLOUD_BASE_URL env var "
                "or pass base_url."
            )
        parsed_base = urlparse(self.base_url)
        if parsed_base.scheme not in ("http", "https") or not parsed_base.netloc:
            raise ValueError(
                "NEXTCLOUD_BASE_URL must include an http:// or https:// scheme and host, "
                f"got {self.base_url!r}."
            )
        public_url = (os.getenv("NEXTCLOUD_PUBLIC_URL") or self.base_url).strip().rstrip("/")
        parsed_public = urlparse(public_url)
        if parsed_public.scheme not in ("http", "https") or not parsed_public.netloc:
            raise ValueError(
                "NEXTCLOUD_PUBLIC_URL must include an http:// or https:// scheme and host, "
                f"got {public_url!r}."
            )
        self.public_url = public_url
        # Internal URL prefixes rewritten to NEXTCLOUD_PUBLIC_URL in responses.
        origin = f"{parsed_base.scheme}://{parsed_base.netloc}"
        prefixes = {self.base_url, origin}
        if parsed_base.hostname:
            prefixes.add(f"{parsed_base.scheme}://{parsed_base.hostname}")
            if parsed_base.port and parsed_base.port not in (80, 443):
                prefixes.add(f"{parsed_base.scheme}://{parsed_base.hostname}:{parsed_base.port}")
        self._internal_prefixes = sorted(prefixes, key=len, reverse=True)

    def _rewrite_url_string(self, value: str, field_name: str = "") -> str:
        for prefix in self._internal_prefixes:
            if value.startswith(prefix):
                return self.public_url + value[len(prefix):]
        if field_name in self._URL_FIELD_NAMES and value.startswith("/"):
            return self.public_url + value
        return value

    def _rewrite_urls(self, value: Any, field_name: str = "") -> Any:
        if isinstance(value, dict):
            return {
                key: self._rewrite_urls(item, str(key))
                for key, item in value.items()
            }
        if isinstance(value, list):
            return [self._rewrite_urls(item, field_name) for item in value]
        if isinstance(value, str):
            return self._rewrite_url_string(value, field_name)
        return value

    @staticmethod
    def extract_username(api_key: str) -> str:
        import base64
        try:
            decoded = base64.b64decode(api_key).decode("utf-8")
            return decoded.split(":")[0]
        except Exception:
            return ""

    @staticmethod
    def _filter_fields(items, entity_type: str, include_all: bool, default_fields: set = None):
        if include_all:
            return items
        keys = default_fields if default_fields is not None else COMMON_FIELDS.get(entity_type)
        if keys is None:
            return items

        def _filter_single(item):
            if not isinstance(item, dict):
                return item
            result = {k: v for k, v in item.items() if k in keys}
            if "children" in item and isinstance(item["children"], list):
                result["children"] = [_filter_single(c) for c in item["children"]]
            return result

        if isinstance(items, dict):
            return _filter_single(items)
        if isinstance(items, list):
            return [_filter_single(item) for item in items]
        return items

    def _get_headers(self, api_key: Optional[str] = None) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "OCS-APIRequest": "true",
        }
        if api_key:
            headers["Authorization"] = f"Basic {api_key}"
        return headers

    def _get_dav_headers(self, api_key: Optional[str] = None) -> dict[str, str]:
        headers = {}
        if api_key:
            headers["Authorization"] = f"Basic {api_key}"
        return headers

    @staticmethod
    def _rewind_upload_files(files: Any) -> None:
        if isinstance(files, dict):
            entries = files.values()
        elif isinstance(files, list):
            entries = files
        else:
            return
        for entry in entries:
            file_obj = None
            if isinstance(entry, tuple):
                if len(entry) >= 2 and isinstance(entry[1], tuple):
                    file_obj = entry[1][1]
                elif len(entry) >= 2:
                    file_obj = entry[1]
            seek = getattr(file_obj, "seek", None)
            if callable(seek):
                try:
                    seek(0)
                except Exception:
                    pass

    async def _request_with_retry(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        timeout: float = 60.0,
        retries: int = 8,
        **kwargs: Any,
    ) -> httpx.Response:
        for attempt in range(1, retries + 1):
            if kwargs.get("files"):
                self._rewind_upload_files(kwargs["files"])
            async with httpx.AsyncClient(timeout=timeout) as client:
                response = await client.request(method, url, headers=headers, **kwargs)
            is_rate_limited = (
                response.status_code == 429
                or (response.status_code >= 500 and "rate limited" in response.text.lower())
            )
            if is_rate_limited and attempt < retries:
                retry_after = response.headers.get("Retry-After")
                if retry_after:
                    try:
                        delay = int(retry_after)
                    except ValueError:
                        delay = 2 ** attempt
                else:
                    delay = 2 ** attempt
                await asyncio.sleep(delay)
                continue
            return response
        return response

    def _unwrap_ocs(self, data: Any, is_raw_json: bool = False) -> Any:
        if is_raw_json:
            return data
        if isinstance(data, dict) and "ocs" in data:
            ocs = data["ocs"]
            meta = ocs.get("meta", {})
            if meta.get("statuscode", 200) >= 400:
                raise Exception(f"OCS API error: {meta.get('statuscode')} {meta.get('message', '')}")
            return ocs.get("data", {})
        return data

    async def request(
        self,
        method: str,
        path: str,
        api_key: Optional[str] = None,
        is_ocs: bool = True,
        is_raw_json: bool = False,
        **kwargs: Any,
    ) -> Any:
        url = f"{self.base_url}{path}"
        if is_ocs:
            headers = self._get_headers(api_key)
            params = kwargs.get("params") or {}
            if isinstance(params, dict) and "format" not in params:
                params["format"] = "json"
                kwargs["params"] = params
        else:
            headers = self._get_dav_headers(api_key)
        if "headers" in kwargs:
            headers.update(kwargs.pop("headers"))
        if kwargs.get("files"):
            headers.pop("Content-Type", None)

        timeout = kwargs.pop("timeout", 60.0)
        response = await self._request_with_retry(method, url, headers, timeout=timeout, **kwargs)
        if response.status_code == 304:
            # Nextcloud returns 304 for empty activity streams (and other
            # conditional GETs) with no body; treat it as "no data".
            return [] if is_ocs else {}
        response.raise_for_status()
        if response.status_code == 204:
            return {}
        ct = response.headers.get("content-type", "")
        if ct.startswith("application/json") or ct.startswith("text/json"):
            data = response.json()
            if is_ocs:
                return self._rewrite_urls(self._unwrap_ocs(data, is_raw_json))
            return self._rewrite_urls(data)
        if ct.startswith("text/") or ct.startswith("application/xml") or ct.startswith("application/octet-stream"):
            return {"text": response.text, "content_type": ct, "status": response.status_code}
        return {"content": response.content, "content_type": ct, "status": response.status_code}

    async def get(self, path: str, api_key: Optional[str] = None, **kwargs: Any) -> Any:
        return await self.request("GET", path, api_key, **kwargs)

    async def post(self, path: str, api_key: Optional[str] = None, **kwargs: Any) -> Any:
        return await self.request("POST", path, api_key, **kwargs)

    async def put(self, path: str, api_key: Optional[str] = None, **kwargs: Any) -> Any:
        return await self.request("PUT", path, api_key, **kwargs)

    async def delete(self, path: str, api_key: Optional[str] = None, **kwargs: Any) -> Any:
        return await self.request("DELETE", path, api_key, **kwargs)

    # =========================================================================
    # DAV Protocol Helpers
    # =========================================================================

    def _propfind_xml(self, props: list[str]) -> str:
        prop_elements = "\n".join(f"      <{p}/>" for p in props)
        return f"""<?xml version="1.0" encoding="utf-8"?>
<d:propfind xmlns:d="DAV:" xmlns:cs="http://calendarserver.org/ns/"
            xmlns:c="urn:ietf:params:xml:ns:caldav"
            xmlns:card="urn:ietf:params:xml:ns:carddav"
            xmlns:oc="http://owncloud.org/ns">
  <d:prop>
{prop_elements}
  </d:prop>
</d:propfind>"""

    def _calendar_query_xml(self, filters: dict[str, str] = None,
                            comp_filter: str = "VEVENT",
                            expand: bool = True) -> str:
        time_range = ""
        expand_xml = ""
        if filters:
            start = filters.get("start", "")
            end = filters.get("end", "")
            if start and end:
                time_range = f"""          <c:time-range start="{start}" end="{end}"/>"""
                # Ask the server to expand recurring events into concrete
                # occurrences. Without this, a recurring event is returned as
                # its master with the original (possibly ancient) DTSTART.
                # SabreDAV's VTODO expansion drops DUE, so only expand VEVENT.
                if comp_filter == "VEVENT" and expand:
                    expand_xml = f"""
      <c:expand start="{start}" end="{end}"/>"""
        return f"""<?xml version="1.0" encoding="utf-8"?>
<c:calendar-query xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">
  <d:prop>
    <d:getetag/>
    <d:resourcetype/>
    <c:calendar-data>{expand_xml}
    </c:calendar-data>
  </d:prop>
  <c:filter>
    <c:comp-filter name="VCALENDAR">
      <c:comp-filter name="{comp_filter}">
{time_range}
      </c:comp-filter>
    </c:comp-filter>
  </c:filter>
</c:calendar-query>"""

    def _freebusy_query_xml(self, start: str, end: str) -> str:
        return f"""<?xml version="1.0" encoding="utf-8"?>
<c:free-busy-query xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">
  <c:time-range start="{start}" end="{end}"/>
</c:free-busy-query>"""

    def _parse_dav_multistatus(self, xml_text: str) -> list[dict[str, Any]]:
        root = ET.fromstring(xml_text)
        results = []
        for resp in root.findall(f"{{{NS_DAV}}}response"):
            href = resp.findtext(f"{{{NS_DAV}}}href", "")
            item = {"href": href}
            for propstat in resp.findall(f"{{{NS_DAV}}}propstat"):
                prop = propstat.find(f"{{{NS_DAV}}}prop")
                if prop is not None:
                    for child in prop:
                        tag = child.tag.split("}")[-1] if "}" in child.tag else child.tag
                        item[tag] = child.text or ""
                        if tag == "resourcetype":
                            rt = []
                            for rtc in child:
                                rtt = rtc.tag.split("}")[-1] if "}" in rtc.tag else rtc.tag
                                rt.append(rtt)
                            item["resourcetype"] = rt
                        elif child.text is None and len(child) > 0:
                            item[tag] = ET.tostring(child, encoding="unicode")
                        else:
                            item[tag] = child.text or ""
            results.append(item)
        return results

    async def _dav_request(
        self,
        method: str,
        path: str,
        api_key: Optional[str] = None,
        body: Optional[str] = None,
        content_type: str = "application/xml; charset=utf-8",
        extra_headers: Optional[dict[str, str]] = None,
    ) -> Any:
        headers = self._get_dav_headers(api_key)
        headers["Content-Type"] = content_type
        if extra_headers:
            headers.update(extra_headers)
        url = f"{self.base_url}{path}"
        response = await self._request_with_retry(method, url, headers, content=body, timeout=120.0)
        response.raise_for_status()
        ct = response.headers.get("content-type", "")
        if "xml" in ct or "multistatus" in ct:
            return self._parse_dav_multistatus(response.text)
        return response.text

    async def _dav_get_bytes(self, path: str, api_key: Optional[str] = None) -> tuple[bytes, str]:
        headers = self._get_dav_headers(api_key)
        url = f"{self.base_url}{path}"
        response = await self._request_with_retry("GET", url, headers, timeout=120.0)
        response.raise_for_status()
        content_type = response.headers.get("content-type", "").split(";")[0].strip()
        return response.content, content_type

    async def download_dav_file_to_temp(self, path: str, api_key: Optional[str] = None) -> tuple[str, str, str]:
        headers = self._get_dav_headers(api_key)
        url = f"{self.base_url}{path}"
        filename = os.path.basename(path.rstrip("/")) or "attachment"
        tmp = tempfile.NamedTemporaryFile(prefix="nc-mcp-att-", suffix=f"_{filename}", delete=False)
        tmp_path = tmp.name
        try:
            async with httpx.AsyncClient(timeout=300.0) as client:
                async with client.stream("GET", url, headers=headers) as response:
                    response.raise_for_status()
                    content_type = response.headers.get("content-type", "").split(";")[0].strip()
                    async for chunk in response.aiter_bytes():
                        tmp.write(chunk)
            tmp.close()
            if not content_type or content_type == "application/octet-stream":
                guessed, _ = mimetypes.guess_type(filename)
                if guessed:
                    content_type = guessed
            return tmp_path, filename, content_type or "application/octet-stream"
        except Exception:
            tmp.close()
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise

    async def _dav_get(self, path: str, api_key: Optional[str] = None) -> str:
        """Fetch a DAV resource that is known to be text (iCalendar/vCard)."""
        data, _ = await self._dav_get_bytes(path, api_key)
        return data.decode("utf-8", errors="replace")

    async def _dav_put(self, path: str, body: str | bytes, api_key: Optional[str] = None, content_type: str = "text/calendar; charset=utf-8") -> Any:
        headers = self._get_dav_headers(api_key)
        headers["Content-Type"] = content_type
        url = f"{self.base_url}{path}"
        response = await self._request_with_retry("PUT", url, headers, content=body, timeout=60.0)
        if response.status_code in (200, 201, 204):
            return {"status": response.status_code}
        response.raise_for_status()
        return {"status": response.status_code}

    async def _dav_delete(self, path: str, api_key: Optional[str] = None) -> Any:
        headers = self._get_dav_headers(api_key)
        url = f"{self.base_url}{path}"
        response = await self._request_with_retry("DELETE", url, headers, timeout=60.0)
        if response.status_code in (200, 204):
            return {"status": response.status_code}
        response.raise_for_status()
        return {"status": response.status_code}

    def _full_dav_url(self, path: str) -> str:
        base = self.base_url.rstrip("/")
        return f"{base}{path}"

    async def _dav_move(self, source: str, destination: str, api_key: Optional[str] = None) -> Any:
        headers = self._get_dav_headers(api_key)
        headers["Destination"] = self._full_dav_url(destination)
        url = f"{self.base_url}{source}"
        response = await self._request_with_retry("MOVE", url, headers, timeout=60.0)
        if response.status_code in (200, 201, 204):
            return {"status": response.status_code}
        if response.status_code == 403:
            content, content_type = await self._dav_get_bytes(source, api_key)
            await self._dav_put(destination, content, api_key, content_type=content_type)
            await self._dav_delete(source, api_key)
            return {"status": 201}
        response.raise_for_status()
        return {"status": response.status_code}

    async def _dav_copy(self, source: str, destination: str, api_key: Optional[str] = None) -> Any:
        headers = self._get_dav_headers(api_key)
        headers["Destination"] = self._full_dav_url(destination)
        url = f"{self.base_url}{source}"
        response = await self._request_with_retry("COPY", url, headers, timeout=60.0)
        if response.status_code in (200, 201, 204):
            return {"status": response.status_code}
        if response.status_code == 403:
            content, content_type = await self._dav_get_bytes(source, api_key)
            await self._dav_put(destination, content, api_key, content_type=content_type)
            return {"status": 201}
        response.raise_for_status()
        return {"status": response.status_code}

    async def _dav_mkcol(self, path: str, api_key: Optional[str] = None,
                         body: Optional[str] = None,
                         content_type: str = "application/xml; charset=utf-8") -> Any:
        headers = self._get_dav_headers(api_key)
        headers["Content-Type"] = content_type
        url = f"{self.base_url}{path}"
        response = await self._request_with_retry("MKCOL", url, headers, content=body, timeout=60.0)
        if response.status_code in (200, 201, 204):
            return {"status": response.status_code}
        response.raise_for_status()
        return {"status": response.status_code}

    # =========================================================================
    # iCal Helpers
    # =========================================================================

    @staticmethod
    def _build_organizer_address(organizer: dict) -> vCalAddress:
        address = vCalAddress(f"mailto:{organizer['email']}")
        address.params["CN"] = vText(organizer.get("cn") or organizer["email"])
        return address

    @staticmethod
    def _build_attendee_address(attendee: dict) -> vCalAddress:
        address = vCalAddress(f"mailto:{attendee['email']}")
        address.params["CN"] = vText(attendee.get("cn") or "")
        address.params["CUTYPE"] = vText(attendee.get("cutype") or "INDIVIDUAL")
        address.params["PARTSTAT"] = vText(attendee.get("partstat") or "NEEDS-ACTION")
        address.params["ROLE"] = vText(attendee.get("role") or "REQ-PARTICIPANT")
        address.params["RSVP"] = vText(attendee.get("rsvp") or "TRUE")
        return address

    def _create_ics_event(self, summary: str, dtstart: str, dtend: str,
                          description: str = "", location: str = "",
                          rrule: str = "",
                          uid: str = "",
                          attendees: list[dict] = None,
                          organizer: dict = None,
                          status: str = "CONFIRMED") -> str:
        cal = ICal()
        cal.add("prodid", "-//Nextcloud MCP//nextcloud-mcp//EN")
        cal.add("version", "2.0")
        event = Event()
        event.add("summary", summary)
        event.add("dtstart", _to_utc_datetime(dtstart))
        event.add("dtend", _to_utc_datetime(dtend))
        if status:
            event.add("status", status)
        if description:
            event.add("description", description)
        if location:
            event.add("location", location)
        if rrule:
            event.add("rrule", rrule)
        if uid:
            event.add("uid", uid)
        if organizer:
            event.add("organizer", self._build_organizer_address(organizer))
        if attendees:
            for att in attendees:
                event.add("attendee", self._build_attendee_address(att))
        cal.add_component(event)
        return cal.to_ical().decode("utf-8")

    def _parse_ics_events(self, ics_data: str) -> list[dict[str, Any]]:
        cal = ICal.from_ical(ics_data)
        events = []
        for component in cal.walk():
            if component.name == "VEVENT":
                event = {}
                for key in ("SUMMARY", "DTSTART", "DTEND", "DESCRIPTION",
                            "LOCATION", "UID", "RRULE", "STATUS", "DTSTAMP",
                            "RECURRENCE-ID"):
                    val = component.get(key)
                    if val:
                        if key in ICAL_DATETIME_KEYS:
                            iso = _ical_value_to_iso(val)
                            if iso:
                                event[key.lower()] = iso
                        elif hasattr(val, "to_ical"):
                            event[key.lower()] = val.to_ical().decode("utf-8")
                        else:
                            event[key.lower()] = str(val)
                if "recurrence-id" in event:
                    event["recurrence_id"] = event.pop("recurrence-id")
                events.append(event)
        return events

    def _create_ics_todo(self, summary: str, description: str = "",
                         due_date: str = "", priority: int = 0,
                         status: str = "NEEDS-ACTION", uid: str = "",
                         calendar_uri: str = "") -> str:
        cal = ICal()
        cal.add("prodid", "-//Nextcloud MCP//nextcloud-mcp//EN")
        cal.add("version", "2.0")
        todo = Todo()
        todo.add("summary", summary)
        if description:
            todo.add("description", description)
        if due_date:
            todo.add("due", _to_utc_datetime(due_date, "due_date"))
        if priority:
            todo.add("priority", priority)
        todo.add("status", status)
        if uid:
            todo.add("uid", uid)
        cal.add_component(todo)
        return cal.to_ical().decode("utf-8")

    def _parse_ics_todos(self, ics_data: str) -> list[dict[str, Any]]:
        cal = ICal.from_ical(ics_data)
        todos = []
        for component in cal.walk():
            if component.name == "VTODO":
                todo = {}
                for key in ("SUMMARY", "DESCRIPTION", "DUE", "PRIORITY",
                            "STATUS", "UID", "DTSTAMP", "RECURRENCE-ID"):
                    val = component.get(key)
                    if val:
                        if key in ICAL_DATETIME_KEYS:
                            iso = _ical_value_to_iso(val)
                            if iso:
                                todo[key.lower()] = iso
                        elif hasattr(val, "to_ical"):
                            todo[key.lower()] = val.to_ical().decode("utf-8")
                        else:
                            todo[key.lower()] = str(val)
                if "recurrence-id" in todo:
                    todo["recurrence_id"] = todo.pop("recurrence-id")
                todos.append(todo)
        return todos

    # =========================================================================
    # vCard Helpers
    # =========================================================================

    def _create_vcard(self, fn: str, email: str = "",
                      telephone: str = "", organization: str = "",
                      adr: str = "", uid: str = "") -> str:
        card = VCard()
        card.add("fn").value = fn
        name_parts = fn.split(" ", 1)
        family = name_parts[1] if len(name_parts) > 1 else ""
        given = name_parts[0]
        n = card.add("n")
        n.value = vobject.vcard.Name(family=family, given=given)
        if email:
            card.add("email").value = email
        if telephone:
            tel = card.add("tel")
            tel.value = telephone
            tel.type_param = "VOICE"
        if organization:
            card.add("org").value = [organization]
        if adr:
            card.add("adr").value = VCardAddress(street=adr)
        if uid:
            card.add("uid").value = uid
        return card.serialize()

    @staticmethod
    def _address_text(value: Any) -> str:
        """Serialize a vobject Address without leaking a Python repr."""
        if value is None:
            return ""
        if isinstance(value, str):
            return value
        parts = [
            getattr(value, "street", ""),
            getattr(value, "city", ""),
            getattr(value, "region", ""),
            getattr(value, "code", ""),
            getattr(value, "country", ""),
        ]
        return ", ".join(str(part) for part in parts if part)

    # =========================================================================
    # Domain: Users / Groups
    # =========================================================================

    async def get_users(self, api_key: str = None, search: str = "",
                        limit: int = 100, offset: int = 0,
                        include_all_fields: bool = False) -> Any:
        params = {"limit": limit, "offset": offset}
        if search:
            params["search"] = search
        try:
            # The details endpoint returns real user objects. The plain users
            # endpoint only returns ids, which is useless for list users.
            data = await self.get("/ocs/v2.php/cloud/users/details", api_key,
                                  params=params)
            if isinstance(data, dict) and "users" in data:
                users = data["users"]
                if isinstance(users, dict):
                    users = list(users.values())
                users = users[:limit] if limit and limit > 0 else users
                return self._filter_fields(users, "user", include_all_fields)
        except Exception:
            pass
        data = await self.get("/ocs/v2.php/cloud/users", api_key, params=params)
        if isinstance(data, dict) and "users" in data:
            users = data["users"]
            if isinstance(users, dict):
                users = list(users.values())
            if isinstance(users, list):
                users = [
                    {"id": item, "display-name": item} if isinstance(item, str) else item
                    for item in users
                ]
            users = users[:limit] if limit and limit > 0 else users
            return self._filter_fields(users, "user", include_all_fields)
        return self._filter_fields(data, "user", include_all_fields)

    async def get_user(self, user_id: str, api_key: str = None, 
                       include_all_fields: bool = False) -> Any:
        data = await self.get(f"/ocs/v2.php/cloud/users/{quote(user_id, safe='')}", api_key)
        return self._filter_fields(data, "user", include_all_fields)

    async def get_groups(self, api_key: str = None, limit: int = 100,
                         offset: int = 0, search: str = "",
                         include_all_fields: bool = False) -> Any:
        params = {"limit": limit, "offset": offset}
        if search:
            params["search"] = search
        try:
            # The details endpoint returns id/displayname/usercount objects.
            data = await self.get("/ocs/v2.php/cloud/groups/details", api_key,
                                  params=params)
            if isinstance(data, dict) and "groups" in data:
                groups = data["groups"]
                if isinstance(groups, list):
                    groups = groups[:limit] if limit and limit > 0 else groups
                    return self._filter_fields(groups, "group", include_all_fields)
        except Exception:
            pass
        data = await self.get("/ocs/v2.php/cloud/groups", api_key, params=params)
        if isinstance(data, dict) and "groups" in data:
            groups = data["groups"]
            if isinstance(groups, list):
                groups = [
                    {"id": item, "displayname": item} if isinstance(item, str) else item
                    for item in groups
                ]
            groups = groups[:limit] if limit and limit > 0 else groups
            return self._filter_fields(groups, "group", include_all_fields)
        return self._filter_fields(data, "group", include_all_fields)

    async def get_group_members(self, group_id: str, api_key: str = None,
                                limit: int = 100, offset: int = 0,
                                include_all_fields: bool = False) -> Any:
        params = {"limit": limit, "offset": offset}
        quoted = quote(group_id, safe='')
        try:
            data = await self.get(
                f"/ocs/v2.php/cloud/groups/{quoted}/users/details",
                api_key, params=params)
            if isinstance(data, dict) and "users" in data:
                members = data["users"]
                if isinstance(members, dict):
                    members = list(members.values())
                members = members[:limit] if limit and limit > 0 else members
                return self._filter_fields(members, "group_member", include_all_fields)
        except Exception:
            pass
        data = await self.get(f"/ocs/v2.php/cloud/groups/{quoted}/users",
                              api_key, params=params)
        if isinstance(data, dict) and "users" in data:
            members = data["users"]
            if isinstance(members, list):
                members = [
                    {"id": item, "display-name": item} if isinstance(item, str) else item
                    for item in members
                ]
            members = members[:limit] if limit and limit > 0 else members
            return self._filter_fields(members, "group_member", include_all_fields)
        return self._filter_fields(data, "group_member", include_all_fields)

    # =========================================================================
    # Domain: File Sharing
    # =========================================================================

    async def list_shares(self, api_key: str = None, shared_with_me: bool = False,
                          path: str = "", include_all_fields: bool = False) -> Any:
        params = {}
        if shared_with_me:
            params["shared_with_me"] = "true"
        if path:
            params["path"] = path
        data = await self.get("/ocs/v2.php/apps/files_sharing/api/v1/shares", api_key, params=params or None)
        return self._filter_fields(data, "share", include_all_fields)

    async def get_share(self, share_id: int, api_key: str = None, 
                        include_all_fields: bool = False) -> Any:
        data = await self.get(f"/ocs/v2.php/apps/files_sharing/api/v1/shares/{share_id}", api_key)
        return self._filter_fields(data, "share", include_all_fields)

    async def create_share(self, payload: dict[str, Any], api_key: str = None, include_all_fields: bool = False) -> Any:
        payload = self._normalize_share_expiry(payload)
        data = await self.post("/ocs/v2.php/apps/files_sharing/api/v1/shares", api_key, json=payload)
        return self._filter_fields(data, "share", include_all_fields)

    async def update_share(self, share_id: int, payload: dict[str, Any],
                           api_key: str = None, include_all_fields: bool = False) -> Any:
        payload = self._normalize_share_expiry(payload)
        data = await self.put(f"/ocs/v2.php/apps/files_sharing/api/v1/shares/{share_id}", api_key, json=payload)
        return self._filter_fields(data, "share", include_all_fields)

    @staticmethod
    def _normalize_share_expiry(payload: dict[str, Any]) -> dict[str, Any]:
        payload = dict(payload)
        if payload.get("expireDate"):
            payload["expireDate"] = _to_date_only(payload["expireDate"], "expire_date")
        return payload

    async def delete_share(self, share_id: int, api_key: str = None, include_all_fields: bool = False) -> Any:
        return await self.delete(f"/ocs/v2.php/apps/files_sharing/api/v1/shares/{share_id}", api_key)

    # =========================================================================
    # Domain: User Status
    # =========================================================================

    async def get_user_status(self, api_key: str = None, include_all_fields: bool = False) -> Any:
        try:
            data = await self.get("/ocs/v2.php/apps/user_status/api/v1/user_status", api_key)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 404:
                raise
            # Nextcloud returns 404 until the user has set a status once; expose
            # the implicit default status instead of an error.
            user = self.extract_username(api_key) if api_key else ""
            data = {
                "userId": user,
                "status": "online",
                "icon": "",
                "messageId": None,
                "message": None,
                "clearAt": None,
            }
        return self._filter_fields(data, "user_status", include_all_fields)

    async def set_status(self, status_type: str, api_key: str = None, include_all_fields: bool = False) -> Any:
        data = await self.put("/ocs/v2.php/apps/user_status/api/v1/user_status/status", api_key,
                            json={"statusType": status_type})
        return self._filter_fields(data, "user_status", include_all_fields)
    async def set_predefined_message(self, message_id: str, api_key: str = None,
                                     clear_at: str = "", include_all_fields: bool = False) -> Any:
        body = {"messageId": message_id}
        if clear_at:
            body["clearAt"] = _to_epoch(clear_at, "clear_at")
        data = await self.put("/ocs/v2.php/apps/user_status/api/v1/user_status/message/predefined", api_key, json=body)
        return self._filter_fields(data, "user_status", include_all_fields)

    async def set_custom_message(self, message: str, status_icon: str,
                                 api_key: str = None, clear_at: str = "",
                                 include_all_fields: bool = False) -> Any:
        body = {"message": message, "statusIcon": status_icon}
        if clear_at:
            body["clearAt"] = _to_epoch(clear_at, "clear_at")
        data = await self.put("/ocs/v2.php/apps/user_status/api/v1/user_status/message/custom", api_key, json=body)
        return self._filter_fields(data, "user_status", include_all_fields)

    async def clear_message(self, api_key: str = None, include_all_fields: bool = False) -> Any:
        data = await self.delete("/ocs/v2.php/apps/user_status/api/v1/user_status/message", api_key)
        return self._filter_fields(data, "user_status", include_all_fields)

    async def get_predefined_statuses(self, api_key: str = None, include_all_fields: bool = False) -> Any:
        data = await self.get("/ocs/v2.php/apps/user_status/api/v1/predefined_statuses", api_key)
        return self._filter_fields(data, "predefined_status", include_all_fields)

    async def get_user_statuses(self, api_key: str = None, limit: int = 100,
                                include_all_fields: bool = False) -> Any:
        params = {"limit": limit} if limit else None
        data = await self.get("/ocs/v2.php/apps/user_status/api/v1/statuses", api_key, params=params)
        return self._filter_fields(data, "user_status", include_all_fields)

    # =========================================================================
    # Domain: DAV Events / OOO
    # =========================================================================

    async def get_ooo(self, user_id: str, api_key: str = None,
                      include_all_fields: bool = False) -> Any:
        try:
            data = await self.get(f"/ocs/v2.php/apps/dav/api/v1/outOfOffice/{quote(user_id, safe='')}", api_key)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                return {"userId": user_id, "status": "not_set"}
            raise
        return self._filter_fields(data, "ooo", include_all_fields)

    async def set_ooo(self, user_id: str, payload: dict[str, Any],
                      api_key: str = None, include_all_fields: bool = False) -> Any:
        data = await self.post(f"/ocs/v2.php/apps/dav/api/v1/outOfOffice/{quote(user_id, safe='')}", api_key, json=payload)
        return self._filter_fields(data, "ooo", include_all_fields)

    async def clear_ooo(self, user_id: str, api_key: str = None, include_all_fields: bool = False) -> Any:
        try:
            return await self.delete(f"/ocs/v2.php/apps/dav/api/v1/outOfOffice/{quote(user_id, safe='')}", api_key)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                return {"userId": user_id, "status": "not_set"}
            raise

    async def get_upcoming_items(self, api_key: str = None,
                                 from_date: str = "", to_date: str = "",
                                 location: str = "", limit: int = 50,
                                 include_deck: bool = True,
                                 include_all_fields: bool = False) -> dict[str, Any]:
        """Aggregate upcoming events, CalDAV tasks, and Deck cards in one pass.

        Calendar events and tasks are read from every real calendar (inbox,
        outbox, trashbin, and Deck-generated calendars are skipped) with a
        server-side date range so recurring items are expanded. Deck cards come
        from the Deck API because due dates are not mirrored to CalDAV.
        """
        now = dt.datetime.now(dt.timezone.utc).replace(second=0, microsecond=0)
        start = _to_utc_datetime(from_date, "from_date") if from_date else now
        end = (_to_utc_datetime(to_date, "to_date") if to_date
               else start + dt.timedelta(days=30))
        if end <= start:
            raise ValueError("to_date must be later than from_date.")
        start_iso, end_iso = start.isoformat(), end.isoformat()

        def _as_utc(value: Any, field: str = "datetime") -> str:
            if not isinstance(value, str) or not value:
                return ""
            try:
                return _to_utc_datetime(value, field).isoformat()
            except Exception:
                return ""

        items: list[dict[str, Any]] = []
        warnings: list[str] = []

        try:
            calendars = await self.list_calendars(api_key, True)
        except Exception as exc:
            warnings.append(f"calendars: {exc}")
            calendars = []
        for cal in calendars if isinstance(calendars, list) else []:
            href = cal.get("href", "") or ""
            if "/remote.php/dav/calendars/" not in href:
                continue
            uri = href.split("/remote.php/dav/calendars/", 1)[1].rstrip("/")
            parts = uri.split("/")
            if len(parts) != 2 or not parts[1]:
                continue
            leaf = parts[1]
            if leaf in {"inbox", "outbox", "trashbin"} or leaf.startswith("app-generated--deck--"):
                continue
            cal_name = cal.get("displayname") or leaf

            events: Any = []
            todos: Any = []
            if location:
                try:
                    events = await self.list_events(uri, api_key, start_iso, end_iso, 0, True)
                except Exception as exc:
                    warnings.append(f"calendar {cal_name}: {exc}")
            else:
                event_result, todo_result = await asyncio.gather(
                    self.list_events(uri, api_key, start_iso, end_iso, 0, True),
                    self.list_todos_in_range(uri, start_iso, end_iso, api_key, True),
                    return_exceptions=True,
                )
                if isinstance(event_result, Exception):
                    warnings.append(f"calendar {cal_name}: {event_result}")
                else:
                    events = event_result
                if isinstance(todo_result, Exception):
                    # Some servers reject time-range VTODO queries; a plain
                    # listing plus client-side filtering is equivalent.
                    try:
                        todos = await self.list_todos(api_key, uri, True)
                    except Exception as fallback_exc:
                        warnings.append(f"tasks {cal_name}: {fallback_exc}")
                else:
                    todos = todo_result
            for ev in events:
                at = _as_utc(ev.get("dtstart", ""), "dtstart")
                if not at or not (start_iso <= at <= end_iso):
                    continue
                if location and location.lower() not in (ev.get("location") or "").lower():
                    continue
                item = {
                    "type": "calendar_event",
                    "title": ev.get("summary") or "",
                    "at": at,
                    "end": _as_utc(ev.get("dtend", ""), "dtend"),
                    "source": cal_name,
                    "location": ev.get("location") or "",
                    "status": ev.get("status") or "",
                    "id": ev.get("uid") or "",
                    "calendar_uri": uri,
                    "board_id": "",
                    "stack_id": "",
                    "card_id": "",
                }
                if include_all_fields:
                    item["description"] = ev.get("description") or ""
                items.append(item)

            if location:
                # A location filter is meaningful for events only; tasks and
                # Deck cards carry no location, so leave them out.
                continue

            for td in todos:
                due = _as_utc(td.get("due", ""), "due")
                if not due or not (start_iso <= due <= end_iso):
                    continue
                if (td.get("status") or "").upper() in {"COMPLETED", "CANCELLED"}:
                    continue
                item = {
                    "type": "task",
                    "title": td.get("summary") or "",
                    "at": due,
                    "end": "",
                    "source": cal_name,
                    "location": "",
                    "status": td.get("status") or "",
                    "id": td.get("uid") or "",
                    "calendar_uri": uri,
                    "board_id": "",
                    "stack_id": "",
                    "card_id": "",
                }
                if include_all_fields:
                    item["description"] = td.get("description") or ""
                items.append(item)

        if include_deck and not location:
            try:
                boards = await self.deck_list_boards(api_key, True)
            except Exception as exc:
                warnings.append(f"deck: {exc}")
                boards = []
            for board in boards if isinstance(boards, list) else []:
                if board.get("archived") or board.get("deletedAt"):
                    continue
                board_id = board.get("id")
                if board_id is None:
                    continue
                try:
                    stacks = await self.get(
                        f"/index.php/apps/deck/api/v1.0/boards/{board_id}/stacks",
                        api_key, is_ocs=False)
                except Exception as exc:
                    # Inaccessible/deleted boards are common leftovers and are
                    # not relevant to the agenda; only surface other failures.
                    status = getattr(getattr(exc, "response", None), "status_code", None)
                    if status not in (403, 404):
                        warnings.append(
                            f"deck board {board.get('title') or board_id}: {exc}")
                    continue
                for stack in stacks if isinstance(stacks, list) else []:
                    for card in stack.get("cards") or []:
                        if card.get("archived") or card.get("done"):
                            continue
                        due = _as_utc(
                            card.get("duedate") or card.get("startdate") or "",
                            "duedate")
                        if not due or not (start_iso <= due <= end_iso):
                            continue
                        item = {
                            "type": "deck_task",
                            "title": card.get("title") or "",
                            "at": due,
                            "end": "",
                            "source": " / ".join(
                                x for x in (board.get("title"), stack.get("title")) if x),
                            "location": "",
                            "status": "",
                            "id": card.get("id", ""),
                            "calendar_uri": "",
                            "board_id": board_id,
                            "stack_id": stack.get("id", ""),
                            "card_id": card.get("id", ""),
                        }
                        if include_all_fields:
                            item["description"] = card.get("description") or ""
                        items.append(item)

        items.sort(key=lambda item: (item.get("at") or "", item.get("type") or ""))
        total = len(items)
        if limit and limit > 0:
            items = items[:limit]
        result: dict[str, Any] = {
            "from": start_iso,
            "to": end_iso,
            "count": len(items),
            "total": total,
            "calendar_events": sum(1 for i in items if i["type"] == "calendar_event"),
            "tasks": sum(1 for i in items if i["type"] == "task"),
            "deck_tasks": sum(1 for i in items if i["type"] == "deck_task"),
            "items": items,
        }
        if warnings:
            result["warnings"] = warnings
        return result

    async def get_direct_download_url(self, file_id: int, api_key: str = None, include_all_fields: bool = False) -> Any:
        data = await self.post("/ocs/v2.php/apps/dav/api/v1/direct", api_key, json={"fileId": file_id})
        return self._filter_fields(data, "direct_download", include_all_fields)

    # =========================================================================
    # Domain: Folder Tree
    # =========================================================================

    async def get_folder_tree(self, api_key: str = None, depth: int = 3,
                              path: str = "", include_all_fields: bool = False) -> Any:
        params = {"depth": depth}
        if path:
            params["path"] = path
        data = await self.get("/ocs/v2.php/apps/files/api/v1/folder-tree", api_key, is_raw_json=True, params=params)
        if isinstance(data, dict) and "ocs" in data:
            data = data.get("ocs", {}).get("data", {})
        result = self._filter_fields(data, "folder_tree", include_all_fields)
        self._inject_paths(result)
        return result

    @staticmethod
    def _inject_paths(nodes, parent_path=""):
        if not isinstance(nodes, list):
            return
        for node in nodes:
            if isinstance(node, dict) and "basename" in node:
                node_path = parent_path + "/" + node["basename"]
                node["path"] = node_path
                NextcloudClient._inject_paths(node.get("children"), node_path)

    # =========================================================================
    # Domain: Collaboration Collections
    # =========================================================================

    async def list_collection(self, collection_id: str, api_key: str = None, 
                              include_all_fields: bool = False) -> Any:
        data = await self.get(f"/ocs/v2.php/collaboration/resources/collections/{quote(str(collection_id), safe='')}", api_key)
        return self._filter_fields(data, "collection", include_all_fields)

    async def search_collections(self, search_query: str, api_key: str = None,
                                 limit: int = 50, include_all_fields: bool = False) -> Any:
        if not search_query:
            # The API requires a non-empty filter; an empty search is a
            # legitimate "nothing requested" case, not an error.
            return []
        data = await self.get(f"/ocs/v2.php/collaboration/resources/collections/search/{quote(search_query, safe='')}", api_key)
        return self._filter_fields(data, "collection", include_all_fields)

    async def get_collections_by_resource(self, resource_type: str, resource_id: str,
                                         api_key: str = None, include_all_fields: bool = False) -> Any:
        try:
            data = await self.get(f"/ocs/v2.php/collaboration/resources/{quote(resource_type, safe='')}/{quote(str(resource_id), safe='')}", api_key)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                return []
            raise
        return self._filter_fields(data, "collection", include_all_fields)

    async def create_collection_on_resource(self, resource_type: str, resource_id: str,
                                            name: str, api_key: str = None, include_all_fields: bool = False) -> Any:
        data = await self.post(f"/ocs/v2.php/collaboration/resources/{quote(resource_type, safe='')}/{quote(str(resource_id), safe='')}",
                              api_key, json={"name": name})
        return self._filter_fields(data, "collection", include_all_fields)

    # =========================================================================
    # Domain: Files Reminders
    # =========================================================================

    async def get_file_reminder(self, file_id: int, api_key: str = None, 
                               include_all_fields: bool = False) -> Any:
        data = await self.get(f"/ocs/v2.php/apps/files_reminders/api/v1/{file_id}", api_key)
        return self._filter_fields(data, "file_reminder", include_all_fields)

    async def set_file_reminder(self, file_id: int, due_date: str, api_key: str = None, include_all_fields: bool = False) -> Any:
        data = await self.put(
            f"/ocs/v2.php/apps/files_reminders/api/v1/{file_id}",
            api_key,
            json={"dueDate": _to_utc_iso(due_date, "due_date")},
        )
        return self._filter_fields(data, "file_reminder", include_all_fields)

    async def delete_file_reminder(self, file_id: int, api_key: str = None, include_all_fields: bool = False) -> Any:
        return await self.delete(f"/ocs/v2.php/apps/files_reminders/api/v1/{file_id}", api_key)

    # =========================================================================
    # Domain: Search
    # =========================================================================

    async def get_search_providers(self, api_key: str = None, include_all_fields: bool = False) -> Any:
        data = await self.get("/ocs/v2.php/search/providers", api_key)
        if isinstance(data, dict) and "providers" in data:
            return self._filter_fields(data["providers"], "search_provider", include_all_fields)
        return self._filter_fields(data, "search_provider", include_all_fields)

    async def search(self, provider_id: str, term: str, api_key: str = None, 
                    limit: int = 50, cursor: str = "",
                    include_all_fields: bool = False) -> Any:
        params = {"term": term, "limit": limit}
        if cursor:
            params["cursor"] = cursor
        data = await self.get(f"/ocs/v2.php/search/providers/{quote(provider_id, safe='')}/search", api_key, params=params)
        entries = data.get("entries", []) if isinstance(data, dict) else data
        return self._filter_fields(entries, "search_result", include_all_fields)

    # =========================================================================
    # Domain: Capabilities
    # =========================================================================

    async def get_capabilities(self, api_key: str = None, include_all_fields: bool = False) -> Any:
        data = await self.get("/ocs/v2.php/cloud/capabilities", api_key)
        if isinstance(data, dict) and "capabilities" in data:
            return self._filter_fields(data["capabilities"], "capabilities", include_all_fields)
        if isinstance(data, dict) and "capability" in data:
            return self._filter_fields(data["capability"], "capabilities", include_all_fields)
        return self._filter_fields(data, "capabilities", include_all_fields)

    # =========================================================================
    # Domain: WebDAV File Management
    # =========================================================================

    async def webdav_get_user(self, api_key: str = None) -> str:
        data = await self.get_user("", api_key)
        if isinstance(data, dict):
            return data.get("id", "")
        return ""

    async def webdav_list_directory(self, path: str, api_key: str = None, 
                                    depth: int = 1, include_all_fields: bool = False) -> Any:
        props = ["d:displayname", "d:getcontenttype", "d:getcontentlength",
                 "d:getlastmodified", "d:resourcetype", "d:getetag",
                 "oc:fileid"]
        body = self._propfind_xml(props)
        results = await self._dav_request("PROPFIND", path, api_key, body=body,
                                          extra_headers={"Depth": str(depth)})
        return self._filter_fields(results, "file", include_all_fields)

    async def webdav_read_file(self, path: str, api_key: str = None,
                               max_chars: int = 50_000,
                               start_page: int | None = None,
                               end_page: int | None = None) -> Any:
        data, content_type = await self._dav_get_bytes(path, api_key)
        return extract_content(
            data, content_type, path,
            max_chars=max_chars, start_page=start_page, end_page=end_page,
        )

    async def webdav_write_file(self, path: str, content: str, api_key: str = None, include_all_fields: bool = False) -> Any:
        data = await self._dav_put(path, content, api_key, content_type="application/octet-stream")
        return self._filter_fields(data, "file", include_all_fields)
    async def webdav_create_directory(self, path: str, api_key: str = None, include_all_fields: bool = False) -> Any:
        data = await self._dav_mkcol(path, api_key)
        return self._filter_fields(data, "file", include_all_fields)
    async def webdav_delete_resource(self, path: str, api_key: str = None, include_all_fields: bool = False) -> Any:
        return await self._dav_delete(path, api_key)

    async def webdav_move_resource(self, source: str, destination: str,
                                   api_key: str = None, include_all_fields: bool = False) -> Any:
        data = await self._dav_move(source, destination, api_key)
        return self._filter_fields(data, "file", include_all_fields)

    async def webdav_copy_resource(self, source: str, destination: str,
                                   api_key: str = None, include_all_fields: bool = False) -> Any:
        data = await self._dav_copy(source, destination, api_key)
        return self._filter_fields(data, "file", include_all_fields)

    async def webdav_touch_file(self, path: str, api_key: str = None) -> None:
        try:
            content, content_type = await self._dav_get_bytes(path, api_key)
            await self._dav_put(
                path, content, api_key,
                content_type=content_type or "application/octet-stream",
            )
        except Exception:
            pass

    async def webdav_search_files(self, query: str, api_key: str = None, 
                                  limit: int = 50, mime_type: str = "",
                                  include_all_fields: bool = False) -> Any:
        params = {"term": query, "limit": limit}
        if mime_type:
            params["mime"] = mime_type
        data = await self.get("/ocs/v2.php/search/providers/files/search", api_key, params=params)
        entries = data.get("entries", []) if isinstance(data, dict) else data
        return self._filter_fields(entries, "search_result", include_all_fields)

    async def webdav_list_favorites(self, api_key: str = None, limit: int = 50,
                                    include_all_fields: bool = False) -> Any:
        username = self.extract_username(api_key or "")
        if not username:
            username = await self.webdav_get_user(api_key)
        props = ["d:displayname", "d:getcontenttype", "d:getcontentlength",
                 "d:getlastmodified", "d:resourcetype", "oc:fileid"]
        prop_xml = "\n".join(f"        <{prop}/>" for prop in props)
        body = f"""<?xml version="1.0" encoding="utf-8"?>
<oc:filter-files xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns">
  <d:prop>
{prop_xml}
  </d:prop>
  <oc:filter-rules>
    <oc:favorite>1</oc:favorite>
  </oc:filter-rules>
</oc:filter-files>"""
        results = await self._dav_request(
            "REPORT",
            f"/remote.php/dav/files/{quote(username, safe='')}/",
            api_key, body=body, extra_headers={"Depth": "1"},
        )
        base = f"/remote.php/dav/files/{username}".rstrip("/")
        results = [
            item for item in results
            if (item.get("href", "") or "").rstrip("/") != base
        ]
        parsed = self._filter_fields(results, "file", include_all_fields)
        return parsed[:limit] if limit and limit > 0 else parsed

    # =========================================================================
    # Domain: Notifications
    # =========================================================================

    async def list_notifications(self, api_key: str = None, include_all_fields: bool = False) -> Any:
        data = await self.get("/ocs/v2.php/apps/notifications/api/v2/notifications", api_key)
        return self._filter_fields(data, "notification", include_all_fields)

    async def get_notification(self, notification_id: int, api_key: str = None, 
                              include_all_fields: bool = False) -> Any:
        data = await self.get(f"/ocs/v2.php/apps/notifications/api/v2/notifications/{notification_id}", api_key)
        return self._filter_fields(data, "notification", include_all_fields)

    async def delete_notification(self, notification_id: int, api_key: str = None, include_all_fields: bool = False) -> Any:
        return await self.delete(f"/ocs/v2.php/apps/notifications/api/v2/notifications/{notification_id}", api_key)

    async def delete_all_notifications(self, api_key: str = None, include_all_fields: bool = False) -> Any:
        return await self.delete("/ocs/v2.php/apps/notifications/api/v2/notifications", api_key)

    async def create_notification(self, user_id: str, subject: str, message: str = "", api_key: str = None, include_all_fields: bool = False) -> Any:
        data = await self.post(f"/ocs/v2.php/apps/notifications/api/v3/admin_notifications/{user_id}", api_key, params={"subject": subject, "message": message})
        return self._filter_fields(data, "notification", include_all_fields)

    # =========================================================================
    # Domain: Activity
    # =========================================================================

    async def get_activity(self, api_key: str = None, limit: int = 50,
                           sort: str = "", object_type: str = "",
                           object_id: int = 0, include_all_fields: bool = False) -> Any:
        params = {"limit": limit}
        if sort:
            params["sort"] = sort
        if object_type:
            params["object_type"] = object_type
        if object_id:
            params["object_id"] = object_id
        data = await self.get("/ocs/v2.php/apps/activity/api/v2/activity", api_key, params=params)
        return self._filter_fields(data, "activity", include_all_fields)

    async def get_activity_filters(self, api_key: str = None, include_all_fields: bool = False) -> Any:
        data = await self.get("/ocs/v2.php/apps/activity/api/v2/activity/filters", api_key)
        return self._filter_fields(data, "activity_filter", include_all_fields)

    async def get_activity_filter(self, filter_name: str, api_key: str = None, 
                                  limit: int = 50, include_all_fields: bool = False) -> Any:
        params = {"limit": limit}
        data = await self.get(f"/ocs/v2.php/apps/activity/api/v2/activity/{quote(filter_name, safe='')}", api_key, params=params)
        return self._filter_fields(data, "activity", include_all_fields)

    # =========================================================================
    # Domain: Calendar (CalDAV)
    # =========================================================================

    async def list_calendars(self, api_key: str = None, include_all_fields: bool = False) -> Any:
        username = self.extract_username(api_key) if api_key else ""
        props = ["d:displayname", "d:resourcetype", "cs:getctag",
                 "c:supported-calendar-component-set", "d:getetag"]
        body = self._propfind_xml(props)
        results = await self._dav_request("PROPFIND", f"/remote.php/dav/calendars/{username}/", api_key, body=body,
                                          extra_headers={"Depth": "1"})
        if isinstance(results, list):
            results = [r for r in results if "deleted-calendar" not in (r.get("resourcetype") or [])]
        return self._filter_fields(results, "calendar", include_all_fields)

    async def create_calendar(self, display_name: str, color: str = "",
                              api_key: str = None, include_all_fields: bool = False) -> Any:
        username = self.extract_username(api_key) if api_key else ""
        if not username:
            raise ValueError("Could not extract username from api_key")
        calendar_uri = display_name.lower().replace(" ", "_").replace("/", "_")
        path = f"/remote.php/dav/calendars/{quote(username, safe='')}/{quote(calendar_uri, safe='')}/"
        color_prop = ""
        if color:
            color_hex = color if color.startswith("#") else f"#{color}"
            color_prop = f'<apple:calendar-color>{color_hex}</apple:calendar-color>'
        body = f"""<?xml version="1.0" encoding="utf-8"?>
<d:mkcol xmlns:d="DAV:" xmlns:cal="urn:ietf:params:xml:ns:caldav" xmlns:apple="http://apple.com/ns/ical/">
  <d:set>
    <d:prop>
      <d:resourcetype>
        <d:collection/>
        <cal:calendar/>
      </d:resourcetype>
      <d:displayname>{display_name}</d:displayname>
      {color_prop}
    </d:prop>
  </d:set>
</d:mkcol>"""
        await self._dav_mkcol(path, api_key, body=body)
        data = {"calendar_uri": f"{username}/{calendar_uri}", "display_name": display_name, "status": "created"}
        return self._filter_fields(data, "calendar", include_all_fields)

    async def get_calendar(self, calendar_uri: str, api_key: str = None, 
                           include_all_fields: bool = False) -> Any:
        calendar_uri = _strip_dav_prefix(calendar_uri, "calendars")
        props = ["d:displayname", "d:resourcetype", "cs:getctag",
                 "c:supported-calendar-component-set", "d:getetag"]
        body = self._propfind_xml(props)
        results = await self._dav_request("PROPFIND",
            f"/remote.php/dav/calendars/{calendar_uri}/", api_key, body=body,
            extra_headers={"Depth": "0"})
        if isinstance(results, list) and results:
            rt = results[0].get("resourcetype", [])
            if "deleted-calendar" in rt:
                return {"error": "Calendar has been deleted", "status": "deleted"}
            return self._filter_fields(results[0], "calendar", include_all_fields)
        return {}

    async def update_calendar(self, calendar_uri: str, display_name: str,
                              color: str = None, api_key: str = None, include_all_fields: bool = False) -> Any:
        calendar_uri = _strip_dav_prefix(calendar_uri, "calendars")
        path = f"/remote.php/dav/calendars/{calendar_uri}/"
        color_prop = ""
        if color:
            color_hex = color if color.startswith("#") else f"#{color}"
            color_prop = f'<apple:calendar-color xmlns:apple="http://apple.com/ns/ical/">{color_hex}</apple:calendar-color>'
        prop_xml = f"""<?xml version="1.0" encoding="utf-8"?>
<d:propertyupdate xmlns:d="DAV:">
  <d:set>
    <d:prop>
      <d:displayname>{display_name}</d:displayname>
      {color_prop}
    </d:prop>
  </d:set>
</d:propertyupdate>"""
        data = await self._dav_request("PROPPATCH", path, api_key, body=prop_xml)
        updated = await self.get_calendar(calendar_uri, api_key, include_all_fields)
        if isinstance(updated, dict) and updated:
            updated["status"] = "updated"
            return updated
        result = self._filter_fields(data, "calendar", include_all_fields)
        if isinstance(result, list):
            result = {"status": "updated", "result": result}
        return result

    async def delete_calendar(self, calendar_uri: str, api_key: str = None, include_all_fields: bool = False) -> Any:
        calendar_uri = _strip_dav_prefix(calendar_uri, "calendars")
        return await self._dav_delete(f"/remote.php/dav/calendars/{calendar_uri}/", api_key)

    async def _find_caldav_href_by_uid(self, calendar_uri: str, uid: str,
                                        comp_filter: str = "VEVENT",
                                        api_key: str = None) -> str | None:
        calendar_uri = _strip_dav_prefix(calendar_uri, "calendars")
        body = f'''<?xml version="1.0" encoding="utf-8"?>
<c:calendar-query xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">
  <d:prop>
    <d:getetag/>
    <d:resourcetype/>
  </d:prop>
  <c:filter>
    <c:comp-filter name="VCALENDAR">
      <c:comp-filter name="{comp_filter}">
        <c:prop-filter name="UID">
          <c:text-match collation="i;octet">{uid}</c:text-match>
        </c:prop-filter>
      </c:comp-filter>
    </c:comp-filter>
  </c:filter>
</c:calendar-query>'''
        results = await self._dav_request("REPORT",
            f"/remote.php/dav/calendars/{calendar_uri}/", api_key, body=body,
            extra_headers={"Depth": "1"})
        if results:
            return results[0].get("href", "").rstrip("/")
        return None

    async def list_events(self, calendar_uri: str, api_key: str = None, 
                          from_date: str = "", to_date: str = "",
                          limit: int = 50, include_all_fields: bool = False) -> Any:
        calendar_uri = _strip_dav_prefix(calendar_uri, "calendars")
        filters = {}
        if from_date:
            filters["start"] = _to_dav_datetime(from_date)
        if to_date:
            filters["end"] = _to_dav_datetime(to_date)
        body = self._calendar_query_xml(filters if filters else None, "VEVENT")
        path = f"/remote.php/dav/calendars/{calendar_uri}/"
        try:
            results = await self._dav_request(
                "REPORT", path, api_key, body=body,
                extra_headers={"Depth": "1"})
        except Exception:
            if not filters:
                raise
            # Very old DAV backends do not implement <c:expand>; retry the
            # plain query so listings still work (without recurrence expansion).
            body = self._calendar_query_xml(filters, "VEVENT", expand=False)
            results = await self._dav_request(
                "REPORT", path, api_key, body=body,
                extra_headers={"Depth": "1"})
        parsed = []
        for r in results:
            cal_data = r.get("calendar-data", "")
            if cal_data:
                events = self._parse_ics_events(cal_data)
                parsed.extend(events)
        return self._filter_fields(parsed[:limit] if limit else parsed, "event", include_all_fields)

    async def get_event(self, calendar_uri: str, event_uid: str,
                        api_key: str = None, include_all_fields: bool = False) -> Any:
        calendar_uri = _strip_dav_prefix(calendar_uri, "calendars")
        path = f"/remote.php/dav/calendars/{calendar_uri}/{event_uid}.ics"
        try:
            ics = await self._dav_get(path, api_key)
        except Exception:
            href = await self._find_caldav_href_by_uid(calendar_uri, event_uid, "VEVENT", api_key)
            if not href:
                raise
            path = href
            ics = await self._dav_get(path, api_key)
        events = self._parse_ics_events(ics)
        return self._filter_fields(events[0] if events else {}, "event", include_all_fields)

    async def create_event(self, calendar_uri: str, summary: str,
                           dtstart: str, dtend: str, description: str = "",
                           location: str = "", rrule: str = "",
                           api_key: str = None, uid: str = "",
                           attendees: str = "", include_all_fields: bool = False) -> Any:
        calendar_uri = _strip_dav_prefix(calendar_uri, "calendars")
        resolved = await self._resolve_attendees(attendees, api_key)
        organizer = await self._get_organizer(api_key) if resolved else None
        euid = uid or uuid.uuid4().hex
        ics = self._create_ics_event(summary, dtstart, dtend, description,
                                      location, rrule, euid,
                                      attendees=resolved, organizer=organizer)
        result = await self._dav_put(
            f"/remote.php/dav/calendars/{calendar_uri}/{euid}.ics",
            ics, api_key)
        result["event_uid"] = euid
        return self._filter_fields(result, "event", include_all_fields)

    async def update_event(self, calendar_uri: str, event_uid: str,
                           summary: str = None, dtstart: str = None,
                           dtend: str = None, description: str = None,
                           location: str = None, api_key: str = None,
                           attendees: str = "", include_all_fields: bool = False) -> Any:
        calendar_uri = _strip_dav_prefix(calendar_uri, "calendars")
        path = f"/remote.php/dav/calendars/{calendar_uri}/{event_uid}.ics"
        try:
            ics = await self._dav_get(path, api_key)
        except Exception:
            href = await self._find_caldav_href_by_uid(calendar_uri, event_uid, "VEVENT", api_key)
            if not href:
                raise
            path = href
            ics = await self._dav_get(path, api_key)

        # Patch the existing component in place so properties we don't expose
        # as update parameters (RRULE, VTIMEZONE/TZID, SEQUENCE, VALARMs, ...)
        # are preserved instead of being dropped by a full rebuild.
        cal = ICal.from_ical(ics)
        component = next((c for c in cal.walk() if c.name == "VEVENT"), None)
        if component is None:
            raise ValueError(f"No VEVENT found for event {event_uid}")

        if summary is not None:
            component["SUMMARY"] = summary
        if dtstart:
            component.pop("DTSTART", None)
            component.add("dtstart", _to_utc_datetime(dtstart))
        if dtend:
            component.pop("DTEND", None)
            component.add("dtend", _to_utc_datetime(dtend))
        if description is not None:
            if description:
                component["DESCRIPTION"] = description
            else:
                component.pop("DESCRIPTION", None)
        if location is not None:
            if location:
                component["LOCATION"] = location
            else:
                component.pop("LOCATION", None)

        if attendees:
            resolved = await self._resolve_attendees(attendees, api_key)
            existing = component.get("ATTENDEE", [])
            if not isinstance(existing, list):
                existing = [existing]
            existing_by_email = {
                str(att).replace("mailto:", "").strip().lower(): att
                for att in existing
            }
            component.pop("ATTENDEE", None)
            for att in resolved:
                email = att["email"].strip().lower()
                # Reuse the original property so PARTSTAT/ROLE/RSVP/CN survive.
                prop = existing_by_email.get(email)
                if prop is not None:
                    component.add("attendee", prop)
                else:
                    component.add("attendee", self._build_attendee_address(att))

        if component.get("ATTENDEE"):
            organizer = await self._get_organizer(api_key)
            if organizer:
                component.pop("ORGANIZER", None)
                component.add("organizer", self._build_organizer_address(organizer))

        new_ics = cal.to_ical().decode("utf-8")
        data = await self._dav_put(path, new_ics, api_key)
        return self._filter_fields(data, "event", include_all_fields)

    async def delete_event(self, calendar_uri: str, event_uid: str,
                           api_key: str = None, include_all_fields: bool = False) -> Any:
        calendar_uri = _strip_dav_prefix(calendar_uri, "calendars")
        base_path = f"/remote.php/dav/calendars/{calendar_uri}/{event_uid}"
        try:
            await self._dav_delete(f"{base_path}-deleted.ics", api_key)
        except Exception:
            pass
        try:
            return await self._dav_delete(f"{base_path}.ics", api_key)
        except Exception:
            href = await self._find_caldav_href_by_uid(calendar_uri, event_uid, "VEVENT", api_key)
            if href:
                return await self._dav_delete(href, api_key)
            try:
                return await self._dav_delete(f"{base_path}-deleted.ics", api_key)
            except Exception:
                raise

    async def _get_organizer(self, api_key: str = None) -> Optional[dict]:
        """Build the ORGANIZER for the authenticated user (the token owner).

        Returns None when the token doesn't identify a user so callers never
        emit an invalid ``mailto:@localhost`` organizer.
        """
        username = self.extract_username(api_key) if api_key else ""
        if not username:
            return None
        common_name = username
        email = f"{username}@localhost"
        try:
            user_info = await self.get_user(username, api_key)
            if isinstance(user_info, dict):
                common_name = user_info.get("display-name") or username
                email = user_info.get("email") or email
        except Exception:
            pass
        return {"cn": common_name, "email": email}

    async def _resolve_attendees(self, attendees_str: str,
                                 api_key: str = None) -> list[dict]:
        if not attendees_str:
            return []
        emails = [e.strip() for e in attendees_str.split(",") if e.strip()]
        if not emails:
            return []
        addressbooks = await self.list_addressbooks(api_key)
        email_to_cn = {}
        for ab in addressbooks:
            href = ab.get("href", "")
            if not href:
                continue
            rt = ab.get("resourcetype", [])
            if "addressbook" not in rt:
                continue
            ab_uri = _strip_dav_prefix(href, "addressbooks").rstrip("/")
            if not ab_uri:
                continue
            try:
                contacts = await self.list_contacts(ab_uri, api_key, limit=0)
                for contact in contacts:
                    contact_email = contact.get("email", "").strip().lower()
                    if contact_email:
                        email_to_cn[contact_email] = contact.get("fn", "")
            except Exception:
                continue
        result = []
        for email in emails:
            cn = email_to_cn.get(email.strip().lower(), "")
            result.append({"email": email.strip(), "cn": cn})
        return result

    def _parse_attendees_from_ics(self, ics_data: str) -> list[dict]:
        unfolded = ics_data.replace("\r\n ", "").replace("\n ", "")
        att_list = []
        for line in unfolded.splitlines():
            if line.startswith("ATTENDEE"):
                params_str = ""
                email = ""
                colon_idx = line.find(":")
                if colon_idx > 0:
                    params_str = line[8:colon_idx]
                    email = line[colon_idx + 1:].replace("mailto:", "")
                cn = ""
                cn_m = re.search(r'CN=([^;"]+|"[^"]+")', params_str)
                if cn_m:
                    cn = cn_m.group(1).strip('"')
                partstat = ""
                ps_m = re.search(r'PARTSTAT=([^;]+)', params_str)
                if ps_m:
                    partstat = ps_m.group(1)
                role = ""
                r_m = re.search(r'ROLE=([^;]+)', params_str)
                if r_m:
                    role = r_m.group(1)
                att_list.append({
                    "email": email,
                    "cn": cn,
                    "partstat": partstat,
                    "role": role,
                })
        return att_list

    async def create_meeting(self, summary: str, dtstart: str, dtend: str,
                             attendees: str, description: str = "",
                             location: str = "", calendar_uri: str = "",
                             api_key: str = None, include_all_fields: bool = False) -> Any:
        calendar_uri = _strip_dav_prefix(calendar_uri, "calendars")
        cal = ICal()
        cal.add("prodid", "-//Nextcloud MCP//nextcloud-mcp//EN")
        cal.add("version", "2.0")
        event = Event()
        event.add("summary", summary)
        event.add("dtstart", _to_utc_datetime(dtstart))
        event.add("dtend", _to_utc_datetime(dtend))
        event.add("status", "CONFIRMED")
        if description:
            event.add("description", description)
        if location:
            event.add("location", location)
        resolved = await self._resolve_attendees(attendees, api_key)
        organizer = await self._get_organizer(api_key) if resolved else None
        if organizer:
            event["organizer"] = self._build_organizer_address(organizer)
        for att in resolved:
            event.add("attendee", self._build_attendee_address(att))
        euid = uuid.uuid4().hex
        event.add("uid", euid)
        cal.add_component(event)
        ics = cal.to_ical().decode("utf-8")
        if not calendar_uri:
            cals = await self.list_calendars(api_key)
            if cals:
                for cal in cals:
                    rt = cal.get("resourcetype", [])
                    if "calendar" in rt:
                        href = cal.get("href", "")
                        dn = cal.get("displayname", "")
                        if "/personal/" in href or dn.lower() == "personal":
                            cal_uri = _strip_dav_prefix(href, "calendars") or dn
                            calendar_uri = cal_uri
                            break
                if not calendar_uri:
                    for cal in cals:
                        rt = cal.get("resourcetype", [])
                        if "calendar" in rt:
                            href = cal.get("href", "")
                            cal_uri = _strip_dav_prefix(href, "calendars") or cal.get("displayname", "personal")
                            calendar_uri = cal_uri
                            break
                if not calendar_uri:
                    calendar_uri = "personal"
            else:
                calendar_uri = "personal"
        result = await self._dav_put(
            f"/remote.php/dav/calendars/{calendar_uri}/{euid}.ics",
            ics, api_key)
        result["event_uid"] = euid
        return self._filter_fields(result, "event", include_all_fields)

    async def find_availability(self, calendar_uris: str, from_date: str,
                                to_date: str,
                                api_key: str = None, include_all_fields: bool = False) -> Any:
        start = _to_dav_datetime(from_date)
        end = _to_dav_datetime(to_date)
        body = self._freebusy_query_xml(start, end)
        calendars = calendar_uris.split(",")
        results = {}
        for cal_uri in calendars:
            cal_uri = _strip_dav_prefix(cal_uri.strip(), "calendars")
            if cal_uri:
                try:
                    res = await self._dav_request("REPORT",
                        f"/remote.php/dav/calendars/{cal_uri}/", api_key, body=body,
                        extra_headers={"Depth": "0"})
                    results[cal_uri] = res
                except Exception as e:
                    results[cal_uri] = {"error": str(e)}
        return self._filter_fields(results, "freebusy", include_all_fields)

    # =========================================================================
    # Domain: Todos (CalDAV VTODO)
    # =========================================================================

    async def _get_todo_calendar_uri(self, api_key: str = None) -> str:
        cals = await self.list_calendars(api_key)
        for c in cals:
            rt = c.get("resourcetype", [])
            if "calendar" in rt:
                href = c.get("href", "")
                if href:
                    parts = href.rstrip("/").split("/")
                    return parts[-1] if parts else "personal"
        return "personal"

    async def list_todos(self, api_key: str = None, calendar_uri: str = "",
                         include_all_fields: bool = False) -> Any:
        calendar_uri = _strip_dav_prefix(calendar_uri, "calendars")
        cal_uri = calendar_uri or await self._get_todo_calendar_uri(api_key)
        body = self._calendar_query_xml(comp_filter="VTODO")
        results = await self._dav_request("REPORT",
            f"/remote.php/dav/calendars/{cal_uri}/", api_key, body=body,
            extra_headers={"Depth": "1"})
        parsed = []
        for r in results:
            cal_data = r.get("calendar-data", "")
            if cal_data:
                todos = self._parse_ics_todos(cal_data)
                parsed.extend(todos)
        return self._filter_fields(parsed, "todo", include_all_fields)

    async def list_todos_in_range(self, calendar_uri: str, from_date: str,
                                  to_date: str, api_key: str = None,
                                  include_all_fields: bool = False) -> Any:
        """List VTODOs whose DTSTART/DUE falls inside a date range."""
        calendar_uri = _strip_dav_prefix(calendar_uri, "calendars")
        filters = {
            "start": _to_dav_datetime(from_date, "from_date"),
            "end": _to_dav_datetime(to_date, "to_date"),
        }
        body = self._calendar_query_xml(filters, "VTODO")
        results = await self._dav_request("REPORT",
            f"/remote.php/dav/calendars/{calendar_uri}/", api_key, body=body,
            extra_headers={"Depth": "1"})
        parsed = []
        for r in results:
            cal_data = r.get("calendar-data", "")
            if cal_data:
                parsed.extend(self._parse_ics_todos(cal_data))
        return self._filter_fields(parsed, "todo", include_all_fields)

    async def get_todo(self, todo_uid: str, calendar_uri: str,
                       api_key: str = None, include_all_fields: bool = False) -> Any:
        calendar_uri = _strip_dav_prefix(calendar_uri, "calendars")
        path = f"/remote.php/dav/calendars/{calendar_uri}/{todo_uid}.ics"
        try:
            ics = await self._dav_get(path, api_key)
        except Exception:
            href = await self._find_caldav_href_by_uid(calendar_uri, todo_uid, "VTODO", api_key)
            if not href:
                raise
            path = href
            ics = await self._dav_get(path, api_key)
        todos = self._parse_ics_todos(ics)
        return self._filter_fields(todos[0] if todos else {}, "todo", include_all_fields)

    async def create_todo(self, summary: str, description: str = "",
                          due_date: str = "", priority: int = 0,
                          status: str = "NEEDS-ACTION",
                          calendar_uri: str = "", api_key: str = None, include_all_fields: bool = False) -> Any:
        calendar_uri = _strip_dav_prefix(calendar_uri, "calendars")
        cal_uri = calendar_uri or await self._get_todo_calendar_uri(api_key)
        euid = uuid.uuid4().hex
        ics = self._create_ics_todo(summary, description, due_date, priority, status, euid)
        result = await self._dav_put(
            f"/remote.php/dav/calendars/{cal_uri}/{euid}.ics", ics, api_key)
        result["todo_uid"] = euid
        return self._filter_fields(result, "todo", include_all_fields)

    async def update_todo(self, todo_uid: str, calendar_uri: str,
                          summary: str = None, description: str = None,
                          priority: int = None, due_date: str = None,
                          status: str = None, api_key: str = None, include_all_fields: bool = False) -> Any:
        calendar_uri = _strip_dav_prefix(calendar_uri, "calendars")
        path = f"/remote.php/dav/calendars/{calendar_uri}/{todo_uid}.ics"
        try:
            ics = await self._dav_get(path, api_key)
            existing = self._parse_ics_todos(ics)
        except Exception:
            href = await self._find_caldav_href_by_uid(calendar_uri, todo_uid, "VTODO", api_key)
            if href:
                path = href
                ics = await self._dav_get(path, api_key)
                existing = self._parse_ics_todos(ics)
            else:
                existing = []
        current = existing[0] if existing else {}
        final_summary = summary or current.get("summary", "")
        final_desc = description if description is not None else current.get("description", "")
        final_due = current.get("due", "") if due_date is None else due_date
        final_priority = priority if priority is not None else int(current.get("priority", 0))
        final_status = status or current.get("status", "NEEDS-ACTION")
        new_ics = self._create_ics_todo(final_summary, final_desc, final_due,
                                        final_priority, final_status, todo_uid)
        data = await self._dav_put(path, new_ics, api_key)
        return self._filter_fields(data, "todo", include_all_fields)

    async def delete_todo(self, todo_uid: str, calendar_uri: str,
                          api_key: str = None, include_all_fields: bool = False) -> Any:
        calendar_uri = _strip_dav_prefix(calendar_uri, "calendars")
        path = f"/remote.php/dav/calendars/{calendar_uri}/{todo_uid}.ics"
        try:
            return await self._dav_delete(path, api_key)
        except Exception:
            href = await self._find_caldav_href_by_uid(calendar_uri, todo_uid, "VTODO", api_key)
            if href:
                return await self._dav_delete(href, api_key)
            raise

    async def search_todos(self, query: str, api_key: str = None, 
                           calendar_uri: str = "", limit: int = 50,
                           include_all_fields: bool = False) -> Any:
        calendar_uri = _strip_dav_prefix(calendar_uri, "calendars")
        cal_uri = calendar_uri or await self._get_todo_calendar_uri(api_key)
        body = self._calendar_query_xml(comp_filter="VTODO")
        results = await self._dav_request("REPORT",
            f"/remote.php/dav/calendars/{cal_uri}/", api_key, body=body,
            extra_headers={"Depth": "1"})
        parsed = []
        query_lower = query.lower()
        for r in results:
            cal_data = r.get("calendar-data", "")
            if cal_data:
                todos = self._parse_ics_todos(cal_data)
                for t in todos:
                    if query_lower in t.get("summary", "").lower() or \
                       query_lower in t.get("description", "").lower():
                        parsed.append(t)
        return self._filter_fields(parsed[:limit] if limit else parsed, "todo", include_all_fields)

    # =========================================================================
    # Domain: Contacts (CardDAV)
    # =========================================================================

    async def list_addressbooks(self, api_key: str = None, include_all_fields: bool = False) -> Any:
        username = self.extract_username(api_key) if api_key else ""
        props = ["d:displayname", "d:resourcetype", "d:getetag",
                 "card:supported-addressbook-data"]
        body = self._propfind_xml(props)
        path = f"/remote.php/dav/addressbooks/users/{quote(username, safe='')}/" if username else "/remote.php/dav/addressbooks/"
        results = await self._dav_request("PROPFIND", path, api_key, body=body,
                                          extra_headers={"Depth": "1"})
        return self._filter_fields(results, "addressbook", include_all_fields)

    async def create_addressbook(self, display_name: str, description: str,
                                  api_key: str = None, include_all_fields: bool = False) -> Any:
        username = self.extract_username(api_key) if api_key else ""
        if not username:
            raise ValueError("Could not extract username from api_key")
        uri = display_name.lower().replace(" ", "_").replace("/", "_")
        path = f"/remote.php/dav/addressbooks/users/{quote(username, safe='')}/{quote(uri, safe='')}/"
        body = f"""<?xml version="1.0" encoding="utf-8"?>
<d:mkcol xmlns:d="DAV:" xmlns:card="urn:ietf:params:xml:ns:carddav">
  <d:set>
    <d:prop>
      <d:resourcetype>
        <d:collection/>
        <card:addressbook/>
      </d:resourcetype>
      <d:displayname>{display_name}</d:displayname>
    </d:prop>
  </d:set>
</d:mkcol>"""
        await self._dav_mkcol(path, api_key, body=body)
        data = {"addressbook_uri": f"users/{username}/{uri}", "display_name": display_name, "description": description, "status": "created"}
        return self._filter_fields(data, "addressbook", include_all_fields)

    async def get_addressbook(self, addressbook_uri: str, api_key: str = None, 
                              include_all_fields: bool = False) -> Any:
        addressbook_uri = _strip_dav_prefix(addressbook_uri, "addressbooks")
        props = ["d:displayname", "d:resourcetype", "d:getetag",
                 "card:supported-addressbook-data"]
        body = self._propfind_xml(props)
        results = await self._dav_request("PROPFIND",
            f"/remote.php/dav/addressbooks/{addressbook_uri}/", api_key, body=body,
            extra_headers={"Depth": "0"})
        if isinstance(results, list) and results:
            return self._filter_fields(results[0], "addressbook", include_all_fields)
        return {}

    async def update_addressbook(self, addressbook_uri: str, display_name: str,
                                  description: str = None, api_key: str = None, include_all_fields: bool = False) -> Any:
        addressbook_uri = _strip_dav_prefix(addressbook_uri, "addressbooks")
        path = f"/remote.php/dav/addressbooks/{addressbook_uri}/"
        desc_xml = f"<d:displayname>{display_name}</d:displayname>"
        if description is not None:
            desc_xml += f"\n<card:addressbook-description xmlns:card=\"urn:ietf:params:xml:ns:carddav\">{description}</card:addressbook-description>"
        prop_xml = f"""<?xml version="1.0" encoding="utf-8"?>
<d:propertyupdate xmlns:d="DAV:">
  <d:set>
    <d:prop>
      {desc_xml}
    </d:prop>
  </d:set>
</d:propertyupdate>"""
        data = await self._dav_request("PROPPATCH", path, api_key, body=prop_xml)
        return self._filter_fields(data, "addressbook", include_all_fields)

    async def delete_addressbook(self, addressbook_uri: str, api_key: str = None, include_all_fields: bool = False) -> Any:
        addressbook_uri = _strip_dav_prefix(addressbook_uri, "addressbooks")
        return await self._dav_delete(f"/remote.php/dav/addressbooks/{addressbook_uri}/", api_key)

    async def list_contacts(self, addressbook_uri: str, api_key: str = None, 
                            limit: int = 50, include_all_fields: bool = False) -> Any:
        addressbook_uri = _strip_dav_prefix(addressbook_uri, "addressbooks")
        props = ["d:displayname", "d:getetag", "card:addressbook-data"]
        body = self._propfind_xml(props)
        results = await self._dav_request("PROPFIND",
            f"/remote.php/dav/addressbooks/{addressbook_uri}/", api_key, body=body,
            extra_headers={"Depth": "1"})
        parsed = []
        base_href = f"/remote.php/dav/addressbooks/{addressbook_uri}/"
        for r in results:
            href = r.get("href", "")
            if href.rstrip("/") == base_href.rstrip("/"):
                continue
            vcard_text = r.get("addressbook-data") or ""
            if not vcard_text:
                try:
                    last_segment = href.split("/")[-1]
                    vcard_text = await self._dav_get(
                        f"{base_href}{last_segment}", api_key)
                except Exception:
                    parsed.append({"href": href})
                    continue
            try:
                vc = vcard_read(vcard_text)
                org_val = vc.org.value if hasattr(vc, "org") else ""
                if isinstance(org_val, list):
                    org_val = "; ".join(str(x) for x in org_val)
                filename = href.rstrip("/").rsplit("/", 1)[-1]
                if filename.endswith(".vcf"):
                    filename = filename[:-4]
                contact = {"fn": vc.fn.value if hasattr(vc, "fn") else "",
                           "email": str(vc.email.value) if hasattr(vc, "email") else "",
                           "telephone": str(vc.tel.value) if hasattr(vc, "tel") else "",
                           "organization": org_val,
                           "contact_uid": filename or (
                               vc.uid.value if hasattr(vc, "uid") else ""),
                           "vcard_uid": vc.uid.value if hasattr(vc, "uid") else ""}
                parsed.append(contact)
            except Exception:
                parsed.append({"href": href})
        return self._filter_fields(parsed[:limit] if limit else parsed, "contact", include_all_fields)

    async def get_contact(self, addressbook_uri: str, contact_uid: str,
                          api_key: str = None, include_all_fields: bool = False) -> Any:
        addressbook_uri = _strip_dav_prefix(addressbook_uri, "addressbooks")
        path = f"/remote.php/dav/addressbooks/{addressbook_uri}/{contact_uid}.vcf"
        vcard_text = await self._dav_get(path, api_key)
        try:
            vc = vcard_read(vcard_text)
            org_val = vc.org.value if hasattr(vc, "org") else ""
            if isinstance(org_val, list):
                org_val = "; ".join(str(x) for x in org_val)
            return self._filter_fields({
                "fn": vc.fn.value if hasattr(vc, "fn") else "",
                "email": str(vc.email.value) if hasattr(vc, "email") else "",
                "telephone": str(vc.tel.value) if hasattr(vc, "tel") else "",
                "organization": org_val,
                "adr": self._address_text(vc.adr.value) if hasattr(vc, "adr") else "",
                "contact_uid": contact_uid,
                "vcard_uid": vc.uid.value if hasattr(vc, "uid") else "",
            }, "contact", include_all_fields)
        except Exception as e:
            return {"error": str(e), "raw": vcard_text}

    async def create_contact(self, addressbook_uri: str, fn: str, email: str,
                             telephone: str = "", organization: str = "",
                             adr: str = "", api_key: str = None, include_all_fields: bool = False) -> Any:
        addressbook_uri = _strip_dav_prefix(addressbook_uri, "addressbooks")
        cuid = fn.replace(" ", "_")
        vcard_text = self._create_vcard(fn, email, telephone, organization, adr,
                                        uid=cuid)
        result = await self._dav_put(
            f"/remote.php/dav/addressbooks/{addressbook_uri}/{cuid}.vcf",
            vcard_text, api_key, content_type="text/vcard; charset=utf-8")
        result["contact_uid"] = cuid
        return self._filter_fields(result, "contact", include_all_fields)

    async def update_contact(self, addressbook_uri: str, contact_uid: str,
                             fn: str = None, email: str = None,
                             telephone: str = None, organization: str = None,
                             adr: str = None, api_key: str = None, include_all_fields: bool = False) -> Any:
        addressbook_uri = _strip_dav_prefix(addressbook_uri, "addressbooks")
        path = f"/remote.php/dav/addressbooks/{addressbook_uri}/{contact_uid}.vcf"
        vcard_text = await self._dav_get(path, api_key)
        try:
            vc = vcard_read(vcard_text)
            current_fn = vc.fn.value if hasattr(vc, "fn") else ""
            current_email = str(vc.email.value) if hasattr(vc, "email") else ""
            current_tel = str(vc.tel.value) if hasattr(vc, "tel") else ""
            current_org = vc.org.value if hasattr(vc, "org") else ""
            if isinstance(current_org, list):
                current_org = "; ".join(str(x) for x in current_org)
            current_adr = self._address_text(vc.adr.value) if hasattr(vc, "adr") else ""
        except Exception:
            current_fn = current_email = current_tel = current_org = current_adr = ""
        final_fn = fn or current_fn
        final_email = email if email is not None else current_email
        final_tel = telephone if telephone is not None else current_tel
        final_org = organization if organization is not None else current_org
        final_adr = adr if adr is not None else current_adr
        new_vcard = self._create_vcard(final_fn, final_email, final_tel,
                                       final_org, final_adr, contact_uid)
        data = await self._dav_put(path, new_vcard, api_key,
                                   content_type="text/vcard; charset=utf-8")
        return self._filter_fields(data, "contact", include_all_fields)

    async def delete_contact(self, addressbook_uri: str, contact_uid: str,
                             api_key: str = None, include_all_fields: bool = False) -> Any:
        addressbook_uri = _strip_dav_prefix(addressbook_uri, "addressbooks")
        return await self._dav_delete(
            f"/remote.php/dav/addressbooks/{addressbook_uri}/{contact_uid}.vcf", api_key)

    # =========================================================================
    # Domain: Notes (Custom API)
    # =========================================================================

    async def notes_list(self, api_key: str = None, category: str = "",
                         include_all_fields: bool = False) -> Any:
        params = {}
        if category:
            params["category"] = category
        data = await self.get("/index.php/apps/notes/api/v1/notes", api_key, params=params or None, is_ocs=False)
        return self._filter_fields(data, "note", include_all_fields)

    async def get_note(self, note_id: int, api_key: str = None, 
                       include_all_fields: bool = False) -> Any:
        data = await self.get(f"/index.php/apps/notes/api/v1/notes/{note_id}", api_key, is_ocs=False)
        return self._filter_fields(data, "note", include_all_fields)

    async def create_note(self, payload: dict[str, Any], api_key: str = None, include_all_fields: bool = False) -> Any:
        data = await self.post("/index.php/apps/notes/api/v1/notes", api_key, json=payload, is_ocs=False)
        return self._filter_fields(data, "note", include_all_fields)
    async def update_note(self, note_id: int, payload: dict[str, Any],
                          api_key: str = None, include_all_fields: bool = False) -> Any:
        data = await self.put(f"/index.php/apps/notes/api/v1/notes/{note_id}", api_key, json=payload, is_ocs=False)
        return self._filter_fields(data, "note", include_all_fields)

    async def delete_note(self, note_id: int, api_key: str = None) -> Any:
        return await self.delete(f"/index.php/apps/notes/api/v1/notes/{note_id}", api_key, is_ocs=False)

    async def get_attachment(self, note_id: int, path: str,
                             api_key: str = None) -> Any:
        return await self.get(
            f"/index.php/apps/notes/api/v1.4/attachment/{note_id}",
            api_key, is_ocs=False, params={"path": path})

    # =========================================================================
    # Domain: Deck (REST API — OCS routes return 404)
    # =========================================================================

    async def deck_list_boards(self, api_key: str = None, include_all_fields: bool = False) -> Any:
        data = await self.get("/index.php/apps/deck/api/v1.0/boards", api_key, is_ocs=False)
        if isinstance(data, list):
            # Deck keeps soft-deleted boards in the list with a deletedAt
            # timestamp; they are inaccessible and should not be offered.
            data = [board for board in data if not board.get("deletedAt")]
        return self._filter_fields(data, "board", include_all_fields)

    @staticmethod
    def _reject_deleted(data: Any, kind: str, resource_id: Any) -> Any:
        if isinstance(data, dict) and data.get("deletedAt"):
            raise ValueError(f"{kind} {resource_id} not found (deleted)")
        return data

    async def deck_get_board(self, board_id: int, api_key: str = None, 
                             include_all_fields: bool = False) -> Any:
        data = await self.get(f"/index.php/apps/deck/api/v1.0/boards/{board_id}", api_key, is_ocs=False)
        data = self._reject_deleted(data, "Board", board_id)
        return self._filter_fields(data, "board", include_all_fields)

    async def deck_create_board(self, payload: dict[str, Any], api_key: str = None, include_all_fields: bool = False) -> Any:
        color = payload.pop("color", None) or "FF0000"
        payload["color"] = color.lstrip("#")
        data = await self.post("/index.php/apps/deck/api/v1.0/boards", api_key, json=payload, is_ocs=False)
        return self._filter_fields(data, "board", include_all_fields)

    async def deck_update_board(self, board_id: int, payload: dict[str, Any],
                                 api_key: str = None, include_all_fields: bool = False) -> Any:
        if "color" in payload and payload["color"]:
            payload["color"] = payload["color"].lstrip("#")
        allowed = {"title", "color", "archived"}
        clean = {k: v for k, v in payload.items() if k in allowed and v is not None}
        data = await self.put(f"/index.php/apps/deck/api/v1.0/boards/{board_id}",
                              api_key, json=clean, is_ocs=False)
        return self._filter_fields(data, "board", include_all_fields)

    async def deck_list_stacks(self, board_id: int, api_key: str = None, 
                               include_all_fields: bool = False) -> Any:
        data = await self.get(f"/index.php/apps/deck/api/v1.0/boards/{board_id}/stacks", api_key, is_ocs=False)
        return self._filter_fields(data, "stack", include_all_fields)

    async def deck_create_stack(self, board_id: int, payload: dict[str, Any],
                                 api_key: str = None, include_all_fields: bool = False) -> Any:
        payload.setdefault("order", 0)
        data = await self.post(f"/index.php/apps/deck/api/v1.0/boards/{board_id}/stacks", api_key, json=payload, is_ocs=False)
        return self._filter_fields(data, "stack", include_all_fields)

    async def deck_get_stack(self, board_id: int, stack_id: int, api_key: str = None, 
                             include_all_fields: bool = False) -> Any:
        data = await self.get(f"/index.php/apps/deck/api/v1.0/boards/{board_id}/stacks/{stack_id}", api_key, is_ocs=False)
        data = self._reject_deleted(data, "Stack", stack_id)
        return self._filter_fields(data, "stack", include_all_fields)

    async def deck_update_stack(self, board_id: int, stack_id: int,
                                 payload: dict[str, Any], api_key: str = None, include_all_fields: bool = False) -> Any:
        allowed = {"title", "order"}
        clean = {k: v for k, v in payload.items() if k in allowed and v is not None}
        if "order" not in clean:
            try:
                current = await self.get(f"/index.php/apps/deck/api/v1.0/boards/{board_id}/stacks/{stack_id}",
                                        api_key, is_ocs=False)
                if isinstance(current, dict) and "order" in current:
                    clean["order"] = current["order"]
            except Exception:
                pass
        data = await self.put(f"/index.php/apps/deck/api/v1.0/boards/{board_id}/stacks/{stack_id}",
                              api_key, json=clean, is_ocs=False)
        return self._filter_fields(data, "stack", include_all_fields)

    async def deck_list_cards(self, board_id: int, stack_id: int, api_key: str = None, 
                              include_all_fields: bool = False) -> Any:
        stack = await self.get(f"/index.php/apps/deck/api/v1.0/boards/{board_id}/stacks/{stack_id}", api_key, is_ocs=False)
        if isinstance(stack, dict):
            return self._filter_fields(stack.get("cards", []), "card", include_all_fields)
        return []

    async def deck_get_card(self, board_id: int, stack_id: int, card_id: int, api_key: str = None, 
                            include_all_fields: bool = False) -> Any:
        data = await self.get(f"/index.php/apps/deck/api/v1.0/boards/{board_id}/stacks/{stack_id}/cards/{card_id}", api_key, is_ocs=False)
        data = self._reject_deleted(data, "Card", card_id)
        return self._filter_fields(data, "card", include_all_fields)

    async def deck_create_card(self, board_id: int, stack_id: int, payload: dict[str, Any],
                                api_key: str = None, include_all_fields: bool = False) -> Any:
        payload = dict(payload)
        if payload.get("duedate"):
            payload["duedate"] = _to_utc_iso(payload["duedate"], "duedate")
        data = await self.post(f"/index.php/apps/deck/api/v1.0/boards/{board_id}/stacks/{stack_id}/cards",
                               api_key, json=payload, is_ocs=False)
        return self._filter_fields(data, "card", include_all_fields)

    async def deck_update_card(self, board_id: int, stack_id: int, card_id: int,
                                payload: dict[str, Any], api_key: str = None, include_all_fields: bool = False) -> Any:
        allowed = {"title", "description", "duedate", "order"}
        clean = {k: v for k, v in payload.items() if k in allowed and v is not None}

        # Deck's update endpoint replaces the card and requires the full
        # title/type/owner payload, so merge the current card's values in.
        card_data = await self.get(
            f"/index.php/apps/deck/api/v1.0/boards/{board_id}/stacks/{stack_id}/cards/{card_id}",
            api_key, is_ocs=False
        )
        if not isinstance(card_data, dict):
            raise ValueError(f"Card {card_id} could not be loaded for update")
        clean.setdefault("title", card_data.get("title") or "")
        clean.setdefault("description", card_data.get("description") or "")
        clean.setdefault("type", card_data.get("type") or "plain")
        clean.setdefault("order", card_data.get("order") or 0)
        owner = card_data.get("owner")
        if isinstance(owner, dict):
            clean["owner"] = owner.get("uid") or owner.get("primaryKey") or ""
        elif isinstance(owner, str):
            clean["owner"] = owner
        else:
            clean["owner"] = ""

        # Deck's update() nulls out due date, start date, color, and done when
        # those fields are omitted, so carry the current values through.
        for field in ("duedate", "startdate", "color", "done"):
            if field not in clean and card_data.get(field):
                clean[field] = card_data[field]

        if clean.get("duedate"):
            clean["duedate"] = _to_utc_iso(clean["duedate"], "duedate")

        data = await self.put(f"/index.php/apps/deck/api/v1.0/boards/{board_id}/stacks/{stack_id}/cards/{card_id}",
                              api_key, json=clean, is_ocs=False)
        return self._filter_fields(data, "card", include_all_fields)

    async def deck_delete_card(self, board_id: int, stack_id: int, card_id: int,
                                api_key: str = None) -> Any:
        return await self.delete(f"/index.php/apps/deck/api/v1.0/boards/{board_id}/stacks/{stack_id}/cards/{card_id}",
                                 api_key, is_ocs=False)

    async def deck_delete_board(self, board_id: int, api_key: str = None) -> Any:
        return await self.delete(f"/index.php/apps/deck/api/v1.0/boards/{board_id}", api_key, is_ocs=False)

    async def deck_delete_stack(self, board_id: int, stack_id: int, api_key: str = None) -> Any:
        return await self.delete(f"/index.php/apps/deck/api/v1.0/boards/{board_id}/stacks/{stack_id}", api_key, is_ocs=False)

    async def deck_archive_card(self, board_id: int, stack_id: int, card_id: int,
                                 api_key: str = None, include_all_fields: bool = False) -> Any:
        data = await self.put(f"/index.php/apps/deck/api/v1.0/boards/{board_id}/stacks/{stack_id}/cards/{card_id}/archive",
                              api_key, is_ocs=False)
        return self._filter_fields(data, "card", include_all_fields)

    async def deck_unarchive_card(self, board_id: int, stack_id: int, card_id: int,
                                   api_key: str = None, include_all_fields: bool = False) -> Any:
        data = await self.put(f"/index.php/apps/deck/api/v1.0/boards/{board_id}/stacks/{stack_id}/cards/{card_id}/unarchive",
                              api_key, is_ocs=False)
        return self._filter_fields(data, "card", include_all_fields)

    async def deck_list_labels(self, board_id: int, api_key: str = None, 
                                include_all_fields: bool = False) -> Any:
        board = await self.get(f"/index.php/apps/deck/api/v1.0/boards/{board_id}", api_key, is_ocs=False)
        if isinstance(board, dict):
            return self._filter_fields(board.get("labels", []), "label", include_all_fields)
        return []

    async def deck_assign_label(self, board_id: int, stack_id: int, card_id: int,
                                 label_id: int, api_key: str = None, include_all_fields: bool = False) -> Any:
        data = await self.put(f"/index.php/apps/deck/api/v1.0/boards/{board_id}/stacks/{stack_id}/cards/{card_id}/assignLabel",
                              api_key, json={"labelId": label_id}, is_ocs=False)
        return self._filter_fields(data, "card", include_all_fields)

    async def deck_remove_label(self, board_id: int, stack_id: int, card_id: int,
                                 label_id: int, api_key: str = None, include_all_fields: bool = False) -> Any:
        data = await self.put(f"/index.php/apps/deck/api/v1.0/boards/{board_id}/stacks/{stack_id}/cards/{card_id}/removeLabel",
                              api_key, json={"labelId": label_id}, is_ocs=False)
        return self._filter_fields(data, "card", include_all_fields)

    async def deck_assign_user(self, board_id: int, stack_id: int, card_id: int,
                                user_id: str, api_key: str = None, include_all_fields: bool = False) -> Any:
        data = await self.put(f"/index.php/apps/deck/api/v1.0/boards/{board_id}/stacks/{stack_id}/cards/{card_id}/assignUser",
                              api_key, json={"userId": user_id}, is_ocs=False)
        return self._filter_fields(data, "card", include_all_fields)

    async def deck_remove_user(self, board_id: int, stack_id: int, card_id: int,
                                user_id: str, api_key: str = None, include_all_fields: bool = False) -> Any:
        data = await self.put(f"/index.php/apps/deck/api/v1.0/boards/{board_id}/stacks/{stack_id}/cards/{card_id}/unassignUser",
                              api_key, json={"userId": user_id}, is_ocs=False)
        return self._filter_fields(data, "card", include_all_fields)

    # =========================================================================
    # Domain: Mail (Custom API + OCS)
    # =========================================================================

    async def mail_list_accounts(self, api_key: str = None, include_all_fields: bool = False) -> Any:
        try:
            data = await self.get("/index.php/apps/mail/api/accounts", api_key, is_ocs=True, is_raw_json=True)
            return self._filter_fields(data, "mail_account", include_all_fields)
        except Exception:
            return []

    async def mail_list_mailboxes(self, account_id: int, api_key: str = None, 
                                  include_all_fields: bool = False) -> Any:
        data = await self.get(f"/index.php/apps/mail/api/mailboxes", api_key,
                            is_ocs=True, is_raw_json=True,
                            params={"accountId": account_id})
        if isinstance(data, dict) and "mailboxes" in data:
            data = data["mailboxes"]
        return self._filter_fields(data, "mailbox", include_all_fields)

    async def mail_list_messages(self, account_id: int, mailbox_db_id: int,
                                 api_key: str = None, limit: int = 50,
                                 include_all_fields: bool = False) -> Any:
        data = await self.get("/index.php/apps/mail/api/messages",
                             api_key, is_ocs=True, is_raw_json=True,
                             params={"mailboxId": mailbox_db_id, "limit": limit})
        return self._filter_fields(data, "mail_message", include_all_fields)

    async def mail_get_message(self, account_id: int, message_id: int,
                               api_key: str = None, include_all_fields: bool = False) -> Any:
        data = await self.get(f"/index.php/apps/mail/api/messages/{message_id}",
                            api_key, is_ocs=True, is_raw_json=True)
        return self._filter_fields(data, "mail_message", include_all_fields)

    async def mail_get_message_body(self, account_id: int, message_id: int,
                                    api_key: str = None) -> Any:
        return await self.get(f"/index.php/apps/mail/api/messages/{message_id}/body",
                            api_key, is_ocs=True, is_raw_json=True)

    async def mail_send_message(self, account_id: int, subject: str, body: str,
                                to: str, cc: str = "", bcc: str = "",
                                api_key: str = None, include_all_fields: bool = False,
                                attachment_files: Optional[list[tuple[str, str, str]]] = None,
                                timeout: float = 300.0) -> Any:
        from_email = ""
        try:
            accts = await self.mail_list_accounts(api_key)
            if isinstance(accts, list) and accts:
                from_email = (accts[0].get("emailAddress") or
                             accts[0].get("email") or "")
        except Exception:
            pass
        if attachment_files:
            form = {"accountId": str(account_id),
                    "fromEmail": from_email,
                    "subject": subject,
                    "body": body,
                    "isHtml": "false"}
            for field, value in (("to", to), ("cc", cc), ("bcc", bcc)):
                if value:
                    form[f"{field}[0][email]"] = value
                    form[f"{field}[0][label]"] = value
            with contextlib.ExitStack() as stack:
                files = []
                for temp_path, filename, content_type in attachment_files:
                    handle = stack.enter_context(open(temp_path, "rb"))
                    files.append(("attachments[]", (filename, handle, content_type or "application/octet-stream")))
                data = await self.post("/ocs/v2.php/apps/mail/message/send",
                                     api_key,
                                     data=form,
                                     files=files,
                                     timeout=timeout)
        else:
            data = await self.post("/ocs/v2.php/apps/mail/message/send",
                                 api_key,
                                 json={"accountId": account_id,
                                       "fromEmail": from_email,
                                       "subject": subject,
                                       "body": body,
                                       "isHtml": False,
                                       "to": [{"email": to, "label": to}],
                                       "cc": [{"email": cc, "label": cc}] if cc else [],
                                       "bcc": [{"email": bcc, "label": bcc}] if bcc else []},
                                 timeout=timeout)
        return self._filter_fields(data, "mail_message", include_all_fields)

    async def mail_save_draft(self, account_id: int, subject: str, body: str,
                              to: str, cc: str = "", bcc: str = "",
                              api_key: str = None, include_all_fields: bool = False) -> Any:
        payload = {
            "accountId": account_id,
            "subject": subject,
            "bodyPlain": body,
            "bodyHtml": None,
            "editorBody": None,
            "isHtml": False,
            "to": [{"label": to, "email": to}] if to else [],
            "cc": [{"label": cc, "email": cc}] if cc else [],
            "bcc": [{"label": bcc, "email": bcc}] if bcc else [],
            "attachments": [],
        }
        try:
            created = await self.post(
                "/index.php/apps/mail/api/drafts", api_key,
                is_ocs=True, is_raw_json=True, json=payload,
            )
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code not in (404, 405):
                raise
            # Mail app 5.x stored drafts directly in the IMAP Drafts folder.
            data = await self.post(
                f"/index.php/apps/mail/api/accounts/{account_id}/draft",
                api_key, is_ocs=True, is_raw_json=True,
                json={"subject": subject, "body": body, "to": to, "cc": cc, "bcc": bcc},
            )
            return self._filter_fields(data, "mail_message", include_all_fields)

        local = created.get("data", created) if isinstance(created, dict) else created
        local_id = local.get("id") if isinstance(local, dict) else None
        if local_id is not None:
            # Mail app 6.x keeps new drafts in a local store; move the draft to
            # the account's IMAP Drafts folder so it is visible to the other
            # mail tools (list_messages/get_message/set_message_flags/move_message).
            await self.post(
                f"/index.php/apps/mail/api/drafts/move/{local_id}",
                api_key, is_ocs=True, is_raw_json=True,
            )
            drafts_box = None
            try:
                boxes = await self.mail_list_mailboxes(account_id, api_key, True)
                for box in boxes if isinstance(boxes, list) else []:
                    uses = box.get("specialUse") or []
                    if isinstance(uses, str):
                        uses = [uses]
                    if "drafts" in uses:
                        drafts_box = box
                        break
            except Exception:
                drafts_box = None
            if drafts_box:
                mailbox_id = drafts_box.get("databaseId")
                try:
                    await self.post(
                        f"/index.php/apps/mail/api/mailboxes/{mailbox_id}/sync",
                        api_key, is_ocs=True, is_raw_json=True,
                        params={"init": "true"},
                    )
                    for _ in range(6):
                        messages = await self.mail_list_messages(
                            account_id, mailbox_id, api_key, 50, True,
                        )
                        matches = [
                            item for item in (messages if isinstance(messages, list) else [])
                            if isinstance(item, dict) and item.get("subject") == subject
                        ]
                        if matches:
                            message = max(matches, key=lambda item: item.get("databaseId", 0))
                            return self._filter_fields(message, "mail_message", include_all_fields)
                        await asyncio.sleep(0.5)
                except Exception:
                    pass
        return self._filter_fields(local, "mail_message", include_all_fields)

    async def mail_set_message_flags(self, account_id: int, message_id: int,
                                     seen: bool = None, flagged: bool = None,
                                     api_key: str = None, include_all_fields: bool = False) -> Any:
        flags = {}
        if seen is not None:
            flags["seen"] = seen
        if flagged is not None:
            flags["flagged"] = flagged
        data = await self.put(f"/index.php/apps/mail/api/messages/{message_id}/flags",
                             api_key, is_ocs=True, is_raw_json=True,
                             json={"flags": flags})
        return self._filter_fields(data, "mail_message", include_all_fields)

    async def mail_move_message(self, account_id: int, message_id: int,
                                mailbox_db_id: int, api_key: str = None, include_all_fields: bool = False) -> Any:
        data = await self.post(f"/index.php/apps/mail/api/messages/{message_id}/move",
                             api_key, is_ocs=True, is_raw_json=True,
                             json={"destFolderId": mailbox_db_id})
        return self._filter_fields(data, "mail_message", include_all_fields)

    # =========================================================================
    # Domain: Talk (OCS)
    # =========================================================================

    async def talk_send_message(self, token: str, message: str,
                                api_key: str = None, include_all_fields: bool = False) -> Any:
        data = await self.post(f"/ocs/v2.php/apps/spreed/api/v1/chat/{token}",
                              api_key, json={"message": message})
        return self._filter_fields(data, "talk_message", include_all_fields)

    async def talk_get_messages(self, token: str, api_key: str = None, 
                                limit: int = 50, look_into_future: int = 0,
                                include_all_fields: bool = False) -> Any:
        params = {"limit": limit, "lookIntoFuture": look_into_future}
        data = await self.get(f"/ocs/v2.php/apps/spreed/api/v1/chat/{token}",
                             api_key, params=params)
        return self._filter_fields(data, "talk_message", include_all_fields)

    async def talk_list_rooms(self, api_key: str = None, 
                               include_all_fields: bool = False) -> Any:
        data = await self.get("/ocs/v2.php/apps/spreed/api/v4/room", api_key)
        return self._filter_fields(data, "talk_room", include_all_fields)

    async def talk_create_room(self, room_type: int, room_name: str,
                                api_key: str = None, include_all_fields: bool = False) -> Any:
        data = await self.post("/ocs/v2.php/apps/spreed/api/v4/room",
                              api_key, json={"roomType": room_type, "roomName": room_name})
        return self._filter_fields(data, "talk_room", include_all_fields)

    async def talk_delete_room(self, token: str,
                                api_key: str = None) -> Any:
        result = await self.delete(f"/ocs/v2.php/apps/spreed/api/v4/room/{token}", api_key)
        return result if isinstance(result, dict) else {"success": True, "data": result}

    async def talk_update_room(self, token: str, room_name: str,
                                api_key: str = None, include_all_fields: bool = False) -> Any:
        data = await self.put(f"/ocs/v2.php/apps/spreed/api/v4/room/{token}",
                             api_key, json={"roomName": room_name})
        return self._filter_fields(data, "talk_room", include_all_fields)

    async def talk_set_description(self, token: str, description: str,
                                    api_key: str = None, include_all_fields: bool = False) -> Any:
        data = await self.put(f"/ocs/v2.php/apps/spreed/api/v4/room/{token}/description",
                             api_key, json={"description": description})
        return self._filter_fields(data, "talk_room", include_all_fields)

    async def talk_add_participant(self, token: str, new_participant: str,
                                    source: str = "users", api_key: str = None,
                                    include_all_fields: bool = False) -> Any:
        result = await self.post(f"/ocs/v2.php/apps/spreed/api/v4/room/{token}/participants",
                                api_key, json={"newParticipant": new_participant, "source": source})
        if isinstance(result, dict):
            return self._filter_fields(result, "talk_participant", include_all_fields)
        return {"success": True, "data": result}

    async def talk_remove_participant(self, token: str, attendee_id: int,
                                       api_key: str = None) -> Any:
        result = await self.delete(f"/ocs/v2.php/apps/spreed/api/v4/room/{token}/attendees",
                                  api_key, params={"attendeeId": attendee_id})
        return result if isinstance(result, dict) else {"success": True, "data": result}

    async def talk_list_participants(self, token: str, api_key: str = None, 
                                      include_all_fields: bool = False) -> Any:
        data = await self.get(f"/ocs/v2.php/apps/spreed/api/v4/room/{token}/participants", api_key)
        return self._filter_fields(data, "talk_participant", include_all_fields)

    async def talk_delete_message(self, token: str, message_id: int,
                                   api_key: str = None) -> Any:
        try:
            return await self.delete(f"/ocs/v2.php/apps/spreed/api/v1/chat/{token}/{message_id}", api_key)
        except Exception as e:
            return {"error": str(e)}

    @staticmethod
    def _norm(s: str) -> str:
        """Normalize a string for forgiving recipient matching."""
        import unicodedata
        if not s:
            return ""
        s = unicodedata.normalize("NFKD", s)
        s = "".join(c for c in s if not unicodedata.combining(c))
        return " ".join(s.lower().split())

    async def talk_create_one_to_one(self, user_id: str, api_key: str = None,
                                     include_all_fields: bool = False) -> Any:
        """Create a one-to-one (1:1) Talk conversation with a single user."""
        data = await self.post("/ocs/v2.php/apps/spreed/api/v4/room",
                              api_key, json={"roomType": 1, "invite": user_id})
        return self._filter_fields(data, "talk_room", include_all_fields)

    async def _collect_talk_participants(self, api_key: str = None) -> list[dict]:
        """Gather every participant across existing Talk rooms (for recipient lookup)."""
        rooms = await self.talk_list_rooms(api_key=api_key, include_all_fields=True)
        rooms = rooms if isinstance(rooms, list) else []
        out: list[dict] = []
        for room in rooms:
            try:
                parts = await self.talk_list_participants(room.get("token"), api_key=api_key, include_all_fields=True)
            except Exception:
                parts = []
            if isinstance(parts, list):
                out.extend(parts)
        return out

    async def resolve_talk_recipient(self, recipient: str,
                                     api_key: str = None) -> dict[str, Any]:
        """Resolve a username or display name to a single unique Talk recipient.

        Matches in order: exact username, exact display name (case-insensitive),
        then a unique substring match. If more than one user matches, raises an
        error listing the candidates instead of guessing (avoids wrong DM).
        """
        norm = self._norm(recipient)
        users = await self.get_users(api_key=api_key, search=recipient, limit=50)
        users = users if isinstance(users, list) else []
        if not users and recipient:
            # OCS user search does not cover LDAP-backed users, so list the
            # user directory and match client-side instead.
            page_size = 100
            for offset in range(0, 1000, page_size):
                page = await self.get_users(api_key=api_key, limit=page_size, offset=offset)
                page = page if isinstance(page, list) else []
                if not page:
                    break
                users.extend(page)
                if len(page) < page_size:
                    break
        candidates: list[dict] = []
        for u in users:
            # get_users may return a list of user-ID strings, or a list of dicts.
            if isinstance(u, dict):
                uid = u.get("id") or ""
                disp = u.get("display-name") or ""
            else:
                uid = str(u)
                disp = ""
            n_uid, n_disp = self._norm(uid), self._norm(disp)
            if n_uid and n_uid == norm:
                return {"id": uid, "displayName": disp or uid}
            if n_disp and n_disp == norm and disp:
                return {"id": uid, "displayName": disp}
            if n_uid and norm and norm in n_uid:
                candidates.append({"id": uid, "displayName": disp or uid})
            elif n_disp and norm and norm in n_disp:
                candidates.append({"id": uid, "displayName": disp or uid})

        if not candidates:
            # Fall back to scanning Talk participants (covers display names not
            # matched by the users search).
            for p in await self._collect_talk_participants(api_key):
                actor = p.get("actorId") or ""
                disp = p.get("displayName") or ""
                n_actor, n_disp = self._norm(actor), self._norm(disp)
                if n_actor and n_actor == norm:
                    return {"id": actor, "displayName": disp}
                if n_disp and n_disp == norm:
                    return {"id": actor, "displayName": disp}
                if n_actor and norm and norm in n_actor:
                    candidates.append({"id": actor, "displayName": disp})
                elif n_disp and norm and norm in n_disp:
                    candidates.append({"id": actor, "displayName": disp})

        if not candidates:
            raise Exception(f"No Nextcloud user found matching {recipient!r}")

        uniq: list[dict] = []
        seen: set = set()
        for c in candidates:
            cid = c["id"]
            if cid and cid not in seen:
                seen.add(cid)
                uniq.append(c)
        if len(uniq) == 1:
            return uniq[0]
        names = ", ".join(f"{c['id']} ({c['displayName']})" for c in uniq)
        raise Exception(f"Ambiguous recipient {recipient!r} — matched: {names}")

    async def talk_find_or_create_dm_room(self, user_id: str, api_key: str = None,
                                          include_all_fields: bool = False) -> dict[str, Any]:
        """Return the existing 1:1 room for a user, or create one."""
        norm = self._norm(user_id)
        rooms = await self.talk_list_rooms(api_key=api_key, include_all_fields=True)
        rooms = rooms if isinstance(rooms, list) else []
        for room in rooms:
            if room.get("type") != 1:
                continue
            parts = await self.talk_list_participants(room.get("token"), api_key=api_key, include_all_fields=True)
            parts = parts if isinstance(parts, list) else []
            for p in parts:
                if self._norm(p.get("actorId") or "") == norm or self._norm(p.get("displayName") or "") == norm:
                    return {"token": room.get("token"),
                            "room_name": room.get("displayName") or room.get("name") or "",
                            "created": False}
        created = await self.talk_create_one_to_one(user_id, api_key=api_key,
                                                    include_all_fields=include_all_fields)
        created_dict = created if isinstance(created, dict) else {}
        return {"token": created_dict.get("token"),
                "room_name": created_dict.get("displayName") or created_dict.get("name") or "",
                "created": True}

    async def send_direct_message(self, recipient: str, message: str,
                                  api_key: str = None,
                                  include_all_fields: bool = False) -> dict[str, Any]:
        """Resolve a recipient and send them a Talk direct message, one call."""
        resolved = await self.resolve_talk_recipient(recipient, api_key)
        room = await self.talk_find_or_create_dm_room(resolved["id"], api_key=api_key,
                                                      include_all_fields=include_all_fields)
        sent = await self.talk_send_message(room["token"], message, api_key=api_key,
                                            include_all_fields=include_all_fields)
        result = sent if isinstance(sent, dict) else {}
        return {**result,
                "recipient": resolved,
                "room_token": room["token"],
                "room_name": room["room_name"],
                "room_created": room["created"]}


    # =========================================================================
    # Domain: Tables (OCS)
    # =========================================================================

    async def tables_list_tables(self, api_key: str = None, include_all_fields: bool = False) -> Any:
        data = await self.get("/ocs/v2.php/apps/tables/api/2/tables", api_key)
        return self._filter_fields(data, "table", include_all_fields)

    async def tables_get_table(self, table_id: int, api_key: str = None, 
                               include_all_fields: bool = False) -> Any:
        data = await self.get(f"/ocs/v2.php/apps/tables/api/2/tables/{table_id}", api_key)
        return self._filter_fields(data, "table", include_all_fields)

    async def tables_create_table(self, payload: dict[str, Any], api_key: str = None, include_all_fields: bool = False) -> Any:
        data = await self.post("/ocs/v2.php/apps/tables/api/2/tables", api_key, json=payload)
        return self._filter_fields(data, "table", include_all_fields)
    async def tables_update_table(self, table_id: int, payload: dict[str, Any],
                                  api_key: str = None, include_all_fields: bool = False) -> Any:
        data = await self.put(f"/ocs/v2.php/apps/tables/api/2/tables/{table_id}", api_key, json=payload)
        return self._filter_fields(data, "table", include_all_fields)

    async def tables_delete_table(self, table_id: int, api_key: str = None) -> Any:
        return await self.delete(f"/ocs/v2.php/apps/tables/api/2/tables/{table_id}", api_key)

    async def tables_create_text_column(self, table_id: int, title: str,
                                        subtype: str = "line",
                                        api_key: str = None,
                                        include_all_fields: bool = False) -> Any:
        data = await self.post(
            "/ocs/v2.php/apps/tables/api/2/columns/text",
            api_key,
            json={"baseNodeId": table_id, "baseNodeType": "table",
                  "title": title, "subtype": subtype},
        )
        return self._filter_fields(data, "column", include_all_fields)

    async def tables_get_schema(self, table_id: int, api_key: str = None, 
                                include_all_fields: bool = False) -> Any:
        table = await self.get(f"/ocs/v2.php/apps/tables/api/2/tables/{table_id}", api_key)
        columns = await self.get(f"/ocs/v2.php/apps/tables/api/2/columns/table/{table_id}", api_key)
        schema = {
            "title": table.get("title", ""),
            "emoji": table.get("emoji"),
            "columns": columns if isinstance(columns, list) else [],
            "views": table.get("views", []),
            "description": table.get("description", ""),
            "tablesVersion": "",
            "columnOrder": table.get("columnOrder", []),
            "sort": table.get("sort", []),
        }
        return self._filter_fields(schema, "table_schema", include_all_fields)

    async def tables_list_rows(self, table_id: int, api_key: str = None, 
                                limit: int = 50, offset: int = 0,
                                include_all_fields: bool = False) -> Any:
        data = await self.get(f"/apps/tables/api/1/tables/{table_id}/rows",
                              api_key, is_ocs=False)
        rows = self._filter_fields(data, "row", include_all_fields)
        if isinstance(rows, list):
            start = max(offset, 0)
            rows = rows[start:]
            if limit and limit > 0:
                rows = rows[:limit]
        return rows

    async def tables_get_row(self, row_id: int, api_key: str = None, 
                              include_all_fields: bool = False) -> Any:
        data = await self.get(f"/apps/tables/api/1/rows/{row_id}",
                              api_key, is_ocs=False)
        return self._filter_fields(data, "row", include_all_fields)

    async def _tables_column_id_map(self, table_id: int,
                                    api_key: str = None) -> dict[str, int]:
        columns = await self.get(
            f"/ocs/v2.php/apps/tables/api/2/columns/table/{table_id}", api_key)
        columns = columns if isinstance(columns, list) else []
        mapping: dict[str, int] = {}
        for col in columns:
            if not isinstance(col, dict) or col.get("id") is None:
                continue
            cid = int(col["id"])
            for key in (col.get("title"), col.get("technicalName"), str(cid)):
                if key is not None and str(key).strip():
                    mapping[str(key).strip().lower()] = cid
        return mapping

    @staticmethod
    def _resolve_table_row_data(data: Any, column_map: dict[str, int]) -> dict[str, Any]:
        if not isinstance(data, dict):
            return {}
        resolved: dict[str, Any] = {}
        for key, value in data.items():
            cid = column_map.get(str(key).strip().lower())
            if cid is None and str(key).strip().isdigit():
                cid = int(str(key).strip())
            if cid is None:
                raise ValueError(
                    f"Unknown column {key!r}; use a title or ID from get_table_schema()")
            resolved[str(cid)] = value
        return resolved

    async def tables_create_row(self, table_id: int, data: str,
                                 api_key: str = None, include_all_fields: bool = False) -> Any:
        import json as _json
        data_obj = _json.loads(data) if isinstance(data, str) else data
        column_map = await self._tables_column_id_map(table_id, api_key)
        data_obj = self._resolve_table_row_data(data_obj, column_map)
        data = await self.post(f"/ocs/v2.php/apps/tables/api/2/tables/{table_id}/rows",
                              api_key, json={"data": data_obj})
        return self._filter_fields(data, "row", include_all_fields)

    async def tables_update_row(self, row_id: int, data: str = None,
                                 api_key: str = None, include_all_fields: bool = False) -> Any:
        import json as _json
        payload = {}
        if data is not None:
            data_obj = _json.loads(data) if isinstance(data, str) else data
            row = await self.get(f"/apps/tables/api/1/rows/{row_id}",
                                 api_key, is_ocs=False)
            table_id = row.get("tableId") if isinstance(row, dict) else None
            if table_id is not None:
                column_map = await self._tables_column_id_map(table_id, api_key)
                data_obj = self._resolve_table_row_data(data_obj, column_map)
            payload["data"] = data_obj
        data = await self.put(f"/apps/tables/api/1/rows/{row_id}",
                              api_key, is_ocs=False, json=payload)
        return self._filter_fields(data, "row", include_all_fields)

    async def tables_delete_row(self, row_id: int, api_key: str = None) -> Any:
        return await self.delete(f"/apps/tables/api/1/rows/{row_id}",
                                 api_key, is_ocs=False)

    # =========================================================================
    # Domain: Collectives (OCS)
    # =========================================================================

    async def collectives_list(self, api_key: str = None, include_all_fields: bool = False) -> Any:
        data = await self.get("/ocs/v2.php/apps/collectives/api/v1.0/collectives", api_key)
        items = data.get("collectives", data) if isinstance(data, dict) else data
        return self._filter_fields(items, "collective", include_all_fields)

    async def collectives_create(self, payload: dict[str, Any], api_key: str = None, include_all_fields: bool = False) -> Any:
        data = await self.post("/ocs/v2.php/apps/collectives/api/v1.0/collectives", api_key, json=payload)
        return self._filter_fields(data, "collective", include_all_fields)
    async def collectives_get_collective(self, collective_id: int, api_key: str = None, 
                                         include_all_fields: bool = False) -> Any:
        data = await self.get("/ocs/v2.php/apps/collectives/api/v1.0/collectives", api_key)
        items = data.get("collectives", data) if isinstance(data, dict) else data
        if isinstance(items, list):
            for item in items:
                if isinstance(item, dict) and item.get("id") == collective_id:
                    return self._filter_fields(item, "collective", include_all_fields)
        return {"error": f"Collective {collective_id} not found"}

    async def collectives_update_collective(self, collective_id: int,
                                            payload: dict[str, Any],
                                            api_key: str = None, include_all_fields: bool = False) -> Any:
        data = await self.put(f"/ocs/v2.php/apps/collectives/api/v1.0/collectives/{collective_id}",
                              api_key, json=payload)
        return self._filter_fields(data, "collective", include_all_fields)

    async def collectives_update_emoji(self, collective_id: int, emoji: str,
                                       api_key: str = None, include_all_fields: bool = False) -> Any:
        data = await self.put(f"/ocs/v2.php/apps/collectives/api/v1.0/collectives/{collective_id}",
                             api_key, json={"emoji": emoji})
        return self._filter_fields(data, "collective", include_all_fields)

    async def collectives_trash(self, collective_id: int, api_key: str = None, include_all_fields: bool = False) -> Any:
        data = await self.delete(f"/ocs/v2.php/apps/collectives/api/v1.0/collectives/{collective_id}", api_key)
        return self._filter_fields(data, "collective", include_all_fields)
    async def collectives_restore(self, collective_id: int, api_key: str = None, include_all_fields: bool = False) -> Any:
        data = await self.patch(f"/ocs/v2.php/apps/collectives/api/v1.0/collectives/trash/{collective_id}", api_key)
        return self._filter_fields(data, "collective", include_all_fields)

    async def collectives_delete(self, collective_id: int, api_key: str = None) -> Any:
        try:
            await self.collectives_trash(collective_id, api_key)
        except Exception:
            pass
        return await self.delete(f"/ocs/v2.php/apps/collectives/api/v1.0/collectives/trash/{collective_id}", api_key, params={"circle": "true"})

    async def collectives_list_trashed(self, api_key: str = None, include_all_fields: bool = False) -> Any:
        data = await self.get("/ocs/v2.php/apps/collectives/api/v1.0/collectives/trash", api_key)
        items = data.get("collectives", data) if isinstance(data, dict) else data
        return self._filter_fields(items, "collective", include_all_fields)

    async def collectives_list_pages(self, collective_id: int, api_key: str = None, 
                                     include_all_fields: bool = False) -> Any:
        data = await self.get(f"/ocs/v2.php/apps/collectives/api/v1.0/collectives/{collective_id}/pages", api_key)
        items = data.get("pages", data) if isinstance(data, dict) else data
        username = self.extract_username(api_key)
        if isinstance(items, list):
            for pg in items:
                if isinstance(pg, dict):
                    cp = pg.get("collectivePath", "")
                    fp = pg.get("filePath", "")
                    fn = pg.get("fileName", "")
                    pg["webdav_location"] = f"/remote.php/dav/files/{username}/{cp}/{fp}/{fn}".rstrip("/")
        return self._filter_fields(items, "collective_page", include_all_fields)

    async def collectives_get_page(self, collective_id: int, page_id: int,
                                    api_key: str = None, include_all_fields: bool = False) -> Any:
        data = await self.get(f"/ocs/v2.php/apps/collectives/api/v1.0/collectives/{collective_id}/pages/{page_id}", api_key)
        if isinstance(data, dict) and "page" in data:
            page_data = data["page"]
        else:
            page_data = data
        username = self.extract_username(api_key)
        cp = page_data.get("collectivePath", "") if isinstance(page_data, dict) else ""
        fp = page_data.get("filePath", "") if isinstance(page_data, dict) else ""
        fn = page_data.get("fileName", "") if isinstance(page_data, dict) else ""
        webdav_path = f"/remote.php/dav/files/{username}/{cp}/{fp}/{fn}".rstrip("/")
        if isinstance(page_data, dict):
            page_data["webdav_location"] = webdav_path
        return self._filter_fields(page_data, "collective_page", include_all_fields)

    async def collectives_create_page(self, collective_id: int, parent_id: int,
                                      payload: dict[str, Any], api_key: str = None, include_all_fields: bool = False) -> Any:
        if not parent_id:
            pages_data = await self.collectives_list_pages(collective_id, api_key)
            pages = pages_data if isinstance(pages_data, list) else (
                pages_data.get("pages", []) if isinstance(pages_data, dict) else []
            )
            if pages:
                parent_id = pages[0].get("id", 0)
        path = f"/ocs/v2.php/apps/collectives/api/v1.0/collectives/{collective_id}/pages/{parent_id}"
        data = await self.post(path, api_key, json=payload)
        return self._filter_fields(data, "collective_page", include_all_fields)

    async def collectives_trash_page(self, collective_id: int, page_id: int,
                                     api_key: str = None, include_all_fields: bool = False) -> Any:
        data = await self.delete(f"/ocs/v2.php/apps/collectives/api/v1.0/collectives/{collective_id}/pages/{page_id}", api_key)
        return self._filter_fields(data, "collective_page", include_all_fields)

    async def collectives_restore_page(self, collective_id: int, page_id: int,
                                       api_key: str = None, include_all_fields: bool = False) -> Any:
        data = await self.patch(f"/ocs/v2.php/apps/collectives/api/v1.0/collectives/{collective_id}/pages/trash/{page_id}", api_key)
        return self._filter_fields(data, "collective_page", include_all_fields)

    async def collectives_delete_page(self, collective_id: int, page_id: int,
                                      api_key: str = None) -> Any:
        try:
            await self.collectives_trash_page(collective_id, page_id, api_key)
        except Exception:
            pass
        return await self.delete(f"/ocs/v2.php/apps/collectives/api/v1.0/collectives/{collective_id}/pages/trash/{page_id}", api_key)

    async def collectives_move_page(self, collective_id: int, page_id: int,
                                    destination_collective_id: int,
                                    destination_parent_id: int = 0,
                                    api_key: str = None, include_all_fields: bool = False) -> Any:
        data = await self.put(f"/ocs/v2.php/apps/collectives/api/v1.0/collectives/{collective_id}/pages/{page_id}",
                             api_key, json={"destinationCollectiveId": destination_collective_id,
                                           "destinationParentId": destination_parent_id})
        return self._filter_fields(data, "collective_page", include_all_fields)

    async def collectives_set_page_emoji(self, collective_id: int, page_id: int,
                                         emoji: str, api_key: str = None, include_all_fields: bool = False) -> Any:
        data = await self.put(f"/ocs/v2.php/apps/collectives/api/v1.0/collectives/{collective_id}/pages/{page_id}/emoji",
                             api_key, json={"emoji": emoji})
        return self._filter_fields(data, "collective_page", include_all_fields)

    async def collectives_set_page_full_width(self, collective_id: int, page_id: int,
                                               is_full_width: bool, api_key: str = None, include_all_fields: bool = False) -> Any:
        data = await self.put(f"/ocs/v2.php/apps/collectives/api/v1.0/collectives/{collective_id}/pages/{page_id}/fullWidth",
                              api_key, json={"fullWidth": is_full_width})
        return self._filter_fields(data, "collective_page", include_all_fields)

    async def collectives_update_page(self, collective_id: int, page_id: int,
                                      payload: dict[str, Any],
                                      api_key: str = None, include_all_fields: bool = False) -> Any:
        data = await self.put(f"/ocs/v2.php/apps/collectives/api/v1.0/collectives/{collective_id}/pages/{page_id}",
                              api_key, json=payload)
        return self._filter_fields(data, "collective_page", include_all_fields)

    async def collectives_search_pages(self, collective_id: int, query: str,
                                       api_key: str = None, limit: int = 50,
                                       include_all_fields: bool = False) -> Any:
        params = {"searchString": query, "limit": limit}
        data = await self.get(f"/ocs/v2.php/apps/collectives/api/v1.0/collectives/{collective_id}/search",
                             api_key, params=params)
        items = data.get("pages", data) if isinstance(data, dict) else data
        results = list(items) if isinstance(items, list) else []
        # The API is a full-text content search; a page whose content is empty
        # cannot be found by its title. Merge title matches so a normal title
        # search works as users expect.
        try:
            pages = await self.collectives_list_pages(collective_id, api_key, True)
            wanted = (query or "").casefold()
            seen = {page.get("id") for page in results if isinstance(page, dict)}
            for page in pages if isinstance(pages, list) else []:
                if not isinstance(page, dict) or page.get("id") in seen:
                    continue
                if wanted and wanted in str(page.get("title", "")).casefold():
                    results.append(page)
        except Exception:
            pass
        if limit and limit > 0:
            results = results[:limit]
        return self._filter_fields(results, "collective_page", include_all_fields)

    async def collectives_list_tags(self, collective_id: int, api_key: str = None, 
                                    include_all_fields: bool = False) -> Any:
        data = await self.get(f"/ocs/v2.php/apps/collectives/api/v1.0/collectives/{collective_id}/tags", api_key)
        items = data.get("tags", data) if isinstance(data, dict) else data
        return self._filter_fields(items, "collective_tag", include_all_fields)

    async def collectives_create_tag(self, collective_id: int, payload: dict[str, Any],
                                     api_key: str = None, include_all_fields: bool = False) -> Any:
        data = await self.post(f"/ocs/v2.php/apps/collectives/api/v1.0/collectives/{collective_id}/tags",
                              api_key, json=payload)
        return self._filter_fields(data, "collective_tag", include_all_fields)

    async def collectives_get_tag(self, collective_id: int, tag_id: int,
                                   api_key: str = None,
                                   include_all_fields: bool = False) -> Any:
        # GET single tag endpoint returns 405; fall back to filtering from list
        data = await self.get(f"/ocs/v2.php/apps/collectives/api/v1.0/collectives/{collective_id}/tags",
                             api_key)
        items = data.get("tags", data) if isinstance(data, dict) else data
        if isinstance(items, list):
            for item in items:
                if isinstance(item, dict) and item.get("id") == tag_id:
                    return self._filter_fields(item, "collective_tag", include_all_fields)
        return {"error": f"Tag {tag_id} not found in collective {collective_id}"}

    async def collectives_update_tag(self, collective_id: int, tag_id: int,
                                     payload: dict[str, Any], api_key: str = None, include_all_fields: bool = False) -> Any:
        data = await self.put(f"/ocs/v2.php/apps/collectives/api/v1.0/collectives/{collective_id}/tags/{tag_id}",
                              api_key, json=payload)
        return self._filter_fields(data, "collective_tag", include_all_fields)

    async def collectives_delete_tag(self, collective_id: int, tag_id: int,
                                     api_key: str = None) -> Any:
        return await self.delete(f"/ocs/v2.php/apps/collectives/api/v1.0/collectives/{collective_id}/tags/{tag_id}", api_key)

    async def collectives_assign_tag(self, collective_id: int, page_id: int,
                                     tag_id: int, api_key: str = None, include_all_fields: bool = False) -> Any:
        data = await self.put(f"/ocs/v2.php/apps/collectives/api/v1.0/collectives/{collective_id}/pages/{page_id}/tags/{tag_id}",
                             api_key, json={})
        return self._filter_fields(data, "collective_tag", include_all_fields)

    async def collectives_remove_tag(self, collective_id: int, page_id: int,
                                     tag_id: int, api_key: str = None, include_all_fields: bool = False) -> Any:
        data = await self.delete(f"/ocs/v2.php/apps/collectives/api/v1.0/collectives/{collective_id}/pages/{page_id}/tags/{tag_id}", api_key)
        return self._filter_fields(data, "collective_tag", include_all_fields)

    # =========================================================================
    # Domain: Circles (OCS)
    # =========================================================================

    async def circles_list(self, api_key: str = None, include_all_fields: bool = False) -> Any:
        data = await self.get("/ocs/v2.php/apps/circles/circles", api_key)
        return self._filter_fields(data, "circle", include_all_fields)

    async def circles_get(self, circle_id: str, api_key: str = None, include_all_fields: bool = False) -> Any:
        data = await self.get(f"/ocs/v2.php/apps/circles/circles/{circle_id}", api_key)
        return self._filter_fields(data, "circle", include_all_fields)

    async def circles_create(self, name: str, circle_type: int = 1, api_key: str = None, include_all_fields: bool = False) -> Any:
        data = await self.post("/ocs/v2.php/apps/circles/circles", api_key, json={"name": name, "type": circle_type})
        return self._filter_fields(data, "circle", include_all_fields)

    async def circles_update(self, circle_id: str, name: str = None, description: str = None, config: int = None, api_key: str = None, include_all_fields: bool = False) -> Any:
        if name is not None:
            await self.put(f"/ocs/v2.php/apps/circles/circles/{circle_id}/name", api_key, json={"value": name})
        if description is not None:
            await self.put(f"/ocs/v2.php/apps/circles/circles/{circle_id}/description", api_key, json={"value": description})
        if config is not None:
            await self.put(f"/ocs/v2.php/apps/circles/circles/{circle_id}/config", api_key, json={"value": config})
        data = await self.circles_get(circle_id, api_key)
        return self._filter_fields(data, "circle", include_all_fields)

    async def circles_delete(self, circle_id: str, api_key: str = None) -> Any:
        return await self.delete(f"/ocs/v2.php/apps/circles/circles/{circle_id}", api_key)

    async def circles_add_member(self, circle_id: str, ident: str, member_type: int = 1,
                                  api_key: str = None, include_all_fields: bool = False) -> Any:
        data = await self.post(f"/ocs/v2.php/apps/circles/circles/{circle_id}/members/multi",
                               api_key, json={"members": [{"id": ident, "type": member_type}]})
        return self._filter_fields(data, "circle", include_all_fields)

    async def circles_remove_member(self, circle_id: str, member_id: str,
                                     api_key: str = None) -> Any:
        return await self.delete(
            f"/ocs/v2.php/apps/circles/circles/{circle_id}/members/{member_id}", api_key)

    async def circles_list_members(self, circle_id: str, api_key: str = None, 
                                    include_all_fields: bool = False) -> Any:
        data = await self.get(f"/ocs/v2.php/apps/circles/circles/{circle_id}/members", api_key)
        return self._filter_fields(data, "circle", include_all_fields)

    async def circles_update_member_level(self, circle_id: str, member_id: str, level: int,
                                           api_key: str = None, include_all_fields: bool = False) -> Any:
        data = await self.put(
            f"/ocs/v2.php/apps/circles/circles/{circle_id}/members/{member_id}/level",
            api_key, json={"level": level})
        return self._filter_fields(data, "circle", include_all_fields)

    async def patch(self, path: str, api_key: Optional[str] = None, **kwargs: Any) -> Any:
        return await self.request("PATCH", path, api_key, **kwargs)
