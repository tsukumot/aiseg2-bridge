"""AiSEG2 to MQTT Integration for Home Assistant."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import math
import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import httpx
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from lxml import html

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [Platform.SENSOR]

# Regex for number extraction
_NUM = re.compile(r"([0-9]+(?:\.[0-9]+)?)")


def _norm(s: Optional[str]) -> str:
    """名前の比較用: 全角半角を揃えて空白を除く。"""
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", s or ""))


def _has_class(name: str) -> str:
    return f'contains(concat(" ", normalize-space(@class), " "), " {name} ")'


def _to_float(s: Optional[str]) -> float:
    """Convert string to float, handling Japanese characters."""
    if not s:
        return 0.0
    try:
        t = s.replace("，", ",").replace("．", ".").replace(",", "")
        m = _NUM.search(t)
        value = float(m.group(1)) if m else 0.0
        return _validate_energy_value(value, s)
    except (ValueError, TypeError) as err:
        _LOGGER.warning("Failed to parse energy value '%s': %s", s, err)
        return 0.0


def _validate_energy_value(value: float, original_str: str) -> float:
    """Validate energy values are reasonable."""
    if value < 0:
        _LOGGER.warning("Negative energy value detected: %f (from '%s')", value, original_str)
        return 0.0
    if value > 999999:  # Suspiciously large value (>999MWh per day)
        _LOGGER.warning("Suspiciously large energy value: %f (from '%s')", value, original_str)
        return 0.0
    return value


@dataclass
class AiSeg2Config:
    """Configuration for AiSEG2 client."""

    host: str
    user: str = "aiseg"
    password: str = ""
    timeout: float = 10.0


class AiSeg2Client:
    """Async client for AiSEG2 pages (Digest auth)."""

    def __init__(self, cfg: AiSeg2Config):
        """Initialize the client."""
        self._cfg = cfg
        self._client: httpx.AsyncClient | None = None

    async def _ensure_client(self):
        """Ensure the httpx client is initialized."""
        if self._client is None:
            import asyncio

            def create_client():
                return httpx.AsyncClient(
                    base_url=f"http://{self._cfg.host}",
                    timeout=self._cfg.timeout,
                    auth=httpx.DigestAuth(self._cfg.user, self._cfg.password),
                    headers={"User-Agent": "aiseg2/ha-integration"},
                )

            # Run SSL initialization in a separate thread to avoid blocking the event loop
            self._client = await asyncio.to_thread(create_client)

    async def close(self):
        """Close the HTTP client."""
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def _get_html_texts(self, path: str, xpath: str) -> List[str]:
        """Fetch HTML and extract text using XPath."""
        await self._ensure_client()
        try:
            r = await self._client.get(path)
            r.raise_for_status()
            root = html.fromstring(r.content)
            return [t for t in root.xpath(xpath) if isinstance(t, str)]
        except httpx.TimeoutException:
            _LOGGER.warning("Timeout accessing %s on %s", path, self._cfg.host)
            raise
        except httpx.ConnectError:
            _LOGGER.error("Connection failed to %s for path %s", self._cfg.host, path)
            raise
        except httpx.HTTPStatusError as err:
            if err.response.status_code == 401:
                _LOGGER.error("Authentication failed for %s (check credentials)", self._cfg.host)
            else:
                _LOGGER.error("HTTP %d error from %s%s", err.response.status_code, self._cfg.host, path)
            raise

    async def fetch_totals(self) -> Dict[str, float]:
        """Fetch today's total energy values (kWh)."""
        pages = {
            "total_use_kwh": "/page/graph/52111",
            "buy_kwh": "/page/graph/53111",
            "sell_kwh": "/page/graph/54111",
            "gen_kwh": "/page/graph/51111",
        }
        totals: Dict[str, float] = {}
        for key, path in pages.items():
            texts = await self._get_html_texts(path, '//span[@id="val_kwh"]/text()')
            totals[key] = _to_float(texts[0] if texts else None)
        return totals

    async def fetch_price_settings(self) -> Dict[str, Any]:
        """電気料金設定ページから基本料金と単価を1回で取得する。"""
        await self._ensure_client()
        try:
            r = await self._client.get("/page/setting/initial/71112")
            r.raise_for_status()
        finally:
            # 接続を閉じる(次の通信で _ensure_client が作り直す)
            await self.close()
        root = html.fromstring(r.content)

        # 基本料金（プランによって wrapper が 3 か 2）
        vals = root.xpath(
            '//div[@id="table_wrapper3" or @id="table_wrapper2"]//input[contains(@class, "input_cost")]/@value'
        )
        base_price = _to_float(f"{vals[0]}.{vals[1]}") if len(vals) >= 2 else None

        # 料金単価
        unit_prices: Dict[str, Dict[int, float]] = {}
        rows = root.xpath('//div[@id="table_wrapper5"]//tr[contains(@class, "row_data")]')
        # _LOGGER.warning("price rows: %d", len(rows))
        # _LOGGER.warning("wrapper ids: %s", root.xpath('//div[starts-with(@id, "table_wrapper")]/@id'))
        for tr in rows:
            labels = tr.xpath('./td[contains(@class, "text_center")][1]/text()')
            if not labels:
                continue
            label = labels[0].strip()
            unit_prices[label] = {}

            icons = tr.xpath(
                './/td[contains(@class, "info_tanka_wrapper")]//span[contains(@class, "icolor")]'
            )
            for icon in icons:
                for c in (icon.get("class") or "").split():
                    m = re.fullmatch(r"ic_tanka(\d+)", c)
                    if not m:
                        continue
                    texts = icon.xpath(
                        './following-sibling::span[contains(@class, "istring")][1]/text()'
                    )
                    if texts:
                        unit_prices[label][int(m.group(1))] = _to_float(texts[0])

        # 従量電灯タイプ: 概算単価が input に入っている
        if not unit_prices:
            pvals = root.xpath(
                '//div[@id="table_wrapper2"]//input[contains(@class, "input_price")]/@value'
            )
            if len(pvals) >= 2:
                unit_prices["全日"] = {1: _to_float(f"{pvals[0]}.{pvals[1]}")}

        return {"base_price": base_price, "unit_prices": unit_prices}

    async def fetch_power_flow(self) -> Dict[str, Any]:
        """電力フロー(瞬時値, kW)をJSON APIから取得する。"""
        await self._ensure_client()
        r = await self._client.post(
            "/data/electricflow/112/update",
            data={"data": "{}"},
            headers={"X-Requested-With": "XMLHttpRequest"},
        )
        r.raise_for_status()
        j = r.json()

        def kw(key: str) -> Optional[float]:
            v = j.get(key)
            if v in (None, "", "-"):
                return None
            return _to_float(str(v))

        grid_kw = kw("lo_densen_lo_kW")
        if grid_kw and j.get("lo_buy_sell") == 1:   # 売電
            grid_kw = -grid_kw

        battery_kw = kw("lo_battery_lo_kW")
        if battery_kw and j.get("charge") == 0:     # 充電
            battery_kw = -battery_kw

        return {
            "solar_kw": kw("lo_sun_lo_kW"),
            "grid_kw": grid_kw,
            "grid_state": "sell" if j.get("lo_buy_sell") == 1 else "buy",
            "battery_kw": battery_kw,
            "battery_state": "charge" if j.get("charge") == 0 else "discharge",
            "battery_soc": j.get("soc"),
            "use_kw": kw("u_capacity"),
        }

    async def fetch_circuit_catalog(self) -> List[Dict[str, str]]:
        """Fetch list of available circuits."""
        await self._ensure_client()
        r = await self._client.get("/page/setting/installation/734")
        r.raise_for_status()
        root = html.fromstring(r.content)
        scripts = root.xpath('//script[contains(text(), "window.onload")]')
        if not scripts:
            return []
        text = scripts[0].text or ""
        l, rpos = text.find("("), text.rfind(")")
        if l < 0 or rpos <= l:
            return []
        data = json.loads(text[l + 1 : rpos].strip())
        out: List[Dict[str, str]] = []
        for c in data.get("arrayCircuitNameList", []):
            if c.get("strBtnType") == "1":
                cid = str(c.get("strId"))
                name = str(c.get("strCircuit") or f"Circuit {cid}")
                out.append({"id": cid, "name": name})
        return out

    async def fetch_circuit_kwh(self, circuit_id: str) -> float:
        """Fetch energy consumption for a specific circuit."""
        await self._ensure_client()
        params = {"circuitid": str(circuit_id)}
        b64 = base64.b64encode(json.dumps(params).encode()).decode()
        r = await self._client.get(f"/page/graph/584?data={b64}")
        r.raise_for_status()
        root = html.fromstring(r.content)
        vals = root.xpath('//span[@id="val_kwh"]/text()')
        return _to_float(vals[0] if vals else None)

    async def fetch_consumption_pages(
        self, circuit_count: int, day: Optional[datetime] = None
    ) -> Dict[int, bytes]:
        """回路別消費電力量ページ(/page/graph/583)を全ページ分取得する。"""
        await self._ensure_client()
        jst = timezone(timedelta(hours=9))
        d = day or datetime.now(jst)

        page_count = math.ceil(circuit_count / 10)
        pages: Dict[int, bytes] = {}
        for page_id in range(1, page_count + 1):
            params = {
                "day": [d.year, d.month, d.day],
                "term": f"{d.year}/{d.month:02d}/{d.day:02d}",
                "termStr": "day",
                "id": str(page_id),
            }
            b64 = base64.b64encode(
                json.dumps(params, separators=(",", ":")).encode()
            ).decode()
            r = await self._client.get(f"/page/graph/583?data={b64}")
            r.raise_for_status()
            pages[page_id] = r.content
        return pages

    @staticmethod
    def parse_consumption_page(content: bytes) -> Dict[str, float]:
        """1ページ分のHTMLから {circuitid: 値} を取り出す。"""

        def has_class(name: str) -> str:
            return f'contains(concat(" ", normalize-space(@class), " "), " {name} ")'

        root = html.fromstring(content)
        result: Dict[str, float] = {}
        for stage in root.xpath('//*[starts-with(@id, "stage")]'):
            ids = stage.xpath(f'.//*[{has_class("c_button")}]/@circuitid')
            vals = stage.xpath(f'.//*[{has_class("c_value")}]')
            if not ids or not vals:
                continue
            circuit_id = ids[0].strip()
            if not circuit_id:
                continue
            result[circuit_id] = _to_float(vals[0].text_content())
        return result

    async def fetch_consumption(
        self, circuit_count: int, day: Optional[datetime] = None
    ) -> Dict[str, float]:
        """全ページを取得して、{circuitid: 値} にまとめる。"""
        pages = await self.fetch_consumption_pages(circuit_count, day)
        merged: Dict[str, float] = {}
        for content in pages.values():
            merged.update(self.parse_consumption_page(content))
        return merged

    @staticmethod
    def parse_power_page(content: bytes) -> Dict[str, float]:
        """1ページ分のHTMLから {正規化した名前: 値} を取り出す。"""
        root = html.fromstring(content)
        result: Dict[str, float] = {}
        for stage in root.xpath('//*[starts-with(@id, "stage")]'):
            names = stage.xpath(f'.//*[{_has_class("c_device")}]')
            vals = stage.xpath(f'.//*[{_has_class("c_value")}]')
            if not names or not vals:
                continue
            name = _norm(names[0].text_content())
            if name:
                result[name] = _to_float(vals[0].text_content())
        return result

    async def fetch_circuit_power(self, circuit_count: int) -> Dict[str, float]:
        """回路別の消費電力(W)を全ページ分取得して {正規化した名前: 値} にまとめる。"""
        await self._ensure_client()
        merged: Dict[str, float] = {}
        for page_id in range(1, math.ceil(circuit_count / 10) + 1):
            r = await self._client.get(f"/page/electricflow/1113?id={page_id}")
            r.raise_for_status()
            merged.update(self.parse_power_page(r.content))
        return merged

    async def trigger_circuit_power(self) -> None:
        """回路別の消費電力の更新を開始させるため、1111を開く。"""
        await self._ensure_client()
        r = await self._client.get("/page/electricflow/1111")
        r.raise_for_status()


class AiSeg2DataUpdateCoordinator(DataUpdateCoordinator):
    """Class to manage fetching data from AiSEG2."""

    def __init__(
        self,
        hass: HomeAssistant,
        client: AiSeg2Client,
        power_interval: int,
        scan_interval: int,
    ) -> None:
        """Initialize the data update coordinator."""
        self.client = client
        self.circuits: List[Dict[str, str]] = []
        self.price_settings: Dict[str, Any] = {}
        self._price_fetched_at: Optional[datetime] = None
        self._scan_interval = timedelta(seconds=scan_interval)
        self._slow_fetched_at: Optional[datetime] = None
        self._totals: Dict[str, float] = {}
        self._circuit_data: Dict[str, Any] = {}
        self._circuit_power: Dict[str, float] = {}
        self._power_triggered_at: Optional[datetime] = None

        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=power_interval),
        )
        # _LOGGER.warning("update_interval=%s", self.update_interval)

    async def _fetch_circuit_values(self) -> Dict[str, Any]:
        """まとめ取得し、漏れた回路だけ個別取得で補完する。"""
        try:
            values = await self.client.fetch_consumption(len(self.circuits))
        except Exception as err:
            _LOGGER.warning("Failed to fetch consumption pages: %s", err)
            return self._circuit_data  # 失敗時は前回値のまま

        result: Dict[str, Any] = {}
        missing = []
        for circuit in self.circuits:
            cid = circuit["id"]
            if cid in values:
                result[cid] = {"name": circuit["name"], "kwh": values[cid]}
            else:
                missing.append(circuit)

        if missing:
            _LOGGER.debug("Missing circuits, fetching individually: %s", [c["id"] for c in missing])
        for circuit in missing:
            cid = circuit["id"]
            try:
                kwh = await self.client.fetch_circuit_kwh(cid)
                result[cid] = {"name": circuit["name"], "kwh": kwh}
            except Exception as err:
                _LOGGER.warning("Failed to fetch circuit %s (%s): %s", cid, circuit["name"], err)
        return result

    async def _fetch_with_retry(self, fetch_func, description: str, max_retries: int = 3, retry_delay: float = 2.0):
        """Fetch data with retry logic."""
        for attempt in range(max_retries):
            try:
                result = await fetch_func()
                if attempt > 0:
                    _LOGGER.info("Successfully %s after %d retries", description, attempt)
                return result
            except Exception as err:
                if attempt == max_retries - 1:
                    _LOGGER.error("Failed to %s after %d attempts: %s", description, max_retries, err)
                    raise
                _LOGGER.warning(
                    "Attempt %d/%d failed for %s, retrying in %.1fs: %s",
                    attempt + 1,
                    max_retries,
                    description,
                    retry_delay,
                    err,
                )
                await asyncio.sleep(retry_delay)
                retry_delay *= 1.5  # Exponential backoff

    async def _async_update_data(self) -> dict[str, Any]:
        """Fetch data from AiSEG2."""
        _LOGGER.debug("Starting data fetch from AiSEG2 %s", self.client._cfg.host)

        try:
            now_utc = datetime.now(timezone.utc)

            # Fetch circuits if not already cached
            if not self.circuits:
                _LOGGER.debug("Fetching circuit catalog from %s", self.client._cfg.host)
                self.circuits = await self._fetch_with_retry(
                    self.client.fetch_circuit_catalog, "fetch circuit catalog",
                    max_retries=1,
                )
                _LOGGER.info("Found %d circuits on %s", len(self.circuits), self.client._cfg.host)
                for circuit in self.circuits:
                    _LOGGER.debug("Circuit %s: %s", circuit["id"], circuit["name"])

            # 電力フロー(毎回取得)
            _LOGGER.debug("Fetching power flow")
            power_flow = await self._fetch_with_retry(
                self.client.fetch_power_flow, "fetch power flow",
                max_retries=1,
            )
            _LOGGER.debug("Power flow: %s", power_flow)

            # 回路別消費電力の更新を5分に1回トリガーする(1111を開くと約10分更新が続く)
            if (
                self._power_triggered_at is None
                or now_utc - self._power_triggered_at >= timedelta(minutes=5)
            ):
                try:
                    await self.client.trigger_circuit_power()
                    self._power_triggered_at = now_utc
                except Exception as err:
                    _LOGGER.warning("Failed to trigger circuit power: %s", err)

            # 回路別の消費電力(毎回取得。名前で circuitid に対応づける)
            try:
                by_name = await self.client.fetch_circuit_power(len(self.circuits))
                self._circuit_power = {
                    c["id"]: by_name[_norm(c["name"])]
                    for c in self.circuits
                    if _norm(c["name"]) in by_name
                }
            except Exception as err:
                _LOGGER.warning("Failed to fetch circuit power: %s", err)

            # 日次積算と回路別(scan_interval ごと)
            if self._slow_fetched_at is None or now_utc - self._slow_fetched_at >= self._scan_interval:
                _LOGGER.debug("Fetching total energy values")
                self._totals = await self._fetch_with_retry(self.client.fetch_totals, "fetch total energy values")
                _LOGGER.debug("Total energy values: %s", self._totals)

                # circuit_data = {}
                # for circuit in self.circuits:
                #     circuit_id = circuit["id"]
                #     try:
                #         _LOGGER.debug("Fetching energy for circuit %s (%s)", circuit_id, circuit["name"])
                #         kwh_value = await self._fetch_with_retry(
                #             lambda: self.client.fetch_circuit_kwh(circuit_id),
                #             f"fetch circuit {circuit_id} energy",
                #             max_retries=2,  # Fewer retries for individual circuits
                #         )
                #         circuit_data[circuit_id] = {
                #             "name": circuit["name"],
                #             "kwh": kwh_value,
                #         }
                #         _LOGGER.debug("Circuit %s (%s): %.3f kWh", circuit_id, circuit["name"], kwh_value)
                #     except Exception as err:
                #         _LOGGER.warning("Failed to fetch data for circuit %s (%s): %s", circuit_id, circuit["name"], err)
                #         # Skip this circuit instead of sending 0.0 (which could be a real value)
                #         continue
                # self._circuit_data = circuit_data
                self._circuit_data = await self._fetch_circuit_values()
                self._slow_fetched_at = now_utc

            # 料金設定（成功したら1日後、失敗したら1時間後に再取得）
            # if False and (
            if (
                self._price_fetched_at is None
                or now_utc - self._price_fetched_at > self._price_interval
            ):
                self._price_fetched_at = now_utc
                try:
                    self.price_settings = await self._fetch_with_retry(
                        self.client.fetch_price_settings, "fetch price settings",
                        max_retries=1,
                    )
                    self._price_interval = timedelta(days=1)
                except Exception as err:
                    self._price_interval = timedelta(hours=1)
                    _LOGGER.warning("Failed to fetch price settings: %s", err)

            # Calculate last reset (today at midnight JST)
            jst = timezone(timedelta(hours=9))
            now = datetime.now(jst)
            last_reset = now.replace(hour=0, minute=0, second=0, microsecond=0)

            result = {
                "totals": self._totals,
                "power_flow": power_flow,
                "circuits": self._circuit_data,
                "circuit_power": self._circuit_power,
                "unit_prices": self.price_settings.get("unit_prices", {}),
                "base_price": self.price_settings.get("base_price"),
                "last_reset": last_reset.isoformat(),
                "timestamp": now.isoformat(),
            }

            _LOGGER.info(
                "Successfully fetched data from AiSEG2 %s: %d total metrics, %d circuits",
                self.client._cfg.host,
                len(self._totals),
                len(self._circuit_data),
            )
            return result

        except httpx.TimeoutException:
            _LOGGER.error("Timeout connecting to AiSEG2 %s", self.client._cfg.host)
            raise UpdateFailed("Connection timeout")
        except httpx.ConnectError:
            _LOGGER.error("Cannot connect to AiSEG2 %s (check network/IP address)", self.client._cfg.host)
            raise UpdateFailed("Connection failed")
        except httpx.HTTPStatusError as err:
            if err.response.status_code == 401:
                _LOGGER.error("Authentication failed for AiSEG2 %s (check username/password)", self.client._cfg.host)
                raise UpdateFailed("Authentication failed")
            else:
                _LOGGER.error("HTTP error %d from AiSEG2 %s", err.response.status_code, self.client._cfg.host)
                raise UpdateFailed(f"HTTP error {err.response.status_code}")
        except Exception as err:
            _LOGGER.error("Unexpected error communicating with AiSEG2 %s: %s", self.client._cfg.host, err)
            raise UpdateFailed(f"Unexpected error: {err}") from err


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up AiSEG2 from a config entry."""
    config = AiSeg2Config(
        host=entry.data["host"],
        user=entry.data["username"],
        password=entry.data["password"],
    )

    client = AiSeg2Client(config)

    # Test the connection
    _LOGGER.info("Testing connection to AiSEG2 at %s", config.host)
    try:
        await client.fetch_circuit_catalog()   # ← fetch_totals() から変更
        _LOGGER.info("Successfully connected to AiSEG2 at %s", config.host)
    except httpx.TimeoutException:
        await client.close()
        _LOGGER.error("Connection timeout to AiSEG2 %s during setup", config.host)
        raise ConfigEntryNotReady("Connection timeout - check network connectivity")
    except httpx.ConnectError:
        await client.close()
        _LOGGER.error("Cannot connect to AiSEG2 %s during setup", config.host)
        raise ConfigEntryNotReady("Cannot connect - check IP address and network")
    except httpx.HTTPStatusError as err:
        await client.close()
        if err.response.status_code == 401:
            _LOGGER.error("Authentication failed for AiSEG2 %s during setup", config.host)
            raise ConfigEntryNotReady("Authentication failed - check username and password")
        else:
            _LOGGER.error("HTTP error %d from AiSEG2 %s during setup", err.response.status_code, config.host)
            raise ConfigEntryNotReady(f"HTTP error {err.response.status_code}")
    except Exception as ex:
        await client.close()
        _LOGGER.error("Unexpected error connecting to AiSEG2 %s: %s", config.host, ex)
        raise ConfigEntryNotReady(f"Cannot connect to AiSEG2: {ex}") from ex

    # Create the data update coordinator
    coordinator = AiSeg2DataUpdateCoordinator(
        hass,
        client,
        entry.options.get("power_interval", 30),
        entry.options.get("scan_interval", 300),
    )

    # Fetch initial data
    await coordinator.async_config_entry_first_refresh()

    # Store coordinator
    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN][entry.entry_id] = coordinator

    # Set up platforms
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # Register update listener
    entry.async_on_unload(entry.add_update_listener(async_reload_entry))

    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    # Unload platforms
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)

    if unload_ok:
        # Get coordinator
        coordinator = hass.data[DOMAIN].pop(entry.entry_id)
        # Close the client
        await coordinator.client.close()

    return unload_ok


async def async_reload_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload config entry."""
    await hass.config_entries.async_reload(entry.entry_id)

