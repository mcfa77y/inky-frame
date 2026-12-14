import gc
import time

import machine
import ujson
import uos

from core.logger import Logger

LOG_PATH = "/trmnl-logs.jsonl"
MAX_LOG_BYTES = 16384
KEEP_TAIL_BYTES = 12288


class DeviceLogBuffer:
    """Persists firmware-shaped device log entries to flash, uploads via POST /api/log.

    Entries are appended as JSON lines; the file is kept and retried on the next
    wake if the upload fails. Writes never propagate exceptions — logging must
    not break the app.
    """

    def __init__(self, path: str = LOG_PATH, max_bytes: int = MAX_LOG_BYTES):
        self.path = path
        self.max_bytes = max_bytes
        self.enabled = True  # dropped during upload to avoid recursive logging
        self._seq = 0
        try:
            self.wake_reason = int(machine.reset_cause())
        except Exception:
            self.wake_reason = 0
        self.battery_voltage = self._read_battery_voltage()

    def _read_battery_voltage(self) -> float:
        # shortcut: Pico W VSYS/3 sits on ADC3/GPIO29, shared with the CYW43 SPI
        # bus; once WiFi is active this may read garbage. Best-effort, send as-is.
        try:
            return round(machine.ADC(29).read_u16() * 3 * 3.3 / 65535, 2)
        except Exception:
            return 0.0

    def _wifi_rssi(self):
        try:
            import network

            wlan = network.WLAN(network.STA_IF)
            return wlan.status("rssi") if wlan.isconnected() else None
        except Exception:
            return None

    def record(self, level: str, message: str, sourcefile: str, codeline: str = ""):
        if not self.enabled:
            return
        entry = {
            "creation_timestamp": int(time.time()),
            "level": level.lower(),
            "message": message,
            "device_status": "error" if level == "ERROR" else "info",
            "battery_voltage": self.battery_voltage,
            "rssi": self._wifi_rssi(),
            "free_heap_size": gc.mem_free(),
            "wake_reason": self.wake_reason,
            "sourcefile": sourcefile,
            "codeline": codeline,
        }
        try:
            with open(self.path, "a") as f:
                f.write(ujson.dumps(entry) + "\n")
            self._enforce_cap()
        except Exception:
            pass

    def _enforce_cap(self):
        """Keep the newest entries when the file exceeds max_bytes (drop oldest)."""
        try:
            size = uos.stat(self.path)[6]
            if size <= self.max_bytes:
                return
            with open(self.path, "rb") as f:
                f.seek(-min(KEEP_TAIL_BYTES, size), 2)
                tail = f.read()
            nl = tail.find(b"\n")  # drop partial first line
            if nl >= 0:
                tail = tail[nl + 1 :]
            with open(self.path, "wb") as f:
                f.write(tail)
        except Exception:
            try:
                uos.remove(self.path)
            except OSError:
                pass

    def upload(self, api, refresh_rate: int = 0) -> None:
        """POST all persisted entries; clear the file only on server success."""
        if not getattr(api, "api_key", ""):
            return
        try:
            uos.stat(self.path)
        except OSError:
            return
        entries = []
        try:
            with open(self.path) as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        entries.append(ujson.loads(line))
                    except ValueError:
                        pass
        except Exception:
            return
        if not entries:
            return
        self.enabled = False  # log-upload failures are not persisted (no recursion)
        headers = {}
        rssi = self._wifi_rssi()
        if rssi is not None:
            headers["RSSI"] = str(rssi)
        if self.battery_voltage:
            headers["Battery-Voltage"] = str(self.battery_voltage)
        if refresh_rate:
            headers["Refresh-Rate"] = str(refresh_rate)
        try:
            if api.post_log(entries, extra_headers=headers):
                try:
                    uos.remove(self.path)
                except OSError:
                    pass
        finally:
            self.enabled = True


class TeeLogger(Logger):
    """Logger that also mirrors every emitted line into a DeviceLogBuffer."""

    def __init__(self, wrapped: Logger, sink: DeviceLogBuffer):
        super().__init__(
            default_context=wrapped.default_context,
            min_level=wrapped.min_level,
            use_color=wrapped.use_color,
        )
        self._sink = sink
        self._sourcefile = str(wrapped.default_context.get("app", "trmnl"))

    def _log(self, message, level, context=None):
        if level in self.LEVELS and self.LEVELS.index(level) >= self.LEVELS.index(self.min_level):
            self._sink.record(level, message, self._sourcefile)
        super()._log(message, level, context)
