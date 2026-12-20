"""Scratch UniFi lab workflows for the device emulator test (bifrost run only).

Not a Solution. Run with `bifrost run` against the Provider org while labbing.

Writes are limited to locally administered MACs in the emulator's 02:4d:54:47 prefix.
Credentials come from the Provider's UniFi mapping and never appear in the output.
"""

from __future__ import annotations

import json
import re
from uuid import UUID

import httpx
from bifrost import context, integrations, workflow

CONSOLE_HOST = "unifi.example.org"
BASE_URL = f"https://{CONSOLE_HOST}/proxy/network/integration/v1"
EMULATOR_MAC = re.compile(r"^02:4d:54:47:[0-9a-f]{2}:[0-9a-f]{2}$")


def _uuid(value: str) -> str:
    return str(UUID(value))


def _mac(value: str) -> str:
    mac = (value or "").strip().lower()
    if not EMULATOR_MAC.match(mac):
        raise ValueError("Only emulator MACs (02:4d:54:47:xx:xx) are allowed.")
    return mac


async def _headers() -> dict[str, str]:
    if context.is_platform_admin is not True or not context.org_id:
        raise PermissionError("Run as a platform administrator in the Provider org.")
    integration = await integrations.get("UniFi")
    if not integration or integration.entity_id != CONSOLE_HOST:
        raise RuntimeError("Unexpected UniFi mapping.")
    config = integration.config or {}
    return {
        "X-API-Key": config["api_key"].strip(),
        "CF-Access-Client-Id": config["cf_access_client_id"].strip(),
        "CF-Access-Client-Secret": config["cf_access_client_secret"].strip(),
    }


async def _call(method: str, path: str, *, params=None, body=None) -> dict:
    headers = await _headers()
    async with httpx.AsyncClient(
        headers={"Accept": "application/json", **headers},
        timeout=60,  # DELETE waits for the device's next inform
        follow_redirects=False,
    ) as client:
        response = await client.request(method, BASE_URL + path, params=params, json=body)
    text = response.text[:200_000]
    if any(v and v in text for v in headers.values()):
        raise RuntimeError("Response echoed a credential.")
    try:
        payload = json.loads(text) if text else None
    except ValueError:
        payload = {"non_json": text[:500]}
    return {"status": response.status_code, "body": payload}


def _device_summary(row: dict) -> dict:
    keys = ("id", "macAddress", "ipAddress", "name", "model", "state", "supported",
            "firmwareVersion", "adoptedAt", "provisionedAt", "configurationId")
    return {k: row.get(k) for k in keys if k in row}


LOOPBACK = "https://127.0.0.1:14443/proxy/network"
SITE_PREFIX = "Emulator Test"


async def _classic(method: str, path: str, body=None) -> dict:
    """Classic Network API over the operator's loopback port-forward to Core."""
    headers = await _headers()
    key = {"X-API-Key": headers["X-API-Key"]}
    async with httpx.AsyncClient(headers={"Accept": "application/json", **key}, timeout=20,
                                 follow_redirects=False, verify=False) as client:
        response = await client.request(method, LOOPBACK + path, json=body)
    text = response.text[:200_000]
    if key["X-API-Key"] in text:
        raise RuntimeError("Response echoed a credential.")
    try:
        payload = json.loads(text) if text else None
    except ValueError:
        payload = {"non_json": text[:300]}
    return {"status": response.status_code, "body": payload}


def _classic_sites(result: dict) -> list:
    body = result.get("body") or {}
    return [{"_id": s.get("_id"), "name": s.get("name"), "desc": s.get("desc")}
            for s in (body.get("data") or [])] if isinstance(body, dict) else []


@workflow(name="UniFi Lab: Classic Sites", category="UniFi Lab")
async def lab_classic_sites() -> dict:
    result = await _classic("GET", "/api/self/sites")
    meta = (result.get("body") or {}).get("meta") if isinstance(result.get("body"), dict) else None
    return {"status": result["status"], "meta": meta, "sites": _classic_sites(result),
            "raw": None if result["status"] == 200 else result["body"]}


@workflow(name="UniFi Lab: Add Site", category="UniFi Lab")
async def lab_add_site(desc: str = SITE_PREFIX) -> dict:
    if not desc.startswith(SITE_PREFIX):
        raise ValueError(f"Site description must start with {SITE_PREFIX!r}.")
    result = await _classic("POST", "/api/s/default/cmd/sitemgr", {"cmd": "add-site", "desc": desc})
    return {"status": result["status"], "meta": (result["body"] or {}).get("meta"),
            "sites": _classic_sites(result)}


@workflow(name="UniFi Lab: Delete Site", category="UniFi Lab")
async def lab_delete_site(site_name: str) -> dict:
    listing = await _classic("GET", "/api/self/sites")
    match = [s for s in _classic_sites(listing) if s["name"] == site_name]
    if len(match) != 1 or not str(match[0]["desc"]).startswith(SITE_PREFIX) or site_name == "default":
        return {"refused": "not an emulator test site", "sites": _classic_sites(listing)}
    devices = await _classic("GET", f"/api/s/{site_name}/stat/device-basic")
    rows = (devices.get("body") or {}).get("data") if isinstance(devices.get("body"), dict) else None
    remaining = None if rows is None else [d for d in rows if d.get("adopted") is not False]
    if devices["status"] != 200 or remaining is None or remaining:
        return {"refused": "site still has devices or could not be checked",
                "status": devices["status"], "devices": remaining}
    result = await _classic("POST", "/api/s/default/cmd/sitemgr",
                            {"cmd": "delete-site", "site": match[0]["_id"]})
    return {"status": result["status"], "meta": (result["body"] or {}).get("meta"), "deleted": match[0]}


@workflow(name="UniFi Lab: Sites", category="UniFi Lab")
async def lab_sites() -> dict:
    result = await _call("GET", "/sites", params={"limit": 50})
    body = result["body"] or {}
    return {"status": result["status"],
            "sites": [{"id": s.get("id"), "name": s.get("name"),
                       "internalReference": s.get("internalReference")}
                      for s in body.get("data", [])] if isinstance(body, dict) else body}


@workflow(name="UniFi Lab: Pending", category="UniFi Lab")
async def lab_pending() -> dict:
    result = await _call("GET", "/pending-devices", params={"limit": 200})
    body = result["body"] or {}
    rows = body.get("data", []) if isinstance(body, dict) else []
    return {"status": result["status"],
            "total": body.get("totalCount") if isinstance(body, dict) else None,
            "emulators": [_device_summary(r) for r in rows
                          if EMULATOR_MAC.match(str(r.get("macAddress", "")).lower())],
            "others": len([r for r in rows
                           if not EMULATOR_MAC.match(str(r.get("macAddress", "")).lower())])}


@workflow(name="UniFi Lab: Devices", category="UniFi Lab")
async def lab_devices(site_id: str) -> dict:
    result = await _call("GET", f"/sites/{_uuid(site_id)}/devices", params={"limit": 200})
    body = result["body"] or {}
    rows = body.get("data", []) if isinstance(body, dict) else []
    return {"status": result["status"], "total": body.get("totalCount") if isinstance(body, dict) else None,
            "devices": [_device_summary(r) for r in rows]}


@workflow(name="UniFi Lab: Device", category="UniFi Lab")
async def lab_device(site_id: str, device_id: str) -> dict:
    result = await _call("GET", f"/sites/{_uuid(site_id)}/devices/{_uuid(device_id)}")
    body = result["body"]
    if isinstance(body, dict) and "macAddress" in body:
        summary = _device_summary(body)
        summary["features"] = body.get("features")
        summary["interfaces"] = {k: len(v) if isinstance(v, list) else v
                                 for k, v in (body.get("interfaces") or {}).items()}
        return {"status": result["status"], "device": summary}
    return result


@workflow(name="UniFi Lab: Adopt", category="UniFi Lab")
async def lab_adopt(site_id: str, mac: str) -> dict:
    result = await _call("POST", f"/sites/{_uuid(site_id)}/devices",
                         body={"macAddress": _mac(mac), "ignoreDeviceLimit": False})
    body = result["body"]
    if isinstance(body, dict) and "macAddress" in body:
        return {"status": result["status"], "device": _device_summary(body)}
    return result


@workflow(name="UniFi Lab: Remove", category="UniFi Lab")
async def lab_remove(site_id: str, device_id: str) -> dict:
    site, device = _uuid(site_id), _uuid(device_id)
    current = await _call("GET", f"/sites/{site}/devices/{device}")
    body = current["body"]
    if current["status"] != 200 or not isinstance(body, dict):
        return {"refused": "device not found", "lookup": current}
    _mac(str(body.get("macAddress", "")))
    result = await _call("DELETE", f"/sites/{site}/devices/{device}")
    return {"status": result["status"], "removed": _device_summary(body),
            "error": None if result["status"] == 200 else result["body"]}


@workflow(name="UniFi Lab: Forget", category="UniFi Lab")
async def lab_forget(site_name: str, mac: str) -> dict:
    """Classic devmgr forget, for devices the integration API will not remove."""
    if site_name == "default":
        raise ValueError("Only emulator test sites.")
    result = await _classic("POST", f"/api/s/{site_name}/cmd/sitemgr",
                            {"cmd": "delete-device", "mac": _mac(mac)})
    return {"status": result["status"], "body": result["body"]}


@workflow(name="UniFi Lab: Restart", category="UniFi Lab")
async def lab_restart(site_id: str, device_id: str) -> dict:
    site, device = _uuid(site_id), _uuid(device_id)
    current = await _call("GET", f"/sites/{site}/devices/{device}")
    body = current["body"]
    if current["status"] != 200 or not isinstance(body, dict):
        return {"refused": "device not found", "lookup": current}
    _mac(str(body.get("macAddress", "")))
    result = await _call("POST", f"/sites/{site}/devices/{device}/actions", body={"action": "RESTART"})
    return {"status": result["status"], "body": result["body"]}


@workflow(name="UniFi Lab: Classic Device", category="UniFi Lab")
async def lab_classic_device(site_name: str, mac: str) -> dict:
    result = await _classic("GET", f"/api/s/{site_name}/stat/device/{_mac(mac)}")
    rows = (result.get("body") or {}).get("data") or []
    keep = ("state", "adopted", "adopting", "default", "provisioned_at", "last_seen", "disconnected_at",
            "upgrade_state", "cfgversion", "next_interval", "adoption_completed", "connected_at",
            "disconnection_reason", "model", "type", "locked")
    return {"status": result["status"],
            "device": [{k: r.get(k) for k in keep if k in r} for r in rows],
            "flag_keys": sorted(k for r in rows for k in r if isinstance(r.get(k), bool))}


LOAD_PREFIX = "02:4d:54:4c"


@workflow(name="UniFi Lab: Load Adopt", category="UniFi Lab")
async def lab_load_adopt(count: int, first: int = 1) -> dict:
    """Adopt load-test MACs (02:4d:54:4c:xx:xx) into default over the loopback forward.

    Point the forward at a restored, isolated console only (tools/checkpoint.py restore).
    """
    if not 1 <= count <= 1000 or not 1 <= first <= 65535 - count:
        raise ValueError("count 1-1000")
    statuses: dict[int, int] = {}
    for i in range(first, first + count):
        mac = f"{LOAD_PREFIX}:{i >> 8 & 0xFF:02x}:{i & 0xFF:02x}"
        result = await _classic("POST", "/api/s/default/cmd/devmgr", {"cmd": "adopt", "mac": mac})
        body = result.get("body")
        msg = (body.get("meta") or {}).get("msg") if isinstance(body, dict) else None
        key = f'{result["status"]} {msg or ""}'.strip()
        statuses[key] = statuses.get(key, 0) + 1
    return {"requested": count, "statuses": statuses}


@workflow(name="UniFi Lab: Load Summary", category="UniFi Lab")
async def lab_load_summary() -> dict:
    """Count load-test devices in default by state. 1 is connected, 0 disconnected."""
    result = await _classic("GET", "/api/s/default/stat/device-basic")
    rows = [r for r in ((result.get("body") or {}).get("data") or [])
            if str(r.get("mac", "")).startswith(LOAD_PREFIX)]
    states: dict[str, int] = {}
    for r in rows:
        key = f"adopted={r.get('adopted')} state={r.get('state')}"
        states[key] = states.get(key, 0) + 1
    return {"status": result["status"], "devices": len(rows), "states": states}
