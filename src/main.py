import argparse
import asyncio
import inspect
import json
import locale
import logging
import math
import os
import random
import signal
import socket
import sys
import threading
import time
import uuid
import webbrowser
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any, Coroutine, Dict, List, Optional, Tuple, TypeVar, Union

import requests
from flask import Flask, Response, jsonify, render_template, request
from pymobiledevice3.exceptions import AlreadyMountedError, DeviceHasPasscodeSetError
from pymobiledevice3.lockdown import create_using_mobdev2, create_using_usbmux
from pymobiledevice3.remote.rsd_tunnel import PreferredRsdTunnel
from pymobiledevice3.services.amfi import AmfiService
from pymobiledevice3.services.dvt.instruments.dvt_provider import DvtProvider
from pymobiledevice3.services.dvt.instruments.location_simulation import LocationSimulation
from pymobiledevice3.services.mobile_image_mounter import auto_mount
from pymobiledevice3.usbmux import list_devices

T = TypeVar("T")

APP_NAME: str = "TravelPear"
APP_VERSION_NUMBER: str = "1.0.1"
APP_VERSION_TYPE: str = "foss"
DEFAULT_PORT: int = 54321
KEEPALIVE_INTERVAL_SECONDS: float = 5.0
ROUTE_TICK_SECONDS: float = 0.5
TUNNEL_OPEN_TIMEOUT_SECONDS: float = 20.0
CORO_TIMEOUT_SECONDS: float = 90.0
EARTH_RADIUS_METERS: float = 6371000.0
MAX_RECENTS: int = 25
STATE_DIR: Path = Path.home() / ".travelpear"
STATE_FILE: Path = STATE_DIR / "state.json"
LEGACY_STATE_FILE: Path = Path.home() / ".geoport" / "state.json"

PLATFORM_MAP: Dict[str, str] = {
    "win32": "Windows",
    "linux": "Linux",
    "darwin": "MacOS",
}

STATE: Dict[str, Any] = {
    "loop": None,
    "udid": None,
    "device_name": None,
    "conn_type": None,
    "ios_version": None,
    "wifihost": None,
    "cli_udid": None,
    "location": None,
    "live_location": None,
    "mode": "idle",
    "jitter_m": 0.0,
    "route": {
        "active": False,
        "paused": False,
        "speed_kmh": 12.0,
        "loop": False,
        "progress": 0.0,
        "total_m": 0.0,
        "traveled_m": 0.0,
        "waypoints": [],
    },
    "sessions": {},
    "storage_lock": threading.Lock(),
}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    handlers=[logging.StreamHandler()],
)

logger: logging.Logger = logging.getLogger(APP_NAME)

logging.getLogger("werkzeug").disabled = True

app: Flask = Flask(__name__)

app.config["TEMPLATES_AUTO_RELOAD"] = True

app.jinja_env.auto_reload = True


def parse_cli_args() -> argparse.Namespace:
    parser: argparse.ArgumentParser = argparse.ArgumentParser(prog=APP_NAME)

    parser.add_argument("--no-browser", action="store_true")

    parser.add_argument("--port", type=int, default=None)

    parser.add_argument("--wifihost", type=str, default=None)

    parser.add_argument("--udid", type=str, default=None)

    return parser.parse_args()


def get_platform_name() -> str:
    return PLATFORM_MAP.get(sys.platform, "Unknown")


def get_user_country() -> str:
    try:
        user_locale, _ = locale.getlocale()

        return user_locale.split("_")[-1] if user_locale else "US"

    except Exception:
        return "US"


def is_ios_17_or_greater(version_string: Optional[str]) -> bool:
    if not version_string:
        return False

    try:
        return int(version_string.split(".")[0]) >= 17

    except (ValueError, IndexError):
        return False


def normalize_connection_type(conn_type: Optional[str]) -> Optional[str]:
    if conn_type in {"Wifi", "Network"}:
        return "Network"

    if conn_type == "USB":
        return "USB"

    return None


def default_storage() -> Dict[str, Any]:
    return {
        "bookmarks": [],
        "recents": [],
        "routes": [],
    }


def load_storage() -> Dict[str, Any]:
    with STATE["storage_lock"]:
        source_file: Optional[Path] = (
            STATE_FILE
            if STATE_FILE.exists()
            else (LEGACY_STATE_FILE if LEGACY_STATE_FILE.exists() else None)
        )

        if source_file is None:
            return default_storage()

        try:
            raw: Dict[str, Any] = json.loads(source_file.read_text(encoding="utf-8"))

            return {
                "bookmarks": list(raw.get("bookmarks", [])),
                "recents": list(raw.get("recents", [])),
                "routes": list(raw.get("routes", [])),
            }

        except Exception as exc:
            logger.warning(f"Failed to read storage file: {exc}")

            return default_storage()


def save_storage(data: Dict[str, Any]) -> None:
    with STATE["storage_lock"]:
        STATE_DIR.mkdir(parents=True, exist_ok=True)

        tmp_file: Path = STATE_FILE.with_suffix(".tmp")

        tmp_file.write_text(json.dumps(data, indent=2), encoding="utf-8")

        os.replace(tmp_file, STATE_FILE)


def record_recent_location(lat: float, lng: float, label: Optional[str] = None) -> None:
    data: Dict[str, Any] = load_storage()

    recents: List[Dict[str, Any]] = [
        item
        for item in data["recents"]
        if not (
            abs(float(item.get("lat", 0.0)) - lat) < 0.0002
            and abs(float(item.get("lng", 0.0)) - lng) < 0.0002
        )
    ]

    entry: Dict[str, Any] = {
        "id": uuid.uuid4().hex[:10],
        "name": label or f"{lat:.5f}, {lng:.5f}",
        "lat": round(lat, 6),
        "lng": round(lng, 6),
        "timestamp": int(time.time()),
    }

    data["recents"] = [entry, *recents][:MAX_RECENTS]

    save_storage(data)


def haversine_meters(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    phi1: float = math.radians(lat1)

    phi2: float = math.radians(lat2)

    d_phi: float = math.radians(lat2 - lat1)

    d_lambda: float = math.radians(lng2 - lng1)

    a: float = (
        math.sin(d_phi / 2.0) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(d_lambda / 2.0) ** 2
    )

    c: float = 2.0 * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))

    return EARTH_RADIUS_METERS * c


def offset_coordinates(
    lat: float,
    lng: float,
    distance_m: float,
    bearing_deg: float,
) -> Tuple[float, float]:
    if distance_m == 0.0:
        return lat, lng

    bearing_rad: float = math.radians(bearing_deg)

    lat_rad: float = math.radians(lat)

    d_north: float = distance_m * math.cos(bearing_rad)

    d_east: float = distance_m * math.sin(bearing_rad)

    d_lat: float = d_north / EARTH_RADIUS_METERS

    cos_lat: float = max(0.0001, math.cos(lat_rad))

    d_lng: float = d_east / (EARTH_RADIUS_METERS * cos_lat)

    new_lat: float = max(-89.999, min(89.999, lat + math.degrees(d_lat)))

    new_lng: float = ((lng + math.degrees(d_lng) + 180.0) % 360.0) - 180.0

    return new_lat, new_lng


def apply_jitter(lat: float, lng: float, jitter_m: float) -> Tuple[float, float]:
    if jitter_m <= 0.0:
        return lat, lng

    radius: float = random.uniform(0.0, jitter_m)

    bearing: float = random.uniform(0.0, 360.0)

    return offset_coordinates(lat, lng, radius, bearing)


def start_async_loop() -> asyncio.AbstractEventLoop:
    loop: asyncio.AbstractEventLoop = asyncio.new_event_loop()

    thread: threading.Thread = threading.Thread(
        target=loop.run_forever,
        daemon=True,
    )

    thread.start()

    return loop


def run_coro(coro: Coroutine[Any, Any, T], timeout: float = CORO_TIMEOUT_SECONDS) -> T:
    loop: asyncio.AbstractEventLoop = STATE["loop"]

    future = asyncio.run_coroutine_threadsafe(coro, loop)

    return future.result(timeout=timeout)


async def maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value

    return value


async def enter_context(stack: AsyncExitStack, resource: Any) -> Any:
    if hasattr(resource, "__aenter__"):
        return await stack.enter_async_context(resource)

    if hasattr(resource, "__enter__"):
        return stack.enter_context(resource)

    return resource


async def read_developer_mode_status(lockdown: Any) -> bool:
    if (getter := getattr(lockdown, "get_developer_mode_status", None)) is not None:
        return bool(await maybe_await(getter()))

    return bool(await maybe_await(getattr(lockdown, "developer_mode_status", False)))


async def ensure_wifi_connections_enabled(lockdown: Any) -> bool:
    try:
        if (getter := getattr(lockdown, "get_enable_wifi_connections", None)) is not None:
            current: bool = bool(await maybe_await(getter()))

        else:
            current = bool(await maybe_await(getattr(lockdown, "enable_wifi_connections", False)))

        if not current:
            if (setter := getattr(lockdown, "set_enable_wifi_connections", None)) is not None:
                await maybe_await(setter(True))

            else:
                lockdown.enable_wifi_connections = True

            return True

        return current

    except Exception:
        return False


async def open_lockdown(
    udid: Optional[str],
    conn_type: Optional[str] = None,
    wifihost: Optional[str] = None,
) -> Any:
    if wifihost:
        return await maybe_await(create_using_mobdev2(hostname=wifihost))

    normalized: Optional[str] = normalize_connection_type(conn_type)

    return await maybe_await(
        create_using_usbmux(
            serial=udid,
            connection_type=normalized,
            autopair=True,
        )
    )


async def open_rsd_tunnel(stack: AsyncExitStack, udid: str) -> Any:
    modes: List[bool] = [True, False] if sys.platform == "darwin" else [False]

    last_exc: Optional[Exception] = None

    for prefer_native in modes:
        mode_label: str = "native-remoted" if prefer_native else "userspace"

        logger.info(f"Opening RSD tunnel ({mode_label}) for {udid}")

        try:
            tunnel: Any = PreferredRsdTunnel(serial=udid, prefer_native=prefer_native)

            provider: Any = await asyncio.wait_for(
                enter_context(stack, tunnel),
                timeout=TUNNEL_OPEN_TIMEOUT_SECONDS,
            )

            logger.info(f"RSD tunnel established ({mode_label}) for {udid}")

            return provider

        except Exception as exc:
            last_exc = exc

            logger.warning(f"RSD tunnel failed ({mode_label}) for {udid}: {exc}")

    raise RuntimeError(f"Unable to open RSD tunnel for {udid}: {last_exc}") from last_exc


async def mount_ddi_on_provider_async(provider: Any) -> None:
    try:
        logger.info("Mounting Developer Disk Image / Cryptex1 DDI")

        await maybe_await(auto_mount(provider))

        logger.info("Developer Disk Image mounted")

    except AlreadyMountedError:
        logger.info("Developer Disk Image already mounted")


async def list_connected_devices_async(
    wifihost: Optional[str],
    cli_udid: Optional[str],
) -> Dict[str, Dict[str, List[Dict[str, Any]]]]:
    connected_devices: Dict[str, Dict[str, List[Dict[str, Any]]]] = {}

    user_country: str = get_user_country()

    if wifihost:
        lockdown: Any = await open_lockdown(udid=cli_udid, wifihost=wifihost)

        async with lockdown:
            wifi_state: bool = await ensure_wifi_connections_enabled(lockdown)

            device_udid: str = cli_udid or str(getattr(lockdown, "udid", wifihost))

            info: Dict[str, Any] = {
                **lockdown.short_info,
                "wifiState": wifi_state,
                "userLocale": user_country,
                "ConnectionType": "Network",
            }

            connected_devices.setdefault(device_udid, {}).setdefault("Manual Wifi", []).append(info)

    raw_devices: List[Any] = await maybe_await(list_devices())

    for device in raw_devices:
        device_udid = str(device.serial)

        raw_conn: str = str(device.connection_type)

        try:
            lockdown = await open_lockdown(udid=device_udid, conn_type=raw_conn)

            async with lockdown:
                wifi_state = await ensure_wifi_connections_enabled(lockdown)

                info = {
                    **lockdown.short_info,
                    "wifiState": wifi_state,
                    "userLocale": user_country,
                }

                label: str = "Wifi" if raw_conn == "Network" else raw_conn

                connected_devices.setdefault(device_udid, {}).setdefault(label, []).append(info)

        except Exception as exc:
            logger.warning(f"Skipping device {device_udid} ({raw_conn}): {exc}")

    return connected_devices


async def check_developer_mode_async(
    udid: str,
    conn_type: Optional[str],
    wifihost: Optional[str],
) -> bool:
    use_wifi: Optional[str] = wifihost if conn_type in {"Manual", "Manual Wifi"} else None

    lockdown: Any = await open_lockdown(udid=udid, conn_type=conn_type, wifihost=use_wifi)

    async with lockdown:
        return await read_developer_mode_status(lockdown)


async def mount_ddi_async(
    udid: Optional[str],
    conn_type: Optional[str] = None,
    ios_version: Optional[str] = None,
    wifihost: Optional[str] = None,
) -> None:
    if udid and is_ios_17_or_greater(ios_version):
        async with AsyncExitStack() as stack:
            provider: Any = await open_rsd_tunnel(stack, udid)

            await mount_ddi_on_provider_async(provider)

        return

    use_wifi: Optional[str] = wifihost if conn_type in {"Manual", "Manual Wifi"} else None

    lockdown: Any = await open_lockdown(udid=udid, conn_type=conn_type, wifihost=use_wifi)

    async with lockdown:
        await mount_ddi_on_provider_async(lockdown)


async def enable_developer_mode_async(
    udid: str,
    conn_type: Optional[str],
    wifihost: Optional[str],
) -> Tuple[bool, Optional[str]]:
    use_wifi: Optional[str] = wifihost if conn_type in {"Manual", "Manual Wifi"} else None

    lockdown: Any = await open_lockdown(udid=udid, conn_type=conn_type, wifihost=use_wifi)

    try:
        async with lockdown:
            async with AsyncExitStack() as stack:
                amfi: Any = await enter_context(stack, AmfiService(lockdown))

                await maybe_await(amfi.enable_developer_mode())

        return True, None

    except DeviceHasPasscodeSetError:
        return (
            False,
            "Device has a passcode set. Temporarily disable passcode or enable Developer Mode in Settings -> Privacy & Security -> Developer Mode.",
        )


async def cancel_session_tasks_async(session: Dict[str, Any]) -> None:
    for task_key in ("keepalive_task", "route_task"):
        if (task := session.get(task_key)) is not None:
            task.cancel()

            try:
                await task

            except asyncio.CancelledError:
                pass

            session[task_key] = None


async def close_session_async(session_key: Tuple[str, str]) -> None:
    session: Optional[Dict[str, Any]] = STATE["sessions"].pop(session_key, None)

    if session is None:
        return

    await cancel_session_tasks_async(session)

    if (stack := session.get("stack")) is not None:
        try:
            await stack.aclose()

        except Exception as exc:
            logger.warning(f"Session teardown warning for {session_key}: {exc}")

    STATE["mode"] = "idle"

    STATE["live_location"] = None

    STATE["route"]["active"] = False

    STATE["route"]["paused"] = False


async def close_all_sessions_async() -> None:
    keys: List[Tuple[str, str]] = list(STATE["sessions"].keys())

    for key in keys:
        await close_session_async(key)


async def open_dvt_and_simulation_async(stack: AsyncExitStack, provider: Any) -> Tuple[Any, Any]:
    try:
        dvt: Any = await enter_context(stack, DvtProvider(provider))

        sim: Any = await enter_context(stack, LocationSimulation(dvt))

        return dvt, sim

    except Exception as first_exc:
        logger.warning(f"Initial DVT open failed ({first_exc}); mounting DDI over active provider")

        await mount_ddi_on_provider_async(provider)

        dvt = await enter_context(stack, DvtProvider(provider))

        sim = await enter_context(stack, LocationSimulation(dvt))

        return dvt, sim


async def open_device_session_async(
    udid: str,
    conn_type: str,
    ios_version: str,
    wifihost: Optional[str],
) -> Dict[str, Any]:
    session_key: Tuple[str, str] = (udid, conn_type)

    if (existing := STATE["sessions"].get(session_key)) is not None:
        return existing

    await close_all_sessions_async()

    stack: AsyncExitStack = AsyncExitStack()

    try:
        if is_ios_17_or_greater(ios_version):
            provider: Any = await open_rsd_tunnel(stack, udid)

            service_addr: Any = getattr(getattr(provider, "service", None), "address", None)

            host: str = str(service_addr[0]) if isinstance(service_addr, tuple) else "userspace"

            port: str = str(service_addr[1]) if isinstance(service_addr, tuple) else udid

        else:
            use_wifi: Optional[str] = wifihost if conn_type in {"Manual", "Manual Wifi"} else None

            lockdown: Any = await open_lockdown(udid=udid, conn_type=conn_type, wifihost=use_wifi)

            provider = await enter_context(stack, lockdown)

            host = ios_version

            port = udid

        dvt, sim = await open_dvt_and_simulation_async(stack, provider)

        session: Dict[str, Any] = {
            "stack": stack,
            "provider": provider,
            "dvt": dvt,
            "sim": sim,
            "sim_lock": asyncio.Lock(),
            "host": host,
            "port": port,
            "keepalive_task": None,
            "route_task": None,
        }

        STATE["sessions"][session_key] = session

        return session

    except Exception:
        await stack.aclose()

        raise


async def get_or_open_active_session_async() -> Dict[str, Any]:
    udid: Optional[str] = STATE["udid"]

    conn_type: Optional[str] = STATE["conn_type"]

    ios_version: Optional[str] = STATE["ios_version"]

    if not udid or not conn_type or not ios_version:
        raise RuntimeError("No active device connected")

    session_key: Tuple[str, str] = (udid, conn_type)

    if (session := STATE["sessions"].get(session_key)) is not None:
        return session

    return await open_device_session_async(
        udid=udid,
        conn_type=conn_type,
        ios_version=ios_version,
        wifihost=STATE["wifihost"],
    )


async def emit_coordinate_async(session: Dict[str, Any], latitude: float, longitude: float) -> None:
    async with session["sim_lock"]:
        await maybe_await(session["sim"].set(latitude, longitude))

    STATE["live_location"] = [round(latitude, 6), round(longitude, 6)]


async def location_keepalive_loop(session: Dict[str, Any], latitude: float, longitude: float) -> None:
    while True:
        await asyncio.sleep(KEEPALIVE_INTERVAL_SECONDS)

        jitter_m: float = float(STATE.get("jitter_m", 0.0))

        lat, lng = apply_jitter(latitude, longitude, jitter_m)

        await emit_coordinate_async(session, lat, lng)


async def set_location_async(
    latitude: float,
    longitude: float,
    jitter_m: Optional[float] = None,
    label: Optional[str] = None,
    record_history: bool = True,
) -> None:
    session: Dict[str, Any] = await get_or_open_active_session_async()

    await cancel_session_tasks_async(session)

    if jitter_m is not None:
        STATE["jitter_m"] = max(0.0, float(jitter_m))

    STATE["location"] = (latitude, longitude)

    STATE["mode"] = "static"

    STATE["route"]["active"] = False

    STATE["route"]["paused"] = False

    await emit_coordinate_async(session, latitude, longitude)

    if record_history:
        record_recent_location(latitude, longitude, label)

    session["keepalive_task"] = asyncio.create_task(
        location_keepalive_loop(session, latitude, longitude)
    )


async def route_playback_loop(
    session: Dict[str, Any],
    waypoints: List[Tuple[float, float]],
    loop_route: bool,
) -> None:
    segments: List[Tuple[Tuple[float, float], Tuple[float, float], float]] = [
        (waypoints[idx], waypoints[idx + 1], haversine_meters(*waypoints[idx], *waypoints[idx + 1]))
        for idx in range(len(waypoints) - 1)
    ]

    total_m: float = sum(seg[2] for seg in segments)

    STATE["route"]["total_m"] = round(total_m, 1)

    if total_m <= 0.0:
        await emit_coordinate_async(session, waypoints[0][0], waypoints[0][1])

        return

    traveled_m: float = 0.0

    await emit_coordinate_async(session, waypoints[0][0], waypoints[0][1])

    while True:
        await asyncio.sleep(ROUTE_TICK_SECONDS)

        if STATE["route"]["paused"]:
            continue

        speed_mps: float = max(0.2, float(STATE["route"]["speed_kmh"]) / 3.6)

        traveled_m += speed_mps * ROUTE_TICK_SECONDS

        if traveled_m >= total_m:
            if loop_route:
                traveled_m = traveled_m % total_m

            else:
                end_lat, end_lng = waypoints[-1]

                STATE["route"]["traveled_m"] = round(total_m, 1)

                STATE["route"]["progress"] = 1.0

                STATE["route"]["active"] = False

                STATE["mode"] = "static"

                STATE["location"] = (end_lat, end_lng)

                await emit_coordinate_async(session, end_lat, end_lng)

                session["keepalive_task"] = asyncio.create_task(
                    location_keepalive_loop(session, end_lat, end_lng)
                )

                return

        acc: float = 0.0

        cur_lat, cur_lng = waypoints[0]

        for start_pt, end_pt, seg_m in segments:
            if seg_m > 0.0 and acc + seg_m >= traveled_m:
                ratio: float = (traveled_m - acc) / seg_m

                cur_lat = start_pt[0] + (end_pt[0] - start_pt[0]) * ratio

                cur_lng = start_pt[1] + (end_pt[1] - start_pt[1]) * ratio

                break

            acc += seg_m

        STATE["route"]["traveled_m"] = round(traveled_m, 1)

        STATE["route"]["progress"] = round(min(1.0, traveled_m / total_m), 4)

        STATE["location"] = (cur_lat, cur_lng)

        jitter_m: float = float(STATE.get("jitter_m", 0.0))

        emit_lat, emit_lng = apply_jitter(cur_lat, cur_lng, jitter_m)

        await emit_coordinate_async(session, emit_lat, emit_lng)


async def start_route_async(
    waypoints: List[Tuple[float, float]],
    speed_kmh: float,
    loop_route: bool,
    jitter_m: Optional[float] = None,
) -> None:
    if len(waypoints) < 2:
        raise ValueError("Route requires at least 2 waypoints")

    session: Dict[str, Any] = await get_or_open_active_session_async()

    await cancel_session_tasks_async(session)

    if jitter_m is not None:
        STATE["jitter_m"] = max(0.0, float(jitter_m))

    STATE["mode"] = "route"

    STATE["route"] = {
        "active": True,
        "paused": False,
        "speed_kmh": max(0.5, float(speed_kmh)),
        "loop": bool(loop_route),
        "progress": 0.0,
        "total_m": 0.0,
        "traveled_m": 0.0,
        "waypoints": [[round(lat, 6), round(lng, 6)] for lat, lng in waypoints],
    }

    session["route_task"] = asyncio.create_task(
        route_playback_loop(session, waypoints, bool(loop_route))
    )


async def stop_route_async() -> None:
    udid: Optional[str] = STATE["udid"]

    conn_type: Optional[str] = STATE["conn_type"]

    if not udid or not conn_type:
        return

    if (session := STATE["sessions"].get((udid, conn_type))) is None:
        return

    if (route_task := session.get("route_task")) is not None:
        route_task.cancel()

        try:
            await route_task

        except asyncio.CancelledError:
            pass

        session["route_task"] = None

    STATE["route"]["active"] = False

    STATE["route"]["paused"] = False

    if (coords := STATE.get("location")) is not None:
        STATE["mode"] = "static"

        session["keepalive_task"] = asyncio.create_task(
            location_keepalive_loop(session, coords[0], coords[1])
        )


async def nudge_location_async(bearing_deg: float, distance_m: float) -> Tuple[float, float]:
    base: Optional[Tuple[float, float]] = STATE.get("location")

    if base is None:
        raise RuntimeError("Set an initial location before nudging")

    new_lat, new_lng = offset_coordinates(base[0], base[1], distance_m, bearing_deg)

    await set_location_async(new_lat, new_lng, record_history=False)

    return new_lat, new_lng


async def stop_location_async() -> None:
    udid: Optional[str] = STATE["udid"]

    conn_type: Optional[str] = STATE["conn_type"]

    if not udid or not conn_type:
        return

    session_key: Tuple[str, str] = (udid, conn_type)

    if (session := STATE["sessions"].get(session_key)) is None:
        return

    await cancel_session_tasks_async(session)

    async with session["sim_lock"]:
        await maybe_await(session["sim"].clear())

    STATE["mode"] = "idle"

    STATE["live_location"] = None

    STATE["route"]["active"] = False

    STATE["route"]["paused"] = False


def http_headers() -> Dict[str, str]:
    return {
        "User-Agent": f"{APP_NAME}/{APP_VERSION_NUMBER}",
        "Accept": "application/json",
    }


def normalize_bbox(
    south: float,
    west: float,
    north: float,
    east: float,
) -> Optional[List[float]]:
    s_val: float = min(south, north)

    n_val: float = max(south, north)

    w_val: float = min(west, east)

    e_val: float = max(west, east)

    if abs(n_val - s_val) < 1e-6 and abs(e_val - w_val) < 1e-6:
        return None

    return [round(s_val, 6), round(w_val, 6), round(n_val, 6), round(e_val, 6)]


def format_photon_label(props: Dict[str, Any]) -> str:
    street_part: str = " ".join(
        str(val) for val in (props.get("street"), props.get("housenumber")) if val
    ).strip()

    candidates: List[str] = [
        str(props.get("name") or ""),
        street_part,
        str(props.get("district") or ""),
        str(
            props.get("city")
            or props.get("town")
            or props.get("village")
            or props.get("county")
            or ""
        ),
        str(props.get("state") or ""),
        str(props.get("country") or ""),
    ]

    parts: List[str] = []

    for item in candidates:
        cleaned: str = item.strip()

        if cleaned and cleaned not in parts:
            parts.append(cleaned)

    return ", ".join(parts)


def search_photon(
    query: str,
    bias_lat: Optional[float],
    bias_lng: Optional[float],
) -> List[Dict[str, Any]]:
    params: Dict[str, Any] = {"q": query, "limit": 8}

    if bias_lat is not None and bias_lng is not None:
        params["lat"] = bias_lat

        params["lon"] = bias_lng

    response: requests.Response = requests.get(
        "https://photon.komoot.io/api/",
        params=params,
        headers=http_headers(),
        timeout=6.0,
    )

    response.raise_for_status()

    payload: Dict[str, Any] = response.json()

    results: List[Dict[str, Any]] = []

    for feature in payload.get("features", []):
        coords: List[Any] = feature.get("geometry", {}).get("coordinates", [])

        if len(coords) < 2:
            continue

        props: Dict[str, Any] = feature.get("properties", {})

        lng_val: float = float(coords[0])

        lat_val: float = float(coords[1])

        extent: Any = props.get("extent")

        bbox: Optional[List[float]] = (
            normalize_bbox(
                float(extent[3]),
                float(extent[0]),
                float(extent[1]),
                float(extent[2]),
            )
            if isinstance(extent, list) and len(extent) == 4
            else None
        )

        label: str = format_photon_label(props) or f"{lat_val:.5f}, {lng_val:.5f}"

        place_type: str = str(props.get("type") or props.get("osm_value") or "").lower()

        results.append(
            {
                "name": label,
                "lat": lat_val,
                "lng": lng_val,
                "type": place_type,
                "osm_key": str(props.get("osm_key") or "").lower(),
                "osm_value": str(props.get("osm_value") or "").lower(),
                "bbox": bbox,
            }
        )

    return results


def search_nominatim(query: str) -> List[Dict[str, Any]]:
    response: requests.Response = requests.get(
        "https://nominatim.openstreetmap.org/search",
        params={"q": query, "format": "json", "limit": 8, "addressdetails": 1},
        headers=http_headers(),
        timeout=6.0,
    )

    response.raise_for_status()

    items: List[Dict[str, Any]] = response.json()

    results: List[Dict[str, Any]] = []

    for item in items:
        if "lat" not in item or "lon" not in item:
            continue

        raw_bb: Any = item.get("boundingbox")

        bbox: Optional[List[float]] = (
            normalize_bbox(
                float(raw_bb[0]),
                float(raw_bb[2]),
                float(raw_bb[1]),
                float(raw_bb[3]),
            )
            if isinstance(raw_bb, list) and len(raw_bb) == 4
            else None
        )

        results.append(
            {
                "name": str(item.get("display_name", "")),
                "lat": float(item["lat"]),
                "lng": float(item["lon"]),
                "type": str(item.get("addresstype") or item.get("type") or "").lower(),
                "osm_key": str(item.get("class") or "").lower(),
                "osm_value": str(item.get("type") or "").lower(),
                "bbox": bbox,
            }
        )

    return results


def reverse_geocode(lat: float, lng: float) -> str:
    try:
        response: requests.Response = requests.get(
            "https://photon.komoot.io/reverse",
            params={"lat": lat, "lon": lng},
            headers=http_headers(),
            timeout=5.0,
        )

        response.raise_for_status()

        features: List[Dict[str, Any]] = response.json().get("features", [])

        if features and (label := format_photon_label(features[0].get("properties", {}))):
            return label

    except Exception:
        pass

    try:
        response = requests.get(
            "https://nominatim.openstreetmap.org/reverse",
            params={"lat": lat, "lon": lng, "format": "json"},
            headers=http_headers(),
            timeout=5.0,
        )

        response.raise_for_status()

        return str(response.json().get("display_name", ""))

    except Exception:
        return ""


def is_port_in_use(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        return sock.connect_ex(("127.0.0.1", port)) == 0


def select_listening_port(requested_port: Optional[int]) -> int:
    chosen_port: int = requested_port if requested_port is not None else DEFAULT_PORT

    while is_port_in_use(chosen_port):
        chosen_port = random.randint(49215, 65535)

    logger.info(f"{APP_NAME} serving at http://127.0.0.1:{chosen_port}")

    return chosen_port


def open_browser_delayed(port: int) -> None:
    time.sleep(1.5)

    webbrowser.open(f"http://127.0.0.1:{port}")


def shutdown_process() -> None:
    try:
        run_coro(stop_location_async(), timeout=5.0)

    except Exception:
        pass

    try:
        run_coro(close_all_sessions_async(), timeout=5.0)

    except Exception:
        pass

    if (loop := STATE.get("loop")) is not None:
        loop.call_soon_threadsafe(loop.stop)

    os.kill(os.getpid(), signal.SIGINT)


@app.route("/")
def index() -> Response:
    user_locale: str = get_user_country()

    html: str = render_template(
        "map.html",
        app_name=APP_NAME,
        version_message=None,
        github_broadcast=None,
        user_locale=user_locale,
        app_version_num=APP_VERSION_NUMBER,
        app_version_type=APP_VERSION_TYPE,
        error_message=None,
        current_platform=get_platform_name(),
        sudo_message="",
    )

    resp: Response = app.make_response(html)

    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"

    return resp


@app.route("/api/status")
def api_status_route() -> Response:
    udid: Optional[str] = STATE["udid"]

    conn_type: Optional[str] = STATE["conn_type"]

    session: Optional[Dict[str, Any]] = (
        STATE["sessions"].get((udid, conn_type)) if udid and conn_type else None
    )

    return jsonify(
        {
            "app": APP_NAME,
            "version": APP_VERSION_NUMBER,
            "connected": session is not None,
            "device": {
                "udid": udid,
                "name": STATE["device_name"],
                "conn_type": conn_type,
                "ios_version": STATE["ios_version"],
                "host": session["host"] if session else None,
                "port": session["port"] if session else None,
            },
            "mode": STATE["mode"],
            "location": list(STATE["location"]) if STATE["location"] else None,
            "live_location": STATE["live_location"],
            "jitter_m": STATE["jitter_m"],
            "route": STATE["route"],
        }
    )


@app.route("/api/bookmarks", methods=["GET", "POST"])
def api_bookmarks_route() -> Response:
    if request.method == "GET":
        return jsonify(load_storage())

    payload: Dict[str, Any] = request.get_json(silent=True) or {}

    try:
        lat: float = float(payload["lat"])

        lng: float = float(payload["lng"])

    except (KeyError, TypeError, ValueError) as exc:
        return jsonify({"error": f"Invalid coordinates: {exc}"})

    name: str = str(payload.get("name") or f"{lat:.5f}, {lng:.5f}").strip()

    tag: str = str(payload.get("tag") or "Pinned").strip() or "Pinned"

    bookmark_id: str = str(payload.get("id") or uuid.uuid4().hex[:10])

    data: Dict[str, Any] = load_storage()

    entry: Dict[str, Any] = {
        "id": bookmark_id,
        "name": name,
        "lat": round(lat, 6),
        "lng": round(lng, 6),
        "tag": tag,
        "created_at": int(time.time()),
    }

    existing_idx: Optional[int] = next(
        (idx for idx, item in enumerate(data["bookmarks"]) if item.get("id") == bookmark_id),
        None,
    )

    if existing_idx is not None:
        data["bookmarks"][existing_idx] = entry

    else:
        data["bookmarks"].insert(0, entry)

    save_storage(data)

    return jsonify({"bookmark": entry, "bookmarks": data["bookmarks"]})


@app.route("/api/bookmarks/<bookmark_id>", methods=["DELETE"])
def api_delete_bookmark_route(bookmark_id: str) -> Response:
    data: Dict[str, Any] = load_storage()

    data["bookmarks"] = [item for item in data["bookmarks"] if item.get("id") != bookmark_id]

    save_storage(data)

    return jsonify({"success": True, "bookmarks": data["bookmarks"]})


@app.route("/api/bookmarks/import", methods=["POST"])
def api_import_bookmarks_route() -> Response:
    payload: Dict[str, Any] = request.get_json(silent=True) or {}

    incoming: List[Dict[str, Any]] = payload.get("bookmarks", [])

    if not isinstance(incoming, list):
        return jsonify({"error": "Invalid bookmarks payload"})

    data: Dict[str, Any] = load_storage()

    added: int = 0

    for item in incoming:
        try:
            lat: float = float(item["lat"])

            lng: float = float(item["lng"])

            entry: Dict[str, Any] = {
                "id": str(item.get("id") or uuid.uuid4().hex[:10]),
                "name": str(item.get("name") or f"{lat:.5f}, {lng:.5f}").strip(),
                "lat": round(lat, 6),
                "lng": round(lng, 6),
                "tag": str(item.get("tag") or "Imported").strip() or "Imported",
                "created_at": int(item.get("created_at") or time.time()),
            }

            data["bookmarks"].append(entry)

            added += 1

        except (KeyError, TypeError, ValueError):
            continue

    save_storage(data)

    return jsonify({"added": added, "bookmarks": data["bookmarks"]})


@app.route("/api/recents/clear", methods=["POST"])
def api_clear_recents_route() -> Response:
    data: Dict[str, Any] = load_storage()

    data["recents"] = []

    save_storage(data)

    return jsonify({"success": True})


@app.route("/api/routes", methods=["POST"])
def api_save_route() -> Response:
    payload: Dict[str, Any] = request.get_json(silent=True) or {}

    raw_points: List[Any] = payload.get("waypoints", [])

    if not isinstance(raw_points, list) or len(raw_points) < 2:
        return jsonify({"error": "Route must contain at least 2 waypoints"})

    waypoints: List[List[float]] = [
        [round(float(pt[0]), 6), round(float(pt[1]), 6)] for pt in raw_points
    ]

    total_m: float = sum(
        haversine_meters(waypoints[i][0], waypoints[i][1], waypoints[i + 1][0], waypoints[i + 1][1])
        for i in range(len(waypoints) - 1)
    )

    entry: Dict[str, Any] = {
        "id": str(payload.get("id") or uuid.uuid4().hex[:10]),
        "name": str(payload.get("name") or f"Route ({len(waypoints)} pts)").strip(),
        "waypoints": waypoints,
        "distance_m": round(total_m, 1),
        "speed_kmh": float(payload.get("speed_kmh", 12.0)),
        "created_at": int(time.time()),
    }

    data: Dict[str, Any] = load_storage()

    data["routes"].insert(0, entry)

    save_storage(data)

    return jsonify({"route": entry, "routes": data["routes"]})


@app.route("/api/routes/<route_id>", methods=["DELETE"])
def api_delete_route(route_id: str) -> Response:
    data: Dict[str, Any] = load_storage()

    data["routes"] = [item for item in data["routes"] if item.get("id") != route_id]

    save_storage(data)

    return jsonify({"success": True, "routes": data["routes"]})


@app.route("/api/route/start", methods=["POST"])
def api_route_start() -> Response:
    try:
        payload: Dict[str, Any] = request.get_json(silent=True) or {}

        raw_points: List[Any] = payload.get("waypoints", [])

        waypoints: List[Tuple[float, float]] = [
            (float(pt[0]), float(pt[1])) for pt in raw_points
        ]

        speed_kmh: float = float(payload.get("speed_kmh", 12.0))

        loop_route: bool = bool(payload.get("loop", False))

        jitter_m: Optional[float] = (
            float(payload["jitter_m"]) if payload.get("jitter_m") is not None else None
        )

        run_coro(start_route_async(waypoints, speed_kmh, loop_route, jitter_m))

        return jsonify({"success": True, "route": STATE["route"]})

    except Exception as exc:
        logger.exception("route start error")

        return jsonify({"error": str(exc)})


@app.route("/api/route/pause", methods=["POST"])
def api_route_pause() -> Response:
    if not STATE["route"]["active"]:
        return jsonify({"error": "No active route"})

    payload: Dict[str, Any] = request.get_json(silent=True) or {}

    if "paused" in payload:
        STATE["route"]["paused"] = bool(payload["paused"])

    else:
        STATE["route"]["paused"] = not STATE["route"]["paused"]

    return jsonify({"success": True, "paused": STATE["route"]["paused"]})


@app.route("/api/route/speed", methods=["POST"])
def api_route_speed() -> Response:
    payload: Dict[str, Any] = request.get_json(silent=True) or {}

    try:
        STATE["route"]["speed_kmh"] = max(0.5, float(payload["speed_kmh"]))

        return jsonify({"success": True, "speed_kmh": STATE["route"]["speed_kmh"]})

    except (KeyError, TypeError, ValueError) as exc:
        return jsonify({"error": f"Invalid speed: {exc}"})


@app.route("/api/route/stop", methods=["POST"])
def api_route_stop() -> Response:
    try:
        run_coro(stop_route_async())

        return jsonify({"success": True})

    except Exception as exc:
        logger.exception("route stop error")

        return jsonify({"error": str(exc)})


@app.route("/api/nudge", methods=["POST"])
def api_nudge_route() -> Response:
    try:
        payload: Dict[str, Any] = request.get_json(silent=True) or {}

        bearing_deg: float = float(payload["bearing_deg"])

        distance_m: float = float(payload.get("distance_m", 15.0))

        lat, lng = run_coro(nudge_location_async(bearing_deg, distance_m))

        return jsonify({"success": True, "lat": round(lat, 6), "lng": round(lng, 6)})

    except Exception as exc:
        logger.exception("nudge error")

        return jsonify({"error": str(exc)})


@app.route("/api/jitter", methods=["POST"])
def api_jitter_route() -> Response:
    payload: Dict[str, Any] = request.get_json(silent=True) or {}

    try:
        STATE["jitter_m"] = max(0.0, min(100.0, float(payload["jitter_m"])))

        return jsonify({"success": True, "jitter_m": STATE["jitter_m"]})

    except (KeyError, TypeError, ValueError) as exc:
        return jsonify({"error": f"Invalid jitter value: {exc}"})


@app.route("/api/geocode")
def api_geocode_route() -> Response:
    query: str = request.args.get("q", "").strip()

    if not query:
        return jsonify([])

    raw_lat: Optional[str] = request.args.get("lat")

    raw_lng: Optional[str] = request.args.get("lng")

    bias_lat: Optional[float] = float(raw_lat) if raw_lat else None

    bias_lng: Optional[float] = float(raw_lng) if raw_lng else None

    errors: List[str] = []

    try:
        if (photon_hits := search_photon(query, bias_lat, bias_lng)):
            return jsonify(photon_hits)

    except Exception as exc:
        logger.warning(f"Photon geocode error: {exc}")

        errors.append(str(exc))

    try:
        return jsonify(search_nominatim(query))

    except Exception as exc:
        logger.warning(f"Nominatim geocode error: {exc}")

        errors.append(str(exc))

    return jsonify({"error": "; ".join(errors) if errors else "No results"})


@app.route("/api/reverse")
def api_reverse_route() -> Response:
    try:
        lat: float = float(request.args["lat"])

        lng: float = float(request.args["lng"])

        return jsonify({"name": reverse_geocode(lat, lng)})

    except Exception:
        return jsonify({"name": ""})


@app.route("/list_devices")
def list_devices_route() -> Response:
    try:
        devices: Dict[str, Dict[str, List[Dict[str, Any]]]] = run_coro(
            list_connected_devices_async(
                wifihost=STATE["wifihost"],
                cli_udid=STATE["cli_udid"],
            )
        )

        return jsonify(devices)

    except Exception as exc:
        logger.exception("list_devices error")

        return jsonify({"error": str(exc)})


@app.route("/connect_device", methods=["POST"])
def connect_device_route() -> Response:
    try:
        payload: Dict[str, Any] = request.get_json(silent=True) or {}

        udid: Optional[str] = payload.get("udid")

        conn_type: Optional[str] = payload.get("connType")

        ios_version: Optional[str] = payload.get("ios_version")

        device_name: Optional[str] = payload.get("device_name")

        if not udid or not conn_type:
            return jsonify({"error": "Missing udid or connType"})

        if not ios_version:
            return jsonify({"error": "No iOS version present"})

        STATE["udid"] = udid

        STATE["conn_type"] = conn_type

        STATE["ios_version"] = ios_version

        STATE["device_name"] = device_name or udid

        dev_enabled: bool = run_coro(
            check_developer_mode_async(
                udid=udid,
                conn_type=conn_type,
                wifihost=STATE["wifihost"],
            )
        )

        if not dev_enabled:
            return jsonify({"developer_mode_required": "True"})

        session: Dict[str, Any] = run_coro(
            open_device_session_async(
                udid=udid,
                conn_type=conn_type,
                ios_version=ios_version,
                wifihost=STATE["wifihost"],
            )
        )

        rsd_data: List[str] = [session["host"], session["port"]]

        if not is_ios_17_or_greater(ios_version):
            return jsonify({"message": "iOS version less than 17", "rsd_data": rsd_data})

        return jsonify({"rsd_data": rsd_data})

    except Exception as exc:
        logger.exception("connect_device error")

        return jsonify({"error": str(exc)})


@app.route("/enable_developer_mode", methods=["POST"])
def enable_developer_mode_route() -> Response:
    try:
        payload: Dict[str, Any] = request.get_json(silent=True) or {}

        udid: Optional[str] = payload.get("udid") or STATE["udid"]

        if not udid:
            return jsonify({"error": "Missing udid"})

        STATE["udid"] = udid

        success, error_msg = run_coro(
            enable_developer_mode_async(
                udid=udid,
                conn_type=STATE["conn_type"],
                wifihost=STATE["wifihost"],
            )
        )

        if success:
            return jsonify({"success": True, "udid": udid})

        return jsonify({"error": error_msg})

    except Exception as exc:
        logger.exception("enable_developer_mode error")

        return jsonify({"error": str(exc)})


@app.route("/mount_developer_image", methods=["POST"])
def mount_developer_image_route() -> Union[str, Response]:
    try:
        run_coro(
            mount_ddi_async(
                udid=STATE["udid"],
                conn_type=STATE["conn_type"],
                ios_version=STATE["ios_version"],
                wifihost=STATE["wifihost"],
            )
        )

        return "Developer image mounted successfully"

    except Exception as exc:
        logger.exception("mount_developer_image error")

        return jsonify({"error": str(exc)})


@app.route("/update_location", methods=["POST"])
def update_location_route() -> Union[str, Response]:
    try:
        payload: Dict[str, Any] = request.get_json(silent=True) or {}

        lat: float = float(payload["lat"])

        lng: float = float(payload["lng"])

        STATE["location"] = (lat, lng)

        return "Location updated successfully"

    except (KeyError, TypeError, ValueError) as exc:
        return jsonify({"error": f"Invalid coordinates: {exc}"})


@app.route("/set_location", methods=["POST"])
def set_location_route() -> Union[str, Response]:
    try:
        payload: Dict[str, Any] = request.get_json(silent=True) or {}

        if "lat" in payload and "lng" in payload:
            coords: Tuple[float, float] = (float(payload["lat"]), float(payload["lng"]))

            STATE["location"] = coords

        elif (stored := STATE.get("location")) is not None:
            coords = stored

        else:
            return jsonify({"error": "No coordinates provided"})

        jitter_m: Optional[float] = (
            float(payload["jitter_m"]) if payload.get("jitter_m") is not None else None
        )

        label: Optional[str] = payload.get("label")

        run_coro(set_location_async(coords[0], coords[1], jitter_m=jitter_m, label=label))

        return jsonify({"success": True, "lat": round(coords[0], 6), "lng": round(coords[1], 6)})

    except Exception as exc:
        logger.exception("set_location error")

        return jsonify({"error": str(exc)})


@app.route("/stop_location", methods=["POST"])
def stop_location_route() -> Union[str, Response]:
    try:
        run_coro(stop_location_async())

        return jsonify({"success": True})

    except Exception as exc:
        logger.exception("stop_location error")

        return jsonify({"error": str(exc)})


@app.route("/stop_tunnel", methods=["POST"])
def stop_tunnel_route() -> Response:
    run_coro(close_all_sessions_async())

    return jsonify({"success": True, "message": "Tunnel stopped"})


@app.route("/exit", methods=["POST"])
def exit_app_route() -> Response:
    timer: threading.Timer = threading.Timer(0.25, shutdown_process)

    timer.daemon = True

    timer.start()

    return jsonify({"success": True, "message": "Server is shutting down..."})


def main() -> None:
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

    args: argparse.Namespace = parse_cli_args()

    STATE["wifihost"] = args.wifihost

    STATE["cli_udid"] = args.udid

    STATE["loop"] = start_async_loop()

    port: int = select_listening_port(args.port)

    if not args.no_browser:
        browser_thread: threading.Thread = threading.Thread(
            target=open_browser_delayed,
            args=(port,),
            daemon=True,
        )

        browser_thread.start()

    try:
        app.run(debug=False, use_reloader=False, port=port, host="127.0.0.1")

    finally:
        if (loop := STATE.get("loop")) is not None and loop.is_running():
            try:
                run_coro(close_all_sessions_async(), timeout=5.0)

            except Exception:
                pass

            loop.call_soon_threadsafe(loop.stop)


if __name__ == "__main__":
    main()
