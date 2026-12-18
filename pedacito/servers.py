"""Unified local model-server and hardware control plane.

    from . import servers

    mem = servers.get_hardware_memory()          # RAM + ROCm VRAM, in GB
    states = servers.list_server_states(cfg)     # online + resident models
    servers.unload_server_model("strata", cfg)   # explicit eviction
    servers.evict_other_local_servers("strata", cfg)

Why this exists
---------------
A tiered MoE server (Strata, Avalon) keeps most of the GPU's VRAM *and* a
large DDR5 working set resident. Loading a dense model on Lemonade or
llama-server beside it does not "share" memory: both servers fight for the
same pages and one of them thrashes. Pedacito therefore treats local model
servers as one pool with explicit lifecycle controls:

* `get_hardware_memory()` reads RAM and GPU VRAM cross-platform: Linux
  /proc/meminfo + DRM sysfs counters (`mem_info_vram_total` /
  `mem_info_vram_used`) with nvidia-smi/rocm-smi fallback, Windows
  `GlobalMemoryStatusEx` + nvidia-smi/WMI, macOS `sysctl`/`vm_stat` with the
  Apple Silicon unified-memory budget. `profiler.snapshot()` adds per-number
  sources and caching on top without changing this shape.
* `list_server_states(config)` probes every configured local endpoint with a
  fast 1.5 s timeout and reports whether it is online and which model(s) are
  currently resident.
* `load_server_model` / `unload_server_model` speak each runtime's native
  lifecycle API (Lemonade `/v1/load` + `/v1/unload`, llama.cpp
  `/models/load` + `/models/unload`, Strata/Avalon through the same generic
  endpoints) and fall back to an optional configured `load_cmd`/`unload_cmd`
  for a single-model daemon. `pin_server_model` pins or unpins a loaded
  Lemonade model through `/internal/pin` so LRU eviction skips it; other
  server kinds have no pin concept and treat it as a no-op.
* `evict_other_local_servers` is the auto-evict handshake: before a run
  starts on one local server, resident models on the *other* local servers are
  unloaded, then VRAM/RAM is polled briefly so the target's weights can claim
  the memory.

Every network call is best-effort: a sleeping server is a normal state, never
an exception. Nothing here runs against hosted APIs.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlparse

from . import proc, safety
from ._lazy import LazyModule
from .session_ctx import ContextThreadPoolExecutor

# `requests` is deferred to first use so importing this module never loads it.
requests = LazyModule("requests")

GIB = 1024 ** 3
MEMINFO_PATH = Path("/proc/meminfo")
DRM_ROOT = Path("/sys/class/drm")
PROBE_TIMEOUT = 1.5
# Loading can take minutes (weights from disk + a large prefill), unloading is
# quick. The fast probe timeout above is for status only.
LOAD_TIMEOUT = 600.0
ACTION_TIMEOUT = 30.0
COMMAND_TIMEOUT = 120.0
DEFAULT_EVICT_WAIT = 10.0

_LEMONADE_ENV_KEYS = ("LEMONADE_API_KEY", "LEMONADE_KEY")
# Strata and Avalon read their key from these variables; accepting them means
# a GUI started from the same shell can drive an already-running server
# without copying the secret into config.toml.
_STRATA_ENV_KEYS = ("STRATA_API_KEY", "AVALON_API_KEY")

# Lifecycle runtimes with their own native endpoint. A shared URL that starts
# as "custom"/"local" is upgraded to one of these when a later profile names it
# explicitly, so load/unload route to the right daemon.
_CONCRETE_KINDS = ("strata", "avalon", "lemonade", "llama-server", "ollama",
                   "lmstudio", "vllm", "mlx-lm", "sglang")


# --- small helpers ------------------------------------------------------------

def _read_int(path: Path) -> int:
    try:
        text = str(Path(path).read_text(encoding="ascii")).strip()
        # DRM `vendor` nodes are hex ("0x10de"); VRAM counters are decimal.
        return int(text, 16 if text.lower().startswith("0x") else 10)
    except (OSError, ValueError, UnicodeDecodeError):
        return 0


def _gb(value_bytes: float) -> float:
    return round(float(value_bytes) / GIB, 2)


def _pct(used: float, total: float) -> float:
    return round(used / total * 100.0, 1) if total > 0 else 0.0


def _mapping_get(obj, key: str, default=""):
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _host(base_url: str) -> str:
    try:
        return (urlparse(str(base_url or "")).hostname or "").lower()
    except ValueError:
        return ""


def is_local_url(base_url: str, provider: str = "") -> bool:
    """True for a loopback/private-LAN/CGNAT/mDNS endpoint (a self-hosted
    server). Delegates to the one canonical predicate in config.py."""
    from .config import _endpoint_is_local
    return _endpoint_is_local(base_url, provider)


def normalize_url(base_url: str) -> str:
    """One canonical key per server: no trailing slash, host lower-cased,
    localhost folded to 127.0.0.1, and a `/v1`/`/api/v1` suffix removed."""
    url = str(base_url or "").strip().rstrip("/")
    try:
        parts = urlparse(url)
    except ValueError:
        return url.lower()
    scheme = (parts.scheme or "http").lower()
    host = (parts.hostname or "").lower()
    if host == "localhost":
        host = "127.0.0.1"
    port = f":{parts.port}" if parts.port else ""
    path = parts.path.rstrip("/")
    for suffix in ("/api/v1", "/v1"):
        if path.endswith(suffix):
            path = path[: -len(suffix)].rstrip("/")
            break
    return f"{scheme}://{host}{port}{path}"


def _root(base_url: str) -> str:
    """The server root (the `/v1` or `/api/v1` suffix removed)."""
    base = str(base_url or "").rstrip("/")
    for suffix in ("/api/v1", "/v1"):
        if base.endswith(suffix):
            return base[: -len(suffix)]
    return base


def _headers_for(server, *, internal: bool = False) -> dict:
    """Bearer auth for the local server, when one is configured.

    Lemonade accepts `LEMONADE_API_KEY` from the environment; its `/internal/*`
    endpoints prefer `LEMONADE_ADMIN_API_KEY` when that is set. A profile's
    `api_key`/`api_key_env` is used too, but an absent key is normal: local
    servers require no credential and no `Authorization` header is sent."""
    kind = str(_mapping_get(server, "kind", "") or
               _mapping_get(server, "provider", "") or
               _mapping_get(server, "type", "")).lower()
    raw_key = str(_mapping_get(server, "api_key", "") or "")
    kr_ref = str(_mapping_get(server, "api_key_keyring", "") or "")
    env_name = str(_mapping_get(server, "api_key_env", "") or "")
    key = ""
    if env_name:
        key = os.environ.get(env_name, "")
    if not key and (kr_ref or raw_key.strip().lower().startswith("keyring:")):
        from . import secrets_store
        key = secrets_store.resolve_api_key(
            api_key=raw_key, api_key_env="", api_key_keyring=kr_ref)
    if not key:
        key = raw_key
    if kind in ("lemonade", "lemond"):
        env_names = _LEMONADE_ENV_KEYS + (
            ("LEMONADE_ADMIN_API_KEY",) if internal else ())
        for env_name in env_names:
            key = os.environ.get(env_name, "") or key
    elif kind in ("strata", "avalon", "local-moe", "local_moe", "localmoe"):
        for env_name in _STRATA_ENV_KEYS:
            key = os.environ.get(env_name, "") or key
    return {"Authorization": f"Bearer {key}"} if key else {}


# --- thinking-capability metadata (WP-8601) ---------------------------------
# A bounded, best-effort query of each runtime's native thinking capability so
# the registry can resolve a model's thinking class from the server itself.
# Every call is time-boxed and never raises; an offline/unknown server is a
# silent ``None``.

def parse_ollama_show_thinking(payload: dict) -> dict | None:
    """Parse an Ollama ``POST /api/show`` body into canonical thinking metadata.

    Reads ``thinking`` (``{"values": [...], "default": ...}``,
    ``{"supported": true|false}`` or a bare boolean) and the ``capabilities``
    list. Returns a canonical ``{mode, levels, default, wire_hint}`` dict
    (``wire_hint`` ``"ollama_think"``), or ``None`` when there is no signal.
    Pure: never touches a socket.
    """
    if not isinstance(payload, dict):
        return None
    from . import thinking

    thinking_obj = payload.get("thinking")
    capabilities = payload.get("capabilities")

    caps_present = False
    caps_thinking = False
    if isinstance(capabilities, list):
        caps_present = True
        caps_thinking = any(str(c).strip().lower() == "thinking"
                            for c in capabilities)
    elif isinstance(capabilities, dict):
        caps_present = True
        caps_thinking = bool(capabilities.get("thinking"))

    if isinstance(thinking_obj, dict):
        if thinking_obj.get("supported") is False:
            return {"mode": "none", "levels": [], "default": "none",
                    "wire_hint": "none"}
        raw_levels = thinking_obj.get("values")
        if not isinstance(raw_levels, (list, tuple)):
            if thinking_obj.get("supported") is True:
                raw_levels = [False, True]
            else:
                return None
        mode, levels = thinking.classify_levels(raw_levels)
        if mode == "none":
            return None
        default = thinking_obj.get("default")
        dflt = thinking.normalize_level(default) if default is not None else ""
        if mode == "toggle":
            dflt = dflt if dflt in ("off", "on") else "on"
        elif mode == "always_on_levels":
            dflt = (dflt if dflt in levels
                    else ("medium" if "medium" in levels
                          else (levels[0] if levels else "medium")))
        else:  # levels
            dflt = (dflt if dflt in levels
                    else ("medium" if "medium" in levels else "default"))
        return {"mode": mode, "levels": list(levels), "default": dflt,
                "wire_hint": "ollama_think"}

    if isinstance(thinking_obj, bool):
        if thinking_obj is False:
            return {"mode": "none", "levels": [], "default": "none",
                    "wire_hint": "none"}
        return {"mode": "toggle", "levels": ["off", "on"], "default": "on",
                "wire_hint": "ollama_think"}

    if caps_present:
        if caps_thinking:
            return {"mode": "toggle", "levels": ["off", "on"], "default": "on",
                    "wire_hint": "ollama_think"}
        # Ollama-compatible proxies in front of llama-server (e.g. Lemonade /
        # llama-swap) emit a synthetic `capabilities: ["completion", "tools",
        # "vision"]` stub with `details.family == "llamacpp"` and an empty
        # template for every GGUF without inspecting thinking capability.
        # Returning None lets Layer 3 (arch_library.json) and live calibration
        # discover the model's real thinking levels instead of clamping to none.
        details = payload.get("details")
        fam = (str(details.get("family") or "").strip().lower()
               if isinstance(details, dict) else "")
        tpl = str(payload.get("template") or "").strip()
        if fam == "llamacpp" and not tpl:
            return None
        return {"mode": "none", "levels": [], "default": "none",
                "wire_hint": "none"}
    return None


def _thinking_from_listing(payload) -> dict | None:
    """Best-effort scan of a ``/v1/models`` / ``/api/v0/models`` / ``/props``
    listing for a thinking capability field, reusing the Ollama parser."""
    entries: list = []
    if isinstance(payload, dict):
        entries.append(payload)
        for key in ("data", "models"):
            value = payload.get(key)
            if isinstance(value, list):
                entries.extend(e for e in value if isinstance(e, dict))
    elif isinstance(payload, list):
        entries = [e for e in payload if isinstance(e, dict)]
    for entry in entries:
        parsed = parse_ollama_show_thinking(
            {"thinking": entry.get("thinking"),
             "capabilities": entry.get("capabilities")})
        if parsed is not None:
            return parsed
    return None


def probe_model_thinking_metadata(base_url: str, model: str, *,
                                  server_kind: str = "",
                                  headers: dict | None = None,
                                  timeout: float = 3.0) -> dict | None:
    """Best-effort live query of a server's native thinking metadata.

    Ollama: ``POST {root}/api/show`` with ``{"model": model, "name": model}``.
    Other runtimes: a quick ``/api/v0/models``, ``/v1/models`` or ``/props``
    listing, parsing any thinking capability field without a slow blocking
    probe. Always bounded by ``timeout`` and never raises; offline/unknown
    yields ``None``.
    """
    base = str(base_url or "").strip()
    if not base or not model:
        return None
    kind = (server_kind or "").strip().lower()
    root = _root(base)
    if not headers:
        headers = {"Content-Type": "application/json"}

    if kind == "ollama":
        for payload in ({"model": model, "name": model}, {"name": model}):
            try:
                resp = requests.post(root + "/api/show", headers=headers,
                                     json=payload, timeout=timeout)
            except Exception:
                return None
            if getattr(resp, "status_code", 0) != 200:
                continue
            try:
                data = resp.json()
            except Exception:
                return None
            parsed = parse_ollama_show_thinking(data) \
                if isinstance(data, dict) else None
            if parsed is not None:
                return parsed
        return None

    for path in ("/api/v0/models", "/v1/models", "/props"):
        try:
            resp = requests.get(root + path, headers=headers, timeout=timeout)
        except Exception:
            continue
        if getattr(resp, "status_code", 0) != 200:
            continue
        try:
            data = resp.json()
        except Exception:
            continue
        parsed = _thinking_from_listing(data)
        if parsed is not None:
            return parsed
    return None


# --- hardware telemetry -------------------------------------------------------

READER_TIMEOUT = 2.0
_DEFAULT_MEMINFO = Path("/proc/meminfo")
_DEFAULT_DRM = Path("/sys/class/drm")


def _run_reader(argv: list, timeout: float = READER_TIMEOUT) -> str:
    """Run a telemetry reader argv with no shell; stdout or "" on failure.

    The single subprocess seam for the cross-platform readers: short timeout,
    never raises, and a missing binary is a normal "no reader" state.
    """
    if not argv:
        return ""
    try:
        proc = subprocess.run(
            [str(part) for part in argv], shell=False, capture_output=True,
            text=True, encoding="utf-8", errors="replace",
            timeout=max(0.05, float(timeout or READER_TIMEOUT)))
    except (OSError, ValueError, subprocess.SubprocessError):
        return ""
    if proc.returncode != 0:
        return ""
    return proc.stdout or ""


def _nvidia_smi_cards() -> list[dict]:
    """VRAM cards from ``nvidia-smi`` (Linux/Windows); [] when unavailable."""
    try:
        exe = shutil.which("nvidia-smi")
    except Exception:
        return []
    if not exe:
        return []
    out = _run_reader([exe, "--query-gpu=index,memory.total,memory.used",
                       "--format=csv,noheader,nounits"])
    cards: list[dict] = []
    for line in out.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 3:
            continue
        try:
            total_mib = float(parts[1])
            used_mib = float(parts[2])
        except ValueError:
            continue
        if total_mib <= 0 and used_mib <= 0:
            continue
        total = total_mib * 1024 ** 2
        used = max(0.0, used_mib * 1024 ** 2)
        cards.append({
            "card": f"nvidia{parts[0]}",
            "total_gb": _gb(total),
            "used_gb": _gb(used),
            "percent": _pct(used, total),
        })
    return cards


def _rocm_smi_cards() -> list[dict]:
    """VRAM cards from ``rocm-smi --showmeminfo vram --json`` (Linux/Windows
    HIP SDK); [] when unavailable or unreadable."""
    try:
        exe = shutil.which("rocm-smi")
    except Exception:
        return []
    if not exe:
        return []
    out = _run_reader([exe, "--showmeminfo", "vram", "--json"])
    try:
        data = json.loads(out)
    except (ValueError, TypeError):
        return []
    if not isinstance(data, dict):
        return []
    cards: list[dict] = []
    for name, info in data.items():
        if not isinstance(info, dict):
            continue
        total = used = 0.0
        for key, value in info.items():
            k = str(key).lower()
            try:
                v = float(value)
            except (TypeError, ValueError):
                continue
            if "used" in k:
                used = v
            elif "total" in k:
                total = v
        if total <= 0 and used <= 0:
            continue
        cards.append({
            "card": str(name),
            "total_gb": _gb(total),
            "used_gb": _gb(used),
            "percent": _pct(used, total),
        })
    return cards


def _windows_ram_gb() -> tuple[float, float]:
    """``(total_gb, available_gb)`` from kernel32 ``GlobalMemoryStatusEx``.

    Pure ctypes, no WMI dependency for RAM; ``(0.0, 0.0)`` off Windows or on
    any failure."""
    try:
        import ctypes

        class MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [
                ("dwLength", ctypes.c_ulong),
                ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]

        kernel32 = ctypes.windll.kernel32
        status = MEMORYSTATUSEX()
        status.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
        if not kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return 0.0, 0.0
        total = int(status.ullTotalPhys)
        if total <= 0:
            return 0.0, 0.0
        avail = min(max(0, int(status.ullAvailPhys)), total)
        return total / GIB, avail / GIB
    except Exception:
        return 0.0, 0.0


def _wmi_video_cards() -> list[dict]:
    """Last-resort Windows VRAM via WMI ``Win32_VideoController.AdapterRAM``.

    AdapterRAM is a 32-bit DWORD (saturates at 4 GiB) and WMI reports no used
    counter, so nvidia-smi / rocm-smi always win when present; this only fills
    the gap on other vendors. Tries the legacy ``wmic`` CSV first, then the
    PowerShell CIM cmdlet (wmic is removed on recent Windows 11 builds)."""
    cards: list[dict] = []
    out = _run_reader(["wmic", "path", "win32_VideoController", "get",
                       "Name,AdapterRAM", "/format:csv"], timeout=3.0)
    for line in out.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 3:
            continue
        try:
            ram_bytes = float(parts[1])
        except ValueError:
            continue
        if ram_bytes > 0:
            cards.append({"card": f"gpu{len(cards)}",
                          "total_gb": _gb(ram_bytes),
                          "used_gb": 0.0, "percent": 0.0})
    if cards:
        return cards
    out = _run_reader(
        ["powershell", "-NoProfile", "-Command",
         "Get-CimInstance Win32_VideoController | "
         "Select-Object Name,AdapterRAM | ConvertTo-Json"], timeout=4.0)
    try:
        data = json.loads(out)
    except (ValueError, TypeError):
        return []
    rows = data if isinstance(data, list) else [data]
    for row in rows:
        if not isinstance(row, dict):
            continue
        try:
            ram_bytes = float(row.get("AdapterRAM") or 0)
        except (TypeError, ValueError):
            continue
        if ram_bytes > 0:
            cards.append({"card": f"gpu{len(cards)}",
                          "total_gb": _gb(ram_bytes),
                          "used_gb": 0.0, "percent": 0.0})
    return cards


def _macos_ram_gb() -> tuple[float, float]:
    """``(total_gb, available_gb)`` from ``sysctl hw.memsize`` + ``vm_stat``.

    Available mirrors the profiler's reader: free + inactive + speculative
    (+ purgeable when reported) pages. ``(0.0, 0.0)`` off macOS."""
    try:
        sysctl = shutil.which("sysctl")
    except Exception:
        sysctl = None
    if not sysctl:
        return 0.0, 0.0
    try:
        total_bytes = int(_run_reader([sysctl, "-n", "hw.memsize"]).strip())
    except ValueError:
        return 0.0, 0.0
    if total_bytes <= 0:
        return 0.0, 0.0
    total = total_bytes / GIB
    try:
        vm_stat = shutil.which("vm_stat")
    except Exception:
        vm_stat = None
    if not vm_stat:
        return total, 0.0
    text = _run_reader([vm_stat])
    page_size = 4096
    pages: dict[str, int] = {}
    for line in text.splitlines():
        m = re.search(r"page size of\s+(\d+)\s+bytes", line, re.IGNORECASE)
        if m:
            page_size = int(m.group(1)) or page_size
            continue
        m = re.match(r"^([A-Za-z][A-Za-z _-]*):\s+(\d+)\.?\s*$", line.strip())
        if m:
            pages[m.group(1).strip().lower()] = int(m.group(2))
    if not pages:
        return total, 0.0
    free_pages = (pages.get("pages free", 0)
                  + pages.get("pages inactive", 0)
                  + pages.get("pages speculative", 0)
                  + pages.get("pages purgeable", 0))
    avail = min(max(0, free_pages * page_size), total_bytes) / GIB
    return total, avail


def _apple_silicon_gpu_budget_gb(ram_total_gb: float) -> float:
    """The unified-memory GPU budget on Apple Silicon, in GiB.

    Apple Silicon has no separate VRAM: the GPU wires system RAM, capped by
    ``iogpu.wired_limit_mb`` when the kernel exposes it, else the ~75% of RAM
    the GPU may wire by default. 0.0 on Intel Macs (discrete VRAM, no unified
    budget) and when RAM itself is unknown."""
    if ram_total_gb <= 0:
        return 0.0
    try:
        sysctl = shutil.which("sysctl")
    except Exception:
        return 0.0
    if not sysctl:
        return 0.0
    if _run_reader([sysctl, "-n", "hw.optional.arm64"]).strip() != "1":
        return 0.0
    try:
        limit_mb = float(_run_reader(
            [sysctl, "-n", "iogpu.wired_limit_mb"]).strip())
        if limit_mb > 0:
            return round(limit_mb / 1024.0, 2)
    except ValueError:
        pass
    return round(ram_total_gb * 0.75, 2)


def get_hardware_memory(meminfo_path=None, drm_root=None) -> dict:
    """Live system RAM and GPU VRAM, in GiB, on Linux, Windows and macOS.

    Shape (JSON-safe)::

        {
          "ram":  {"total_gb", "used_gb", "available_gb", "percent"},
          "vram": {"total_gb", "used_gb", "percent", "cards": [
                     {"card", "total_gb", "used_gb", "percent"}, ...]},
          "ram_total_gb", "ram_used_gb", "ram_percent",
          "vram_total_gb", "vram_used_gb", "vram_percent",
          "gpus": [...], "available": bool, "unified": bool
        }

    Readers (ARCH-27): Linux reads /proc/meminfo and the DRM sysfs counters
    (`mem_info_vram_total` / `mem_info_vram_used`, AMD amdgpu / Intel xe),
    falling back to / combining with nvidia-smi and rocm-smi. Windows reads
    RAM through kernel32 `GlobalMemoryStatusEx` and VRAM through nvidia-smi,
    rocm-smi or WMI. macOS reads `sysctl hw.memsize` + `vm_stat`; on Apple
    Silicon the GPU budget is unified RAM (`iogpu.wired_limit_mb`, else ~75%
    of RAM) and `unified` is True.

    Injected paths (arguments or patched module constants) pin the reader to
    the Linux sysfs files so tests stay hermetic. Missing readers are normal
    (no GPU, a container without sysfs, a sleeping tool): that section
    reports zeros and `available` is False, never an exception.
    """
    meminfo = Path(meminfo_path or MEMINFO_PATH)
    drm = Path(drm_root or DRM_ROOT)

    total_kb = available_kb = 0
    try:
        for line in meminfo.read_text(encoding="utf-8").splitlines():
            name, _, rest = line.partition(":")
            if name == "MemTotal":
                total_kb = int(rest.strip().split()[0])
            elif name == "MemAvailable":
                available_kb = int(rest.strip().split()[0])
    except (OSError, ValueError, IndexError, UnicodeDecodeError):
        total_kb = available_kb = 0
    ram_total = total_kb * 1024 / GIB
    ram_available = available_kb * 1024 / GIB

    cards: list[dict] = []
    seen: set[str] = set()
    saw_nvidia = False
    try:
        candidates = sorted(drm.glob("card*/device"))
    except OSError:
        candidates = []
    for device in candidates:
        # card0 and renderD128 may point at the same device; one entry per
        # real sysfs directory keeps the total honest.
        try:
            real = str(device.resolve())
        except OSError:
            real = str(device)
        if real in seen:
            continue
        seen.add(real)
        total_bytes = _read_int(device / "mem_info_vram_total")
        used_bytes = _read_int(device / "mem_info_vram_used")
        if total_bytes <= 0 and used_bytes <= 0:
            # An NVIDIA DRM node without amdgpu-style counters: nvidia-smi
            # is the authoritative reader for it (mixed-vendor combine).
            if _read_int(device / "vendor") == 0x10DE:
                saw_nvidia = True
            continue
        card_name = device.parent.name
        cards.append({
            "card": card_name,
            "total_gb": _gb(total_bytes),
            "used_gb": _gb(used_bytes),
            "percent": _pct(used_bytes, total_bytes),
        })

    unified = False
    injected = (meminfo_path is not None or drm_root is not None
                or MEMINFO_PATH != _DEFAULT_MEMINFO
                or DRM_ROOT != _DEFAULT_DRM)
    if not injected:
        if sys.platform == "darwin":
            mac_total, mac_avail = _macos_ram_gb()
            if mac_total > 0:
                ram_total, ram_available = mac_total, mac_avail
            budget = _apple_silicon_gpu_budget_gb(ram_total)
            if budget > 0:
                unified = True
                cards = [{"card": "unified0", "total_gb": budget,
                          "used_gb": 0.0, "percent": 0.0}]
        elif sys.platform.startswith("win"):
            win_total, win_avail = _windows_ram_gb()
            if win_total > 0:
                ram_total, ram_available = win_total, win_avail
            if not cards:
                cards = (_nvidia_smi_cards() or _rocm_smi_cards()
                         or _wmi_video_cards())
        elif not cards or saw_nvidia:
            known = {c["card"] for c in cards}
            for card in _nvidia_smi_cards():
                if card["card"] not in known:
                    cards.append(card)
            if not cards:
                cards = _rocm_smi_cards()

    ram_used = max(0.0, ram_total - ram_available)
    ram = {
        "total_gb": round(ram_total, 2),
        "used_gb": round(ram_used, 2),
        "available_gb": round(ram_available, 2),
        "percent": _pct(ram_used, ram_total),
    }
    vram_total = sum(c["total_gb"] for c in cards)
    vram_used = sum(c["used_gb"] for c in cards)
    vram = {
        "total_gb": round(vram_total, 2),
        "used_gb": round(vram_used, 2),
        "percent": _pct(vram_used, vram_total),
        "cards": cards,
    }
    return {
        "ram": ram,
        "vram": vram,
        # Flat aliases: convenient for the header badge and older clients.
        "ram_total_gb": ram["total_gb"],
        "ram_used_gb": ram["used_gb"],
        "ram_percent": ram["percent"],
        "vram_total_gb": vram["total_gb"],
        "vram_used_gb": vram["used_gb"],
        "vram_percent": vram["percent"],
        "gpus": cards,
        "available": bool(ram["total_gb"] or vram["total_gb"]),
        # True on Apple Silicon: the "VRAM" budget is wired system RAM.
        "unified": unified,
        "time": time.time(),
    }


def memory_badge(mem: dict | None = None) -> str:
    """The compact one-line header string: `VRAM: X.X / Y.Y GB | RAM: ...`."""
    mem = mem or get_hardware_memory()
    vram, ram = mem.get("vram", {}), mem.get("ram", {})
    return (f"VRAM: {vram.get('used_gb', 0):.1f} / "
            f"{vram.get('total_gb', 0):.1f} GB | "
            f"RAM: {ram.get('used_gb', 0):.1f} / "
            f"{ram.get('total_gb', 0):.1f} GB")


def _host_is_loopback(host: str) -> bool:
    """True for a loopback host name/address (localhost, 127.0.0.0/8, ::1)."""
    text = str(host or "").strip().lower().strip("[]")
    if not text:
        return False
    if text in ("localhost", "::1", "0.0.0.0"):
        return True
    if text.startswith("127."):
        return True
    return False


def is_remote_server_url(base_url: str) -> bool:
    """True when `base_url` is a network server on another machine.

    A private-LAN endpoint is still "local" for lifecycle purposes
    (`is_local_url`), but its GPU counters are not readable from this host.
    Loopback addresses report hardware normally; any other host is remote."""
    host = _host(base_url)
    return bool(host) and not _host_is_loopback(host)


def is_remote_server_state(state) -> bool:
    """True when a probed server row points at a non-loopback host."""
    if not isinstance(state, dict):
        return False
    return is_remote_server_url(str(state.get("base_url") or ""))


def _hardware_unknown_label() -> str:
    """The localized "remote server: hardware unknown" label, English-safe."""
    try:
        from . import i18n
        return i18n.t("tui.servers.hardware_unknown")
    except Exception:
        return "remote server: hardware unknown"


def hardware_label(mem: dict | None = None,
                   states: list[dict] | None = None) -> str:
    """The hardware summary, distinguishing unknown remote VRAM from zero.

    A machine with no DRM/sysfs GPU counters reports `0.0 / 0.0 GB`; when at
    least one configured server is remote (its VRAM cannot be read from this
    host), that zero is not a real measurement. Report the localized
    "remote server: hardware unknown" label instead."""
    mem = mem or get_hardware_memory()
    vram_total = float((mem.get("vram") or {}).get("total_gb", 0) or 0)
    if vram_total <= 0 and any(is_remote_server_state(s) for s in states or ()):
        return _hardware_unknown_label()
    return memory_badge(mem)


# --- configured servers -------------------------------------------------------

def _provider_of(name: str, body) -> str:
    provider = str(_mapping_get(body, "provider", "") or
                   _mapping_get(body, "server_type", "") or "").lower()
    if provider:
        return provider
    return str(name or "").lower()


def _kind_for(name: str, provider: str, base_url: str) -> str:
    """Classify a configured local server for lifecycle endpoints."""
    text = " ".join((str(provider or "").lower(),
                     str(name or "").lower())).replace("_", "-")
    if "strata" in text:
        return "strata"
    if "avalon" in text:
        return "avalon"
    if "lemonade" in text or "lemond" in text:
        return "lemonade"
    if "llama-server" in text or "llama-cpp" in text or "llamacpp" in text \
            or "llama.cpp" in text:
        return "llama-server"
    if "ollama" in text:
        return "ollama"
    if "lm-studio" in text or "lmstudio" in text:
        return "lmstudio"
    if "vllm" in text:
        return "vllm"
    if "sglang" in text:
        return "sglang"
    if "mlx" in text:
        return "mlx-lm"
    if "local-moe" in text or "localmoe" in text:
        return "local-moe"
    if "local" in text:
        return "local"
    return "custom"


def _active_provider(config, profiles, active_profile: str) -> str:
    """The active profile's own provider/server_type, when it has one.

    The active profile is expanded into the config on load, but a hand-built
    Config (and some GUI paths) carries only cfg.base_url/model. Prefer the
    profile body's explicit key, then the config's, then let the caller's
    name fallback classify the server as before."""
    body = (profiles.get(active_profile)
            if isinstance(profiles, dict) and active_profile else None)
    for source in (body, config):
        if source is None:
            continue
        value = str(_mapping_get(source, "provider", "")
                    or _mapping_get(source, "server_type", "") or "")
        if value.strip():
            return value.strip().lower()
    return ""


def configured_local_servers(config, *, include_inactive: bool = False
                            ) -> list[dict]:
    """Local endpoints that are in scope for passive enumeration.

    By default only the selected profile's endpoint is returned: imported or
    otherwise unselected profiles stay inert during ordinary ask, startup,
    settings/listing and background status polling. `include_inactive=True`
    is the explicit opt-in for discovery/action callers that need to resolve
    every configured profile (for example an explicit load/unload target).
    A hand-built config with no selected profile keeps the historical
    all-profiles enumeration. One entry per normalized URL; the model ids
    and profile names that point there ride along."""
    if config is None:
        return []
    profiles = _mapping_get(config, "profiles", {}) or {}
    active_profile = str(_mapping_get(config, "active_profile", "") or "").strip()
    default_profile = str(_mapping_get(config, "default_profile", "") or "").strip()
    selected = active_profile or default_profile
    servers: dict[str, dict] = {}

    def add(name: str, body, active: bool = False, provider_hint: str = ""):
        base = str(_mapping_get(body, "base_url", "") or "")
        if not base:
            # A profile that only names a model lives on the config's server.
            base = str(_mapping_get(config, "base_url", "") or "")
        provider = provider_hint or _provider_of(name, body)
        # Pass the provider label through: an explicit local provider keeps a
        # tunneled / non-loopback GPU endpoint classified as local (ARCH-09).
        if not base or not is_local_url(base, provider):
            return
        key = normalize_url(base)
        new_kind = _kind_for(name, provider, base)
        if key not in servers:
            servers[key] = {
                "name": name or _host(base) or "local",
                "provider": provider,
                "kind": new_kind,
                "base_url": base,
                "api_key": str(_mapping_get(body, "api_key", "") or ""),
                "api_key_env": str(_mapping_get(body, "api_key_env", "") or ""),
                "api_key_keyring": str(_mapping_get(body, "api_key_keyring", "") or ""),
                "load_cmd": str(_mapping_get(body, "load_cmd", "") or ""),
                "unload_cmd": str(_mapping_get(body, "unload_cmd", "") or ""),
                "models": [],
                "profiles": [],
                "active": False,
            }
        rec = servers[key]
        # Several profiles may point at one URL. A later profile that names a
        # concrete runtime upgrades a generic custom/local record, so lifecycle
        # routing reaches the right native endpoint (Strata /v1/unload vs a
        # bare OpenAI shim).
        if rec.get("kind") in ("custom", "local") \
                and new_kind in _CONCRETE_KINDS:
            rec["kind"] = new_kind
            rec["provider"] = provider
        model = str(_mapping_get(body, "model", "") or "")
        if model and model not in rec["models"]:
            rec["models"].append(model)
        if name and name not in rec["profiles"]:
            rec["profiles"].append(name)
        for key_name in ("load_cmd", "unload_cmd"):
            value = str(_mapping_get(body, key_name, "") or "")
            if value and not rec.get(key_name):
                rec[key_name] = value
        if not rec.get("api_key"):
            rec["api_key"] = str(_mapping_get(body, "api_key", "") or "")
        if not rec.get("api_key_env"):
            rec["api_key_env"] = str(
                _mapping_get(body, "api_key_env", "") or "")
        if not rec.get("api_key_keyring"):
            rec["api_key_keyring"] = str(
                _mapping_get(body, "api_key_keyring", "") or "")
        if active:
            rec["active"] = True
            if not rec.get("load_cmd"):
                rec["load_cmd"] = str(
                    _mapping_get(config, "load_cmd", "") or "")
            if not rec.get("unload_cmd"):
                rec["unload_cmd"] = str(
                    _mapping_get(config, "unload_cmd", "") or "")

    if include_inactive or not selected:
        add(active_profile or "active", config, active=True,
            provider_hint=_active_provider(config, profiles, active_profile))
        for name, body in profiles.items():
            if isinstance(body, dict):
                add(str(name), body)
        return list(servers.values())

    body = profiles.get(selected) if isinstance(profiles, dict) else None
    body = body if isinstance(body, dict) else {}
    # Effective active body: the config's resolved fields with the selected
    # profile's explicit values on top. A profile's endpoint is used unless
    # the config's base_url came from a higher-precedence source (env/CLI).
    eff = {}
    for key in ("base_url", "model", "api_key", "api_key_env",
                "api_key_keyring", "load_cmd", "unload_cmd"):
        value = _mapping_get(config, key, "")
        if value not in ("", None):
            eff[key] = value
    for key, value in body.items():
        if key != "base_url" and value not in ("", None):
            eff[key] = value
    cfg_base = str(_mapping_get(config, "base_url", "") or "")
    body_base = str(_mapping_get(body, "base_url", "") or "")
    sources = _mapping_get(config, "sources", {}) or {}
    base_source = (str(sources.get("base_url", "") or "")
                   if isinstance(sources, dict) else "")
    if body_base and (not cfg_base or not base_source
                      or base_source == "default"):
        eff["base_url"] = body_base
    else:
        eff["base_url"] = cfg_base or body_base
    if eff.get("base_url"):
        add(selected, eff, active=True,
            provider_hint=_active_provider(config, profiles, selected))
    return list(servers.values())


def _resolve_server(target, config=None) -> dict | None:
    """Find one configured server by name, profile, base_url, kind, or provider
    label. `target` may itself be a state dict. Passive resolution uses the
    selected endpoint; an explicit target may also resolve an inactive
    configured profile so the user's direct action reaches it."""
    if isinstance(target, dict) and target.get("base_url"):
        return target
    text = str(target or "").strip()
    states = configured_local_servers(config)
    if not text:
        return states[0] if len(states) == 1 else None
    key = normalize_url(text)
    for state in states:
        if key and normalize_url(state["base_url"]) == key:
            return state
        names = [state.get("name", ""), state.get("provider", ""),
                 state.get("kind", ""), *state.get("profiles", [])]
        if any(text.lower() == str(n).lower() for n in names if n):
            return state
    if config is not None:
        all_states = configured_local_servers(config, include_inactive=True)
        for state in all_states:
            if key and normalize_url(state["base_url"]) == key:
                return state
            names = [state.get("name", ""), state.get("provider", ""),
                     state.get("kind", ""), *state.get("profiles", [])]
            if any(text.lower() == str(n).lower() for n in names if n):
                return state
    # A URL that is not in the config: still a legitimate explicit target.
    if text.lower().startswith(("http://", "https://")) \
            and is_local_url(text):
        provider = "custom"
        return {"name": _host(text) or text, "provider": provider,
                "kind": _kind_for("", provider, text), "base_url": text,
                "api_key": "", "api_key_env": "", "load_cmd": "",
                "unload_cmd": "", "models": [], "profiles": [],
                "active": False}
    return None


def _models_from_payload(payload, kind: str = "") -> tuple[
        list[str], list[str], list[str]]:
    """(all model ids, resident model ids, loading model ids) from an
    OpenAI/Ollama/Lemonade payload. A resident marker wins; a single-model
    runtime with no marker is treated as holding that one model. A model in
    llama.cpp's `loading` state is reported separately, never as resident."""
    if payload is None:
        return [], [], []
    entries = []
    explicit_loaded: list[str] = []
    # A single-model payload (`/health`, `/props`) may name its model while
    # reporting `loaded: false` (Strata does when its idle timer unloaded it):
    # that id belongs in the listing, never in the resident set.
    named_ids: list[str] = []
    named_not_loaded: set[str] = set()
    if isinstance(payload, list):
        entries = [m for m in payload if isinstance(m, dict)]
    elif isinstance(payload, dict):
        for key in ("loaded_models", "resident_models", "models_loaded",
                    "all_models_loaded"):
            value = payload.get(key)
            if isinstance(value, list):
                for item in value:
                    text = (item.get("id") or item.get("model")
                            or item.get("name") if isinstance(item, dict)
                            else item)
                    if text:
                        explicit_loaded.append(str(text))
        raw = payload.get("data")
        if raw is None:
            raw = payload.get("models")
        if isinstance(raw, dict):
            raw = [raw]
        if isinstance(raw, list):
            entries = [m for m in raw if isinstance(m, dict)]
        else:
            for key in ("model", "id", "name"):
                if payload.get(key):
                    named = str(payload[key])
                    if payload.get("loaded") is False:
                        named_ids.append(named)
                        named_not_loaded.add(named)
                    else:
                        explicit_loaded.append(named)
                    break
    ids: list[str] = []
    loaded: list[str] = list(dict.fromkeys(explicit_loaded))
    loading: list[str] = []
    # A model the server explicitly reports as not resident. The single-model
    # fallback below must not override that signal (Strata lists its idle
    # model as `status: {"value": "unloaded"}` or `loaded: false`).
    not_loaded: set[str] = set(named_not_loaded)
    for mid in [*explicit_loaded, *named_ids]:
        if mid not in ids:
            ids.append(mid)
    for entry in entries:
        mid = str(entry.get("id") or entry.get("model")
                  or entry.get("name") or "")
        if not mid:
            continue
        if mid not in ids:
            ids.append(mid)
        marker = None
        for key in ("loaded_in_memory", "loaded", "resident", "in_memory",
                    "is_loaded"):
            if key in entry:
                marker = bool(entry.get(key))
                break
        raw_status = entry.get("status")
        if isinstance(raw_status, dict):
            # Strata/Avalon (and llama.cpp's router) nest the marker:
            # {"status": {"value": "loaded" | "unloaded" | "loading"}}.
            raw_status = raw_status.get("value") or raw_status.get("state") or ""
        state = str(entry.get("state") or raw_status or "").lower()
        if state in ("loading", "loading_in_memory", "loading_weights"):
            marker = False
            if mid not in loading:
                loading.append(mid)
        elif marker is None and state in ("loaded", "resident", "ready"):
            marker = True
        elif marker is None and state in ("unloaded", "idle", "not_loaded",
                                          "not-loaded"):
            marker = False
        if marker is not None and not marker:
            not_loaded.add(mid)
        if marker:
            if mid not in loaded:
                loaded.append(mid)
    # A llama-server / Strata / Avalon daemon serves its one resident model
    # and exposes no loaded flag. Lemonade lists every downloaded recipe, so
    # an absent marker there must not mean "all resident". A model in the
    # loading state is not resident yet, so it is excluded from the fallback.
    if not loaded and ids and (len(ids) == 1 or kind in
                               ("llama-server", "strata", "avalon",
                                "local-moe")):
        loaded = [m for m in ids
                  if m not in loading and m not in not_loaded]
    return ids, loaded, loading


def _lemonade_health_residents(root: str, headers: dict, left
                               ) -> tuple[list[str], list[str]] | None:
    """(resident ids, pinned ids) from Lemonade's health endpoint.

    `/v1/models` lists every downloaded recipe and often carries no resident
    flag; `/api/v1/health` (also spelled `/v1/health`) reports the authoritative
    `all_models_loaded` array. Parsing it means the GUI/TUI rows show the real
    resident set and Eject/Unload act on models that are actually in VRAM.
    Returns None when the endpoint is absent/malformed, so a caller never
    replaces a good `/v1/models` listing with an empty guess."""
    for path in ("/v1/health", "/api/v1/health"):
        if left() <= 0:
            return None
        try:
            resp = requests.get(root + path, headers=headers, timeout=left())
        except Exception:
            continue
        if getattr(resp, "status_code", 0) != 200:
            continue
        try:
            payload = resp.json()
        except Exception:
            continue
        if not isinstance(payload, dict) \
                or "all_models_loaded" not in payload:
            continue
        raw = payload.get("all_models_loaded")
        if isinstance(raw, dict):
            raw = [raw]
        if not isinstance(raw, list):
            continue
        loaded: list[str] = []
        pinned: list[str] = []
        for entry in raw:
            if isinstance(entry, str):
                name = entry
                pin = False
            elif isinstance(entry, dict):
                name = (entry.get("model_name") or entry.get("id")
                        or entry.get("model"))
                pin = bool(entry.get("pinned"))
            else:
                continue
            if not name:
                continue
            text = str(name)
            if text not in loaded:
                loaded.append(text)
            if pin and text not in pinned:
                pinned.append(text)
        return loaded, pinned
    return None


# --- per-runtime adapters (WP-8110) ------------------------------------------
#
# Each self-hosted runtime exposes health/residency/load/unload (and, where
# applicable, KV-slot) on its OWN endpoints. The adapters below isolate those
# per-runtime surfaces so the shared probe/action code never has to know an
# individual daemon's spelling, and so one runtime's peculiarity can never
# break another. Every call is best-effort and returns empty/offline on any
# failure, never raises.

def _extend_unique(target: list[str], values) -> list[str]:
    """Append `values` to `target`, preserving order and uniqueness."""
    for value in values:
        if value and value not in target:
            target.append(value)
    return target


def _probe_ollama(root: str, headers: dict, left) -> tuple[bool, list[str], list[str]]:
    """(online, all model ids, resident model ids) from Ollama.

    ``/api/tags`` lists every downloaded model; ``/api/ps`` lists the models
    currently held in memory (resident). A model listed by tags but not ps is
    downloaded, not loaded."""
    online = False
    ids: list[str] = []
    loaded: list[str] = []
    if left() <= 0:
        return False, [], []
    try:
        resp = requests.get(root + "/api/tags", headers=headers, timeout=left())
    except Exception:
        return False, [], []
    if getattr(resp, "status_code", 0) == 200:
        online = True
        try:
            payload = resp.json()
        except Exception:
            payload = None
        if isinstance(payload, dict):
            for model in payload.get("models") or []:
                if isinstance(model, dict) and model.get("name"):
                    name = str(model["name"])
                    if name not in ids:
                        ids.append(name)
    if left() > 0:
        try:
            resp = requests.get(root + "/api/ps", headers=headers, timeout=left())
        except Exception:
            resp = None
        if getattr(resp, "status_code", 0) == 200:
            online = True
            try:
                payload = resp.json()
            except Exception:
                payload = None
            if isinstance(payload, dict):
                for model in payload.get("models") or []:
                    if isinstance(model, dict) and model.get("name"):
                        name = str(model["name"])
                        if name not in loaded:
                            loaded.append(name)
    return online, ids, loaded


def _probe_lmstudio(root: str, headers: dict, left) -> tuple[bool, list[str], list[str]]:
    """(online, model ids, resident model ids) from LM Studio's ``/api/v0/models``."""
    if left() <= 0:
        return False, [], []
    try:
        resp = requests.get(root + "/api/v0/models", headers=headers,
                            timeout=left())
    except Exception:
        return False, [], []
    if getattr(resp, "status_code", 0) != 200:
        return False, [], []
    try:
        payload = resp.json()
    except Exception:
        return False, [], []
    ids: list[str] = []
    loaded: list[str] = []
    if isinstance(payload, dict):
        for model in payload.get("data") or []:
            if not isinstance(model, dict):
                continue
            mid = str(model.get("id") or model.get("identifier")
                      or model.get("model") or model.get("path") or "")
            if not mid:
                continue
            if mid not in ids:
                ids.append(mid)
            state = str(model.get("state") or model.get("status") or "").lower()
            if model.get("loaded") or state in ("loaded", "running"):
                if mid not in loaded:
                    loaded.append(mid)
    return True, ids, loaded


def _probe_llama_slots(root: str, headers: dict, left) -> tuple[
        bool, list[str], list[dict]]:
    """(online, [resident model id], kv_slots) from llama.cpp.

    ``/props`` names the single served model; ``/slots`` reports the KV-cache
    slots (each with an id and state). The slots are surfaced as ``kv_slots``
    on the probe row so the TUI/GUI can show KV pressure, but never as model
    ids."""
    online = False
    model_ids: list[str] = []
    slots: list[dict] = []
    if left() <= 0:
        return False, [], []
    try:
        resp = requests.get(root + "/props", headers=headers, timeout=left())
    except Exception:
        return False, [], []
    if getattr(resp, "status_code", 0) == 200:
        online = True
        try:
            payload = resp.json()
        except Exception:
            payload = None
        if isinstance(payload, dict):
            mid = (payload.get("model") or payload.get("model_path")
                   or payload.get("model_alias") or "")
            if mid:
                model_ids.append(str(mid))
            settings = payload.get("default_generation_settings") or {}
            if isinstance(settings, dict):
                mid = settings.get("model") or ""
                if mid and str(mid) not in model_ids:
                    model_ids.append(str(mid))
    if left() > 0:
        try:
            resp = requests.get(root + "/slots", headers=headers, timeout=left())
        except Exception:
            resp = None
        if getattr(resp, "status_code", 0) == 200:
            online = True
            try:
                payload = resp.json()
            except Exception:
                payload = None
            if isinstance(payload, list):
                for slot in payload:
                    if not isinstance(slot, dict):
                        continue
                    entry = {k: slot.get(k) for k in
                             ("id", "state", "n_ctx", "n_past", "cache_tokens",
                              "model")}
                    slots.append({k: v for k, v in entry.items()
                                  if v is not None})
    return online, model_ids, slots


def _single_daemon_kinds() -> tuple[str, ...]:
    """Runtimes that serve exactly one model per process and expose no
    load/unload or multi-model residency API. Their resident model is the one
    ``/v1/models`` advertises."""
    return ("vllm", "mlx-lm")


def _probe_server(server: dict, timeout: float = PROBE_TIMEOUT) -> dict:
    """Probe one server for reachability and resident models. Never raises."""
    base = str(server.get("base_url") or "")
    root = _root(base)
    headers = _headers_for(server)
    deadline = time.monotonic() + max(0.05, float(timeout or PROBE_TIMEOUT))

    def left() -> float:
        return max(0.0, deadline - time.monotonic())

    base_v1 = base.rstrip("/")
    if not re.search(r"/(?:api/)?v1$", base_v1):
        base_v1 = root + "/v1"
    urls = [
        base_v1 + "/models",
        root + "/v1/models",
        root + "/models",
        root + "/api/v1/models",
    ]
    # Deduplicate while keeping the preferred order.
    urls = list(dict.fromkeys(urls))
    online = False
    ids: list[str] = []
    loaded: list[str] = []
    loading: list[str] = []
    model_metadata: dict[str, dict] = {}
    auth_required = False
    kind_raw = (server.get("kind") or server.get("provider")
                or server.get("type") or "")
    kind = (_kind_for("", str(kind_raw), base) if kind_raw else "custom")

    def _absorb_metadata(payload) -> None:
        try:
            from . import imagegen
            parsed = imagegen.metadata_from_payload(payload)
        except Exception:
            return
        for mid, meta in (parsed or {}).items():
            if not isinstance(meta, dict):
                continue
            slot = model_metadata.setdefault(str(mid), {})
            for key, value in meta.items():
                if value and not slot.get(key):
                    slot[key] = value

    for url in urls:
        if left() <= 0:
            break
        try:
            resp = requests.get(url, headers=headers, timeout=left())
        except Exception:
            continue
        status = int(getattr(resp, "status_code", 0) or 0)
        if status == 401:
            # The OpenAI listing is behind an API key (Strata/Avalon): the
            # server is still there, but the listing needs a credential.
            auth_required = True
        if status != 200:
            continue
        online = True
        try:
            payload = resp.json()
        except Exception:
            payload = None
        if kind in ("custom", "local") and isinstance(payload, dict):
            entries = payload.get("data") or payload.get("models") or []
            if isinstance(entries, list) and any(
                    str(m.get("owned_by", "")).lower() == "lemonade"
                    for m in entries if isinstance(m, dict)):
                kind = "lemonade"
        _absorb_metadata(payload)
        got_ids, got_loaded, got_loading = _models_from_payload(payload, kind)
        for mid in got_ids:
            if mid not in ids:
                ids.append(mid)
        for mid in got_loaded:
            if mid not in loaded:
                loaded.append(mid)
        for mid in got_loading:
            if mid not in loading:
                loading.append(mid)
        if ids or loaded:
            break
    if not online:
        # A health endpoint still proves the daemon is up even when it does
        # not list models.
        for path in ("/health", "/api/v1/health", "/v1/health"):
            if left() <= 0:
                break
            try:
                resp = requests.get(root + path, headers=headers,
                                    timeout=left())
            except Exception:
                continue
            if getattr(resp, "status_code", 0) == 200:
                online = True
                try:
                    payload = resp.json()
                except Exception:
                    payload = None
                # Strata/Avalon name their service on the public /health
                # endpoint. Upgrade the kind BEFORE parsing so the single-model
                # fallback in _models_from_payload runs with the right runtime,
                # and reuse this payload so /health is never requested twice.
                if kind in ("custom", "local") and isinstance(payload, dict):
                    service = str(payload.get("service") or "").lower()
                    if service in ("strata", "avalon"):
                        kind = service
                _absorb_metadata(payload)
                got_ids, got_loaded, got_loading = _models_from_payload(
                    payload, kind)
                ids.extend(m for m in got_ids if m not in ids)
                loaded.extend(m for m in got_loaded if m not in loaded)
                loading.extend(m for m in got_loading if m not in loading)
                break
    if online and kind in ("custom", "local"):
        # A profile created through a generic flow may not carry a provider
        # label, yet /v1/models answered. Strata/Avalon name their service on
        # the public /health endpoint, so upgrade the kind for the UI and
        # lifecycle routing.
        if left() > 0:
            try:
                resp = requests.get(root + "/health", headers=headers,
                                    timeout=left())
            except Exception:
                resp = None
            if getattr(resp, "status_code", 0) == 200:
                try:
                    service = str((resp.json() or {}).get("service") or "")
                except Exception:
                    service = ""
                if service.lower() in ("strata", "avalon"):
                    kind = service.lower()
    pinned: list[str] = []
    if online and kind in ("lemonade", "lemond"):
        parsed = _lemonade_health_residents(root, headers, left)
        if parsed is not None:
            health_loaded, pinned = parsed
            # `all_models_loaded` is authoritative for residency. A model in
            # the middle of loading is not resident yet, so keep it out of the
            # loaded set even if the health body lists it optimistically.
            loaded = [m for m in health_loaded if m not in loading]
    elif online and kind in ("custom", "local"):
        # A generic profile can point at Lemonade without a provider label.
        # The health body's `all_models_loaded` identifies it (and supplies
        # the residents `/v1/models` may have listed without markers).
        parsed = _lemonade_health_residents(root, headers, left)
        if parsed is not None:
            kind = "lemonade"
            health_loaded, pinned = parsed
            loaded = [m for m in health_loaded if m not in loading]
    # --- per-runtime adapter probes (WP-8110) ---------------------------------
    # Ollama and LM Studio expose residency on native endpoints the generic
    # /v1/models listing cannot see; llama.cpp reports its KV slots. vLLM and
    # MLX-LM are single-model daemons whose one served model is resident.
    kv_slots: list[dict] = []
    if kind == "ollama":
        o_online, oids, oloaded = _probe_ollama(root, headers, left)
        online = online or o_online
        _extend_unique(ids, oids)
        if oloaded:
            loaded = [m for m in oloaded if m not in loading]
    elif kind == "lmstudio":
        lm_online, lids, lloaded = _probe_lmstudio(root, headers, left)
        online = online or lm_online
        _extend_unique(ids, lids)
        if lloaded:
            loaded = [m for m in lloaded if m not in loading]
    elif kind == "llama-server":
        s_online, prop_ids, kv_slots = _probe_llama_slots(root, headers, left)
        online = online or s_online
        _extend_unique(ids, prop_ids)
        if prop_ids and not loaded:
            loaded = [m for m in prop_ids if m not in loading]
    elif kind in _single_daemon_kinds():
        # vLLM / MLX-LM serve one model per process; the /v1/models id IS the
        # resident model.
        if ids and not loaded:
            loaded = [m for m in ids if m not in loading]
    if online and kind in ("custom", "local"):
        # An unlabelled endpoint may still be Ollama or LM Studio: detect from
        # their native listing endpoints and upgrade the kind for the UI.
        ollama_online, oids, oloaded = _probe_ollama(root, headers, left)
        if ollama_online:
            kind = "ollama"
            _extend_unique(ids, oids)
            if oloaded:
                loaded = [m for m in oloaded if m not in loading]
        elif left() > 0:
            lm_online, lids, lloaded = _probe_lmstudio(root, headers, left)
            if lm_online:
                kind = "lmstudio"
                _extend_unique(ids, lids)
                if lloaded:
                    loaded = [m for m in lloaded if m not in loading]
    out = dict(server)
    out.update({
        "kind": kind,
        "online": bool(online),
        "status": "online" if online else "offline",
        "model_ids": ids,
        "models": ids,
        "loaded_models": loaded,
        "loaded_model": loaded[0] if len(loaded) == 1 else "",
        "resident_models": loaded,
        "all_models_loaded": loaded,
        "pinned_models": pinned,
        "loading_models": loading,
        "model_metadata": model_metadata,
        "kv_slots": kv_slots,
        "loaded": bool(loaded),
        "remote": is_remote_server_url(base),
        "auth_required": bool(auth_required),
    })
    if not online:
        out["error"] = "offline"
    return out


def list_server_states(config, timeout: float = PROBE_TIMEOUT, *,
                       include_inactive: bool = False) -> list[dict]:
    """Probe the selected configured local server and report its live state.

    Passive polling/default calls only reach the selected profile's endpoint
    (`configured_local_servers`); inactive imported profiles stay inert.
    `include_inactive=True` is the explicit opt-in for discovery tools that
    need every configured endpoint. Each row carries its name/kind/base_url,
    `online`, the model ids it advertises, and `loaded_models` (the resident
    set). Hosted endpoints and duplicate spellings of one server are not
    listed.

    With more than one server the probes run concurrently (a small thread
    pool), so an offline or still-loading server never stalls the rest; the
    results keep the configured order either way."""
    configured = configured_local_servers(config,
                                          include_inactive=include_inactive)
    if len(configured) <= 1:
        return [_probe_server(s, timeout=timeout) for s in configured]
    with ContextThreadPoolExecutor(max_workers=min(4, len(configured))) as pool:
        # executor.map yields results in submission order, not finish order.
        return list(pool.map(lambda s: _probe_server(s, timeout=timeout),
                             configured))


# --- lifecycle actions --------------------------------------------------------

def _post_json(url: str, headers: dict, payload: dict | None,
               timeout: float = ACTION_TIMEOUT):
    try:
        resp = requests.post(url, headers=headers, json=payload,
                             timeout=timeout)
    except Exception as exc:
        return False, f"{type(exc).__name__}: {str(exc)[:200]}", None
    body = ""
    try:
        body = str(getattr(resp, "text", "") or "")[:300]
    except Exception:
        pass
    ok = 200 <= int(getattr(resp, "status_code", 0)) < 300
    return ok, body or str(getattr(resp, "status_code", "")), resp


def _retry_next_spelling(resp, detail: str) -> bool:
    """Whether a lifecycle attempt may try the alternate endpoint spelling.

    Only an absent route (404), a connection failure or a timeout qualifies;
    a reachable server's real error (400/500, ...) is reported as-is so a
    side-effecting action can never fire twice."""
    if resp is not None:
        # The server answered: its status alone decides. Matching the body
        # text too would let a real 500 mentioning "404"/"timeout" re-arm
        # the retry and fire the side-effecting action a second time.
        try:
            status = int(getattr(resp, "status_code", 0) or 0)
        except (TypeError, ValueError):
            status = 0
        return status == 404
    # No response at all (_post_json caught a connection error/timeout):
    # classify by the exception text it produced.
    text = str(detail or "")
    return "404" in text or "Connection" in text or "Timeout" in text


def _run_hook(command: str, server: dict, model: str, cfg=None
              ) -> tuple[bool, str]:
    """Run a configured load/unload command with shell=False.

    `{model}` and `{server}` are textual substitutions, never shell syntax;
    shlex.split + shell=False keeps a project config from doing anything a
    plain argv cannot. The child gets the same allow-list-scrubbed
    environment as every other model-chosen command (`safety.child_env`),
    plus two names that cannot alias a `PEDACITO_<KEY>` config override:
    `PEDACITO_SERVER_NAME` and `PEDACITO_MODEL_PATH`.
    """
    text = str(command or "").strip()
    if not text:
        return False, "no command configured"
    server_url = str(server.get("base_url") or "")
    if isinstance(command, (list, tuple)):
        argv = [str(part) for part in command]
    else:
        try:
            # The canonical splitter: POSIX shlex quoting on POSIX, non-POSIX
            # + quote stripping on Windows so path backslashes survive.
            argv = proc.split_command(text)
        except ValueError as exc:
            return False, f"cannot parse command: {exc}"
    # Substitute per-token AFTER splitting, so spaces or quotes inside `model`
    # / the server URL stay inside one argv element instead of injecting
    # extra arguments.
    argv = [tok.replace("{model}", model or "").replace("{server}", server_url)
            for tok in argv]
    if not argv:
        return False, "empty command"
    env = safety.child_env(cfg, extra={
        "PEDACITO_SERVER_NAME": str(
            server.get("name") or server.get("base_url") or ""),
        "PEDACITO_MODEL_PATH": model or "",
    })
    try:
        sp = subprocess.run(
            argv, shell=False, capture_output=True, text=True,
            encoding="utf-8", errors="replace",
            timeout=COMMAND_TIMEOUT,
            env=env)
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"{type(exc).__name__}: {str(exc)[:200]}"
    detail = (sp.stdout or sp.stderr or "").strip()[:300]
    return sp.returncode == 0, detail or f"exit {sp.returncode}"


def _known_model(server: dict, model: str) -> str:
    model = str(model or "").strip()
    if model:
        return model
    models = [str(m) for m in (server.get("loaded_models")
                               or server.get("models") or []) if m]
    if len(models) == 1:
        return models[0]
    return ""


def _clamp_timeout_to_deadline(timeout: float) -> float:
    """Clamp a control-plane timeout to the active run's remaining deadline, so
    a model load/unload never runs past a run deadline (session_ctx.RunBudget).
    Returns the original timeout when no deadline is bound or it has passed."""
    try:
        from . import session_ctx
        rb = session_ctx.current_run_budget()
        if rb is not None and rb.deadline_monotonic is not None:
            remaining = float(rb.deadline_monotonic) - time.monotonic()
            if remaining <= 0:
                return 0.05
            return min(float(timeout), remaining)
    except Exception:
        pass
    return timeout


def _lemonade_action(server: dict, action: str,
                     model: str) -> tuple[bool, str, str]:
    root = _root(str(server.get("base_url") or ""))
    headers = _headers_for(server, internal=action in ("pin", "unpin"))
    if action in ("pin", "unpin"):
        # Lemonade's pin endpoint is internal and takes a boolean state;
        # `/api/v1/internal/pin` is the alternate spelling older builds use.
        payload = {"model_name": model, "pinned": action == "pin"}
        urls = (root + "/internal/pin", root + "/api/v1/internal/pin")
        timeout = ACTION_TIMEOUT
    else:
        payload = {"model_name": model} if model else {}
        urls = (root + f"/v1/{action}", root + f"/api/v1/{action}")
        timeout = LOAD_TIMEOUT if action == "load" else ACTION_TIMEOUT
    timeout = _clamp_timeout_to_deadline(timeout)
    for url in urls:
        ok, detail, resp = _post_json(url, headers, payload, timeout=timeout)
        if ok:
            return True, f"POST {url}", detail
        if not _retry_next_spelling(resp, detail):
            # A reachable server answered with a real error: report it rather
            # than trying a different spelling that may load or pin twice.
            return False, f"POST {url}", detail
    return False, "lemonade", "no lifecycle endpoint answered"


def _llama_action(server: dict, action: str,
                  model: str) -> tuple[bool, str, str]:
    root = _root(str(server.get("base_url") or ""))
    headers = _headers_for(server)
    payload = {"model": model} if model else {}
    for url in (root + f"/models/{action}", root + f"/v1/models/{action}"):
        ok, detail, resp = _post_json(
            url, headers, payload,
            timeout=_clamp_timeout_to_deadline(
                LOAD_TIMEOUT if action == "load" else ACTION_TIMEOUT))
        if ok:
            return True, f"POST {url}", detail
        if not _retry_next_spelling(resp, detail):
            return False, f"POST {url}", detail
    return False, "llama-server", "no lifecycle endpoint answered"


def _generic_action(server: dict, action: str,
                    model: str) -> tuple[bool, str, str]:
    """Strata/Avalon/custom: try the OpenAI-ish lifecycle endpoints first.

    Strata/Avalon are single-model servers whose ``POST /v1/unload`` accepts
    ``{}`` (and ``?wait=15`` to block until weights finish releasing) and
    returns 404 if a ``model`` string does not match the server's exact
    internal id. Try empty-body ``/v1/unload`` for those runtimes so cross-
    server auto-evict never misfires on a profile/model spelling difference.

    The alternate spelling is tried only when the server gave no answer at all
    (404, connection failure or timeout), exactly like the Lemonade and
    llama.cpp paths. A real answer -- notably Strata's 401 when the profile
    has no API key -- is returned as-is instead of being flattened into "no
    lifecycle endpoint answered", and a side-effecting load is never fired
    twice after an error.
    """
    root = _root(str(server.get("base_url") or ""))
    headers = _headers_for(server)
    kind = str(server.get("kind") or server.get("provider")
               or server.get("type") or "").lower()
    is_strata = kind in ("strata", "avalon", "local-moe", "local_moe",
                         "localmoe")
    candidates = []
    if action == "unload":
        if is_strata:
            candidates = [("/v1/unload?wait=15", {}),
                          ("/v1/unload", {}),
                          ("/models/unload", {"model": model} if model else {})]
        else:
            candidates = [("/v1/unload", {"model": model} if model else {})]
            if model:
                candidates.append(("/v1/unload", {}))
            candidates.append(
                ("/models/unload", {"model": model} if model else {}))
    else:
        candidates = [("/v1/load", {"model": model} if model else {}),
                      ("/models/load", {"model": model} if model else {})]
    method, detail = "generic", "no lifecycle endpoint answered"
    for path, payload in candidates:
        url = root + path
        ok, answer, resp = _post_json(
            url, headers, payload,
            timeout=_clamp_timeout_to_deadline(
                LOAD_TIMEOUT if action == "load" else ACTION_TIMEOUT))
        if ok:
            return True, f"POST {url}", answer
        code = int(getattr(resp, "status_code", 0) or 0)
        method = f"POST {url}"
        detail = f"{code}: {answer}" if code and str(answer) else answer
        lowered = str(detail or "").lower()
        if "401" in lowered or "authentication" in lowered \
                or "api key" in lowered:
            detail = (f"{detail}; this server requires an API key -- set "
                      "api_key (or api_key_env) in the profile")
            break
        if not _retry_next_spelling(resp, answer):
            break
    return False, method, detail


def _ollama_action(server: dict, action: str,
                   model: str) -> tuple[bool, str, str]:
    """Ollama load/unload via the native ``/api/generate`` keep_alive control.

    ``keep_alive: 0`` asks Ollama to evict the model from memory after the
    (empty) generation; a positive keep_alive warms it resident. There is no
    ``/load`` route: the generate call itself is the lifecycle action."""
    root = _root(str(server.get("base_url") or ""))
    headers = _headers_for(server)
    payload = {"model": model, "keep_alive": 0} if action == "unload" \
        else {"model": model, "keep_alive": "30m"}
    timeout = _clamp_timeout_to_deadline(
        ACTION_TIMEOUT if action == "unload" else LOAD_TIMEOUT)
    ok, detail, _resp = _post_json(root + "/api/generate", headers, payload,
                                   timeout=timeout)
    method = "POST /api/generate (keep_alive: 0)" if action == "unload" \
        else "POST /api/generate (keep_alive)"
    return ok, method, detail


def _lmstudio_action(server: dict, action: str,
                     model: str) -> tuple[bool, str, str]:
    """LM Studio load/unload via ``/api/v0/models/load`` / ``/api/v0/models/unload``."""
    root = _root(str(server.get("base_url") or ""))
    headers = _headers_for(server)
    payload = {"model": model} if model else {}
    timeout = _clamp_timeout_to_deadline(
        ACTION_TIMEOUT if action == "unload" else LOAD_TIMEOUT)
    ok, detail, _resp = _post_json(
        root + f"/api/v0/models/{action}", headers, payload, timeout=timeout)
    return ok, f"POST /api/v0/models/{action}", detail


def _single_daemon_action(server: dict, action: str,
                          model: str) -> tuple[bool, str, str]:
    """vLLM / MLX-LM: one model per process, no native load/unload API.

    A clean no-op with a reason when no lifecycle hook is configured, so
    cross-server eviction and the GUI/TUI never invent an endpoint for these
    runtimes. When ``load_cmd`` / ``unload_cmd`` is set, return ``ok=False`` so
    ``_server_action`` executes the configured hook instead of shadowing it."""
    kind = _kind_for("", str(server.get("kind") or server.get("provider")
                             or ""), str(server.get("base_url") or ""))
    label = {"vllm": "vLLM", "mlx-lm": "MLX-LM"}.get(kind, kind or "daemon")
    has_hook = bool(str(server.get(f"{action}_cmd") or "").strip())
    return (not has_hook, "none",
            f"{label} serves a single model per process and has no "
            f"{action} API; stop the process to release it")


def _server_action(server, action: str, model: str, config) -> dict:
    if not isinstance(server, dict) or not server.get("base_url"):
        server = _resolve_server(server, config)
    if not server:
        return {"ok": False, "action": action, "model": str(model or ""),
                "detail": "no such local server"}
    kind = str(server.get("kind") or server.get("provider")
               or server.get("type") or "custom")
    kind = _kind_for("", kind, str(server.get("base_url") or ""))
    if action in ("pin", "unpin") and kind != "lemonade":
        # Pinning is a Lemonade concept. Other runtimes have no equivalent,
        # so this is an ok no-op, never an invented endpoint or a hook.
        return {
            "ok": True,
            "action": action,
            "skipped": True,
            "server": server.get("name") or _host(
                server.get("base_url", "")),
            "kind": kind,
            "base_url": server.get("base_url", ""),
            "model": str(model or ""),
            "method": "none",
            "detail": "model pinning is Lemonade-only; nothing to do",
        }
    model = _known_model(server, model)
    if action in ("pin", "unpin"):
        if not model:
            return {
                "ok": False,
                "action": action,
                "server": server.get("name") or _host(
                    server.get("base_url", "")),
                "kind": kind,
                "base_url": server.get("base_url", ""),
                "model": "",
                "method": "none",
                "detail": f"no loaded model to {action}",
            }
        ok, method, detail = _lemonade_action(server, action, model)
    elif kind in ("lemonade", "lemond"):
        ok, method, detail = _lemonade_action(server, action, model)
    elif kind == "llama-server":
        ok, method, detail = _llama_action(server, action, model)
    elif kind == "ollama":
        ok, method, detail = _ollama_action(server, action, model)
    elif kind == "lmstudio":
        ok, method, detail = _lmstudio_action(server, action, model)
    elif kind in _single_daemon_kinds():
        ok, method, detail = _single_daemon_action(server, action, model)
    else:
        ok, method, detail = _generic_action(server, action, model)
    hook = str(server.get(f"{action}_cmd") or "").strip()
    if hook and (not ok or kind in _single_daemon_kinds()):
        hook_ok, hook_detail = _run_hook(hook, server, model, config)
        if hook_ok:
            ok, method, detail = True, f"command {action}_cmd", hook_detail
        else:
            ok = False
            detail = f"{detail}; {action}_cmd failed: {hook_detail}"
    return {
        "ok": bool(ok),
        "action": action,
        "server": server.get("name") or _host(server.get("base_url", "")),
        "kind": kind,
        "base_url": server.get("base_url", ""),
        "model": model,
        "method": method,
        "detail": detail,
    }


def _with_kind(server, kind: str, config):
    """Return `server` with `kind` applied to a copy, resolving a name or
    profile string through the config first (exactly like `pin_server_model`).
    An empty `kind` returns `server` unchanged and never resolves it."""
    if not kind:
        return server
    if isinstance(server, dict) and server.get("base_url"):
        return {**server, "kind": kind}
    resolved = _resolve_server(server, config)
    if resolved:
        return {**resolved, "kind": kind}
    return server


def _target_url(server, config) -> str:
    """The normalized base_url of `server` (resolving a name/profile string),
    or "" when it cannot be resolved."""
    if isinstance(server, dict) and server.get("base_url"):
        return normalize_url(str(server.get("base_url") or ""))
    resolved = _resolve_server(server, config)
    if resolved:
        return normalize_url(str(resolved.get("base_url") or ""))
    return ""


def _lease_protected(server, model: str, config) -> bool:
    """Whether the lease manager forbids evicting `model` from `server`.

    A live session's non-exclusive lease, a `do_not_evict` lease or a pinned
    model all protect the model from the auto-evict handshake. Best-effort:
    the manager is never the source of a raised exception."""
    try:
        from . import leases
        url = _target_url(server, config)
        if not url and isinstance(server, dict):
            url = normalize_url(str(server.get("base_url") or ""))
        if not url:
            return False
        return not leases.default_lease_manager().can_evict(url, model)
    except Exception:
        return False


def load_server_model(server, model: str = "", config=None, *,
                      evict_others: bool = False, kind: str = "") -> dict:
    """Load `model` on one local server (or the server's configured model).

    Lemonade: POST /v1/load {"model_name": model}. llama.cpp: POST
    /models/load {"model": model}. Strata/Avalon/custom: /v1/load then
    /models/load, then the profile's optional `load_cmd`.

    `kind` overrides the configured kind when a probe already identified the
    server (the GUI's Servers panel does this). `evict_others` runs the
    auto-evict handshake against every OTHER local server first -- respecting
    Lemonade's pinned models and never touching the target itself -- so the
    target's weights can claim the VRAM/RAM.

    After a successful load, the optional speed probe is scheduled once per
    (server, model) on a daemon thread unless `profile_probe_on_load` is
    false. It never blocks this call."""
    if kind:
        server = _with_kind(server, kind, config)
    if evict_others and config is not None \
            and bool(_mapping_get(config, "auto_evict_servers", True)):
        url = _target_url(server, config)
        if url:
            evict_other_local_servers(url, config)
    result = _server_action(server, "load", model, config)
    if (result.get("ok") and config is not None
            and bool(getattr(config, "profile_probe_on_load", True))):
        try:
            from . import profiler
            profiler.maybe_probe_async(
                config, base_url=str(result.get("base_url") or ""),
                model=str(result.get("model") or ""))
        except Exception:
            pass
    return result


def _unload_skipped(server, model: str, detail: str) -> dict:
    """The JSON-safe refusal result for a lease-protected unload."""
    return {"ok": False, "action": "unload", "skipped": True,
            "server": _mapping_get(server, "name"),
            "base_url": _mapping_get(server, "base_url", ""),
            "kind": _mapping_get(server, "kind", ""),
            "model": model, "method": "none",
            "detail": detail}


def unload_server_model(server, model: str = "", config=None, *,
                        kind: str = "") -> dict:
    """Unload one model (or every resident model) from a local server.

    Lemonade: POST /v1/unload {"model_name": model}; without a model it asks
    the server to unload its resident set. llama.cpp: POST /models/unload
    {"model": model}. Strata/Avalon/custom: /v1/unload then /models/unload,
    then the optional `unload_cmd`. Returns a JSON-safe result dict.

    `kind` overrides the configured kind when a probe already identified the
    server; leave it empty to use the profile's own classification.

    The unload runs under the lease manager's eviction guard (ARCH-14
    TOCTOU): the protection check and the HTTP unload are one atomic
    handshake, so a session cannot acquire the model in between."""
    if kind:
        server = _with_kind(server, kind, config)
    if not model:
        # Resolve the resident set from a state dict/configured server so
        # Lemonade gets an explicit model_name per model where possible.
        if not isinstance(server, dict) or not server.get("loaded_models"):
            state = _resolve_server(server, config)
            if state is not None:
                try:
                    state = _probe_server(state)
                except Exception:
                    state = None
                if state is not None:
                    server = state
        loaded = list(_mapping_get(server, "loaded_models", []) or [])
        if "loaded_models" in (server or {}) and len(loaded) > 1:
            results = [unload_server_model(server, m, config) for m in loaded]
            return {"ok": all(r.get("ok") for r in results),
                    "action": "unload", "server": _mapping_get(server, "name"),
                    "models": loaded, "results": results,
                    "detail": f"unloaded {sum(1 for r in results if r.get('ok'))}"
                              f" of {len(loaded)} model(s)"}
    leased_detail = ("model is leased by an active session; refusing "
                     "to unload")
    if _lease_protected(server, model, config):
        return _unload_skipped(server, model, leased_detail)
    mgr = None
    url = ""
    try:
        from . import leases
        url = _target_url(server, config)
        if not url and isinstance(server, dict):
            url = normalize_url(str(server.get("base_url") or ""))
        if url:
            mgr = leases.default_lease_manager()
    except Exception:
        mgr = None
    if mgr is not None and url:
        with mgr.eviction_lease(url, model) as allowed:
            if not allowed:
                return _unload_skipped(server, model, leased_detail)
            return _server_action(server, "unload", model, config)
    return _server_action(server, "unload", model, config)


def unload_all_local_servers(config, only_loaded: bool = True) -> list[dict]:
    """Unload every resident model on every configured local server."""
    results = []
    for state in list_server_states(config, include_inactive=True):
        if not state.get("online"):
            continue
        if only_loaded and not state.get("loaded_models"):
            continue
        results.append(unload_server_model(state, "", config))
    return results


def pin_server_model(server, model: str = "", pinned: bool = True,
                     config=None, kind: str = "") -> dict:
    """Pin or unpin a loaded model on a Lemonade server.

    Lemonade: POST /internal/pin with
    ``{"model_name": model, "pinned": true|false}``; when the old spelling is
    needed, ``/api/v1/internal/pin`` is tried after a 404, connection failure
    or timeout, exactly like the load/unload actions. The model must already
    be loaded; without an explicit id the server's single resident model is
    used. Other server kinds have no pin concept and return an ok no-op with
    ``skipped: true`` so GUI/TUI callers need no kind check of their own.

    `kind` overrides the configured kind when a probe already identified the
    server as Lemonade (the GUI's Servers panel does this); leave it empty to
    use the profile's own classification."""
    action = "pin" if pinned else "unpin"
    if kind:
        if isinstance(server, dict) and server.get("base_url"):
            # The GUI passes a probed state row, not a profile name. Apply
            # the probe's kind to a copy so the row itself stays untouched.
            server = {**server, "kind": kind}
        else:
            resolved = _resolve_server(server, config)
            if resolved:
                server = {**resolved, "kind": kind}
    result = _server_action(server, action, model, config)
    result["pinned"] = bool(pinned)
    return result


def _target_matches(state: dict, target: str) -> bool:
    if not target:
        return False
    key = normalize_url(target)
    if key and normalize_url(state.get("base_url", "")) == key:
        return True
    names = [state.get("name", ""), state.get("provider", ""),
             state.get("kind", ""), *state.get("profiles", [])]
    return any(str(target).lower() == str(n).lower() for n in names if n)


def _memory_used(mem: dict) -> float:
    return round(float(mem.get("vram", {}).get("used_gb", 0))
                 + float(mem.get("ram", {}).get("used_gb", 0)), 2)


def _evicted_servers_idle(states: list[dict], config) -> bool:
    """True when every evicted server now reports no resident model -- a
    clean-unload confirmation that lets the handshake stop polling even when
    the memory counters have not dropped (Strata/Avalon keep a DDR5 working
    set resident, so their unload may free no observable VRAM/RAM)."""
    if not states:
        return False
    for state in states:
        try:
            probed = _probe_server(state)
        except Exception:
            return False
        if probed.get("loaded_models"):
            return False
    return True


def _resident_model_metadata(state: dict, model_id: str, config):
    """(labels, recipe, modality) known for one resident model.

    Server metadata from the probed listing wins; when it is unavailable the
    matching configured profile's modality/labels/recipe is used. Returns
    (None, None, None) when nothing is known, so the caller falls back to the
    metadata-free name heuristic only for truly metadata-free endpoints."""
    labels = recipe = modality = None

    def _merge(meta) -> None:
        nonlocal labels, recipe, modality
        if not isinstance(meta, dict):
            return
        if labels is None and meta.get("labels") is not None:
            labels = meta.get("labels")
        if recipe is None and meta.get("recipe") is not None:
            recipe = meta.get("recipe")
        if modality is None and meta.get("modality") is not None:
            modality = meta.get("modality")

    for key in ("model_metadata", "models_metadata", "model_info",
                "model_details", "metadata"):
        mapping = state.get(key)
        if isinstance(mapping, dict):
            meta = mapping.get(model_id)
            if meta is None:
                low = str(model_id).lower()
                for cand, value in mapping.items():
                    if str(cand).lower() == low:
                        meta = value
                        break
            _merge(meta)
    for key in ("models", "model_list", "loaded_model_metadata",
                "loaded_models", "resident_models", "all_models_loaded"):
        rows = state.get(key)
        if isinstance(rows, list):
            for row in rows:
                if not isinstance(row, dict):
                    continue
                rid = str(row.get("id") or row.get("model")
                          or row.get("model_name") or row.get("name") or "")
                if rid == model_id or rid.lower() == str(model_id).lower():
                    _merge(row)
    if labels is not None or recipe is not None or modality is not None:
        return labels, recipe, modality

    profiles = getattr(config, "profiles", None) or {}
    if isinstance(profiles, dict):
        for body in profiles.values():
            if not isinstance(body, dict):
                continue
            if str(body.get("model") or "") != model_id:
                continue
            _merge(body)
            if labels is not None or recipe is not None \
                    or modality is not None:
                return labels, recipe, modality
    if str(getattr(config, "model", "") or "") == model_id:
        _merge({
            "labels": getattr(config, "labels", None),
            "recipe": getattr(config, "recipe", None),
            "modality": getattr(config, "modality", None),
        })
    return labels, recipe, modality


def evict_resident_llms_for_image(server, image_model: str = "",
                                  config=None, *, kind: str = "") -> dict:
    """Evict resident non-image LLMs from the SAME server before image gen.

    Lemonade serves chat recipes and image recipes from one process and one
    GPU. A resident text LLM can hold enough VRAM that the next
    ``/v1/images/generations`` request fails with an out-of-memory error. This
    helper probes the target (or accepts an already-probed state row), keeps
    the image model itself, pinned models and leased models, and unloads the
    remaining residents through Lemonade's native ``/v1/unload`` (also spelled
    ``/api/v1/unload``).

    Returns ``{"ok", "applicable", "server", "kind", "evicted", "skipped",
    "message"}``. A non-Lemonade server is an ok no-op: only Lemonade mixes
    resident chat and image recipes on one endpoint. Never raises."""
    state = server
    if not (isinstance(state, dict) and state.get("base_url")):
        try:
            state = _resolve_server(server, config)
        except Exception:
            state = None
    if not state:
        return {"ok": True, "applicable": False, "server": str(server or ""),
                "kind": "", "evicted": [], "skipped": [],
                "message": "no local server to inspect"}
    if kind:
        state = {**state, "kind": kind}
    if "loaded_models" not in state or "online" not in state:
        try:
            state = _probe_server(state)
        except Exception as exc:
            return {"ok": True, "applicable": False,
                    "server": state.get("name") or state.get("base_url", ""),
                    "kind": state.get("kind", ""), "evicted": [], "skipped": [],
                    "message": f"could not probe the server: {exc}"}
    kind_name = _kind_for("", str(state.get("kind") or state.get("provider")
                                  or ""), str(state.get("base_url") or ""))
    server_name = state.get("name") or _host(state.get("base_url", ""))
    if kind_name not in ("lemonade", "lemond"):
        return {"ok": True, "applicable": False, "server": server_name,
                "kind": kind_name, "evicted": [], "skipped": [],
                "message": "same-server LLM handoff is Lemonade-only"}
    if not state.get("online"):
        return {"ok": True, "applicable": False, "server": server_name,
                "kind": kind_name, "evicted": [], "skipped": [],
                "message": "server is offline"}
    try:
        from . import imagegen
        is_image_id = imagegen.is_image_model
    except Exception:                                  # pragma: no cover
        is_image_id = lambda _mid: False               # noqa: E731
    loaded: list[str] = []
    for item in (state.get("loaded_models") or []):
        if isinstance(item, dict):
            mid = str(item.get("id") or item.get("model")
                      or item.get("model_name") or item.get("name") or "")
            if mid and mid not in loaded:
                loaded.append(mid)
        elif item:
            mid = str(item)
            if mid not in loaded:
                loaded.append(mid)
    pinned = {str(m) for m in (state.get("pinned_models") or []) if m}
    keep: list[str] = []
    targets: list[str] = []
    exact = str(image_model or "").strip()
    for model_id in loaded:
        if model_id == exact:
            keep.append(model_id)
            continue
        labels, recipe, modality = _resident_model_metadata(
            state, model_id, config)
        try:
            image_by_meta = bool(is_image_id(
                model_id, labels=labels, recipe=recipe,
                modality=modality or None))
        except TypeError:                              # pragma: no cover
            image_by_meta = bool(is_image_id(model_id))
        if image_by_meta:
            keep.append(model_id)
        elif model_id in pinned:
            keep.append(model_id)
        elif _lease_protected(state, model_id, config):
            keep.append(model_id)
        else:
            targets.append(model_id)
    evicted: list[dict] = []
    for model_id in targets:
        evicted.append(unload_server_model(state, model_id, config))
    unloaded = [str(r.get("model") or "") for r in evicted
                if r.get("ok") and r.get("model")]
    ok = all(bool(r.get("ok")) for r in evicted) if evicted else True
    if unloaded:
        message = (f"VRAM handoff: unloaded {', '.join(unloaded)} from "
                   f"{server_name or 'Lemonade'} before generating")
    elif keep:
        message = ("VRAM handoff: no non-image LLM resident on the image "
                   "server")
    else:
        message = "VRAM handoff: no resident LLM on the image server"
    return {"ok": ok, "applicable": True, "server": server_name,
            "kind": kind_name, "evicted": evicted, "skipped": keep,
            "message": message}


# A descriptive alias for callers that think in terms of "same server".
evict_same_server_llms_for_image = evict_resident_llms_for_image


def _same_server_evict_enabled(config) -> bool:
    """Whether the same-server conflict eviction should run at all.

    On by default through `auto_evict_servers` (the config default) or the
    lease manager's `single_gpu_pool` (the default topology). Both must be off
    for the handshake to skip: a user who keeps every model loaded AND has
    split the GPU pools explicitly opts out."""
    if bool(_mapping_get(config, "auto_evict_servers", True)):
        return True
    try:
        from . import leases
        return bool(leases.default_lease_manager().single_gpu_pool)
    except Exception:
        return True


def evict_conflicting_same_server_models(base_url, target_model, config) -> dict:
    """Unload OTHER resident models from the SAME server before loading
    `target_model`.

    A multi-model local server (Lemonade) can hold an image/diffusion model
    (``Qwen-Image-2512-GGUF``) resident while a chat LLM is about to load -- or
    a chat LLM resident while an image model is about to load -- and the two
    would fight for the same VRAM/RAM. This probes the server, keeps
    `target_model` itself, pinned models and leased models, and unloads every
    OTHER resident through the server's native unload. ``invalidate_readiness``
    is called on each unloaded model so stale readiness/sampling state is
    dropped. The target is never touched: only its neighbours are evicted.

    Runs only when the auto-evict handshake is on (`auto_evict_servers`, the
    default) or the lease manager still treats every local endpoint as one GPU
    (`single_gpu_pool`, the default); with both off it is a clean no-op. A
    non-Lemonade server is an ok no-op too: only Lemonade mixes chat and image
    recipes on one endpoint.

    Returns ``{"ok", "applicable", "server", "kind", "evicted", "skipped",
    "message"}``. Never raises."""
    if not _same_server_evict_enabled(config):
        return {"ok": True, "applicable": False, "server": "",
                "kind": "", "evicted": [], "skipped": [],
                "message": "same-server eviction is disabled"}
    state = None
    try:
        state = _resolve_server(base_url, config)
    except Exception:
        state = None
    if not state:
        return {"ok": True, "applicable": False, "server": str(base_url or ""),
                "kind": "", "evicted": [], "skipped": [],
                "message": "no local server to inspect"}
    if "loaded_models" not in state or "online" not in state:
        try:
            state = _probe_server(state)
        except Exception as exc:
            return {"ok": True, "applicable": False,
                    "server": state.get("name") or state.get("base_url", ""),
                    "kind": state.get("kind", ""), "evicted": [], "skipped": [],
                    "message": f"could not probe the server: {exc}"}
    kind_name = _kind_for("", str(state.get("kind") or state.get("provider")
                                  or ""), str(state.get("base_url") or ""))
    server_name = state.get("name") or _host(state.get("base_url", ""))
    if kind_name not in ("lemonade", "lemond"):
        return {"ok": True, "applicable": False, "server": server_name,
                "kind": kind_name, "evicted": [], "skipped": [],
                "message": "same-server conflict eviction is Lemonade-only"}
    if not state.get("online"):
        return {"ok": True, "applicable": False, "server": server_name,
                "kind": kind_name, "evicted": [], "skipped": [],
                "message": "server is offline"}
    loaded = [str(m) for m in (state.get("loaded_models") or []) if m]
    pinned = {str(m) for m in (state.get("pinned_models") or []) if m}
    target = str(target_model or "").strip()
    keep: list[str] = []
    targets: list[str] = []
    for model_id in loaded:
        if target and model_id == target:
            keep.append(model_id)
        elif model_id in pinned:
            keep.append(model_id)
        elif _lease_protected(state, model_id, config):
            keep.append(model_id)
        else:
            targets.append(model_id)
    evicted: list[dict] = []
    for model_id in targets:
        result = unload_server_model(state, model_id, config)
        evicted.append(result)
        if result.get("ok"):
            try:
                from .llm.transports.local import invalidate_readiness
                invalidate_readiness(str(state.get("base_url") or ""),
                                     model_id,
                                     reason="same-server-conflict-evict")
            except Exception:
                pass
    unloaded = [str(r.get("model") or "") for r in evicted
                if r.get("ok") and r.get("model")]
    ok = all(bool(r.get("ok")) for r in evicted) if evicted else True
    if unloaded:
        message = (f"same-server handoff: unloaded {', '.join(unloaded)} from "
                   f"{server_name or 'Lemonade'} before loading "
                   f"{target or 'the next model'}")
    else:
        message = ("same-server handoff: no conflicting resident model on "
                   f"{server_name or 'Lemonade'}")
    return {"ok": ok, "applicable": True, "server": server_name,
            "kind": kind_name, "evicted": evicted, "skipped": keep,
            "message": message}


def evict_other_local_servers(target_provider, config,
                              wait_seconds: float = DEFAULT_EVICT_WAIT,
                              poll: bool = True) -> dict:
    """Auto-evict handshake before a run starts on `target_provider`.

    When `auto_evict_servers` is on (the default), every *other* configured
    local server holding a resident model is unloaded, except residents a
    Lemonade server reports as pinned (those stay; their server's unpinned
    residents are still unloaded). Then VRAM/RAM is polled (up to
    `wait_seconds`) until it drops, so the target's weights can load without
    fighting the previous server.

    Returns `{"ok", "target", "evicted": [...], "skipped": [...],
    "waited_s", "memory"}`. Doing nothing is a success, not an error."""
    if not bool(_mapping_get(config, "auto_evict_servers", True)):
        return {"ok": True, "evicted": [], "skipped": [], "waited_s": 0.0,
                "target": str(target_provider or ""), "disabled": True,
                "memory": get_hardware_memory()}
    states = list_server_states(config, include_inactive=True)
    target = str(target_provider or "")
    if not target:
        active = [s for s in states if s.get("active")]
        target = (active[0].get("name", "") if active
                  else (states[0].get("name", "") if states else ""))
    target_state = next((s for s in states if _target_matches(s, target)), None)
    target_url = normalize_url(target_state.get("base_url", "")) \
        if target_state else normalize_url(target)
    evicted: list[dict] = []
    evicted_states: list[dict] = []
    skipped: list[str] = []
    for state in states:
        if target_url and normalize_url(state.get("base_url", "")) == target_url:
            continue
        if not state.get("online"):
            skipped.append(str(state.get("name") or "offline server"))
            continue
        if not state.get("loaded_models"):
            skipped.append(str(state.get("name") or state.get("base_url")))
            continue
        loaded = [str(m) for m in (state.get("loaded_models") or []) if m]
        # A live session's lease protects its model from auto-evict, and a
        # server-reported pin protects it too -- the two coexist: a leased
        # model on the same server must never drag a pinned resident down
        # with it (ARCH-14). Report both and unload only the rest.
        leased = [m for m in loaded if _lease_protected(state, m, config)]
        pinned = {str(m) for m in (state.get("pinned_models") or []) if m}
        if leased:
            skipped.append(
                f"{state.get('name') or state.get('base_url')} "
                f"(leased: {', '.join(sorted(leased))})")
        if pinned:
            # A pin is the user telling every manager, Lemonade's LRU and
            # Pedacito's switch handshake alike, to keep that model resident.
            skipped.append(
                f"{state.get('name') or state.get('base_url')} "
                f"(pinned: {', '.join(sorted(pinned))})")
        if leased or pinned:
            keep = set(leased) | pinned
            for model_id in loaded:
                if model_id not in keep:
                    evicted.append(unload_server_model(state, model_id, config))
            continue
        evicted.append(unload_server_model(state, "", config))
        evicted_states.append(state)
    if not evicted or not poll:
        return {"ok": all(r.get("ok") for r in evicted),
                "evicted": evicted, "skipped": skipped, "waited_s": 0.0,
                "target": target, "memory": get_hardware_memory()}
    before = get_hardware_memory()
    baseline = _memory_used(before)
    started = time.monotonic()
    deadline = started + max(0.0, float(wait_seconds or 0))
    dropped = False
    confirmed_idle = False
    # No GPU sysfs means there is no VRAM signal to observe; the unload
    # acknowledgement is the only reliable signal available. (RAM alone
    # fluctuates more than a model unload and would stall the run.)
    if before.get("vram", {}).get("total_gb", 0) <= 0:
        return {"ok": all(r.get("ok") for r in evicted),
                "evicted": evicted, "skipped": skipped,
                "waited_s": 0.0, "target": target, "memory": before}
    while time.monotonic() < deadline:
        time.sleep(min(0.25, max(0.0, deadline - time.monotonic())))
        now = get_hardware_memory()
        if _memory_used(now) + 0.05 < baseline:
            dropped = True
            before = now
            break
        # Strata/Avalon keep a DDR5-heavy working set resident even after the
        # VRAM weights are gone, so the combined counter may never drop. A
        # clean unload is just as well confirmed by the evicted server
        # reporting no resident model; stop early instead of stalling the run
        # for the full wait_seconds.
        if evicted_states and _evicted_servers_idle(evicted_states, config):
            confirmed_idle = True
            before = now
            break
    return {"ok": all(r.get("ok") for r in evicted),
            "evicted": evicted, "skipped": skipped,
            "waited_s": round(time.monotonic() - started, 2),
            "memory_dropped": dropped, "confirmed_idle": confirmed_idle,
            "target": target, "memory": before}


def server_summary(config, timeout: float = PROBE_TIMEOUT,
                   memory: dict | None = None) -> dict:
    """One JSON payload for GUI/TUI: hardware plus every configured server.

    `memory` may be a :func:`profiler.snapshot` result (a superset with the
    same shape as get_hardware_memory); omitted, the existing reader is used."""
    memory = memory or get_hardware_memory()
    states = list_server_states(config, timeout=timeout)
    label = hardware_label(memory, states)
    return {"ok": True, "memory": memory, "hardware": memory,
            "vram": memory["vram"], "ram": memory["ram"],
            "badge": label,
            "hardware_label": label,
            "servers": states,
            "auto_evict_servers": bool(
                _mapping_get(config, "auto_evict_servers", True))}


def format_server_states(states: list[dict], mem: dict | None = None) -> str:
    """Plain-text server/hardware report for the TUI's /servers."""
    mem = mem or get_hardware_memory()
    lines = ["Local servers", f"  hardware: {hardware_label(mem, states)}"]
    if not states:
        lines.append("  (no local servers configured)")
        return "\n".join(lines)
    vram_total = float((mem.get("vram") or {}).get("total_gb", 0) or 0)
    for state in states:
        status = "online" if state.get("online") else "offline"
        models = state.get("loaded_models") or []
        loading = state.get("loading_models") or []
        loaded = ", ".join(models) if models else "(no model resident)"
        lines.append(
            f"  {state.get('name') or '?'} [{state.get('kind') or 'custom'}] "
            f"{status}  {state.get('base_url', '')}")
        if is_remote_server_state(state) and vram_total <= 0:
            lines.append(f"    hardware: {_hardware_unknown_label()}")
        lines.append(f"    {loaded}")
        if loading:
            lines.append(f"    loading: {', '.join(loading)}")
        pinned = state.get("pinned_models") or []
        if pinned:
            lines.append(f"    pinned: {', '.join(str(m) for m in pinned)}")
    return "\n".join(lines)


def server_flag_advice(state) -> list[str]:
    """Per-runtime flag/access advice shown next to a server row.

    A self-hosted daemon bound to loopback is only reachable from this machine;
    when the configured URL points at a remote host, the advice tells the user
    which flag opens that runtime to the network. Never raises and never
    guesses: an unknown runtime returns no advice."""
    if not isinstance(state, dict):
        return []
    base_url = str(state.get("base_url") or "")
    kind = _kind_for("", str(state.get("kind") or state.get("provider")
                            or state.get("type") or ""), base_url)
    if not is_remote_server_url(base_url):
        return []
    advice: list[str] = []
    if kind == "ollama":
        advice.append(
            "Ollama binds to 127.0.0.1 by default; set OLLAMA_HOST=0.0.0.0 "
            "(or the machine's address) and restart it to serve this host.")
    elif kind == "lmstudio":
        advice.append(
            'LM Studio: enable "Serve on Local Network" in the Developer tab '
            "or it only listens on 127.0.0.1.")
    elif kind == "llama-server":
        advice.append(
            "llama-server: start with --host 0.0.0.0 (or the machine's "
            "address) to serve this host.")
    elif kind == "vllm":
        advice.append("vLLM: start with --host 0.0.0.0 to serve this host.")
    elif kind == "mlx-lm":
        advice.append("MLX-LM: start with --host 0.0.0.0 to serve this host.")
    elif kind == "lemonade":
        advice.append(
            "Lemonade: start with --host 0.0.0.0 (and set LEMONADE_API_KEY) "
            "to serve this host.")
    return advice


# --- consent-gated model pull / serve (WP-4203B) -----------------------------

_PULL_SERVE_RUNTIMES = ("ollama", "lemonade", "llama.cpp")
_RUNTIME_ALIASES = {
    "ollama": "ollama",
    "lemonade": "lemonade",
    "lemonade-server": "lemonade",
    "lemond": "lemonade",
    "llama.cpp": "llama.cpp",
    "llamacpp": "llama.cpp",
    "llama-cpp": "llama.cpp",
    "llama-server": "llama.cpp",
    "llama_cpp": "llama.cpp",
}
_RUNTIME_BINARIES = {
    "ollama": "ollama",
    "lemonade": "lemonade-server",
    "llama.cpp": "llama-server",
}
_RUNTIME_DEFAULT_PORTS = {
    "ollama": 11434,
    "lemonade": 8000,
    "llama.cpp": 8080,
}


def _normalize_pull_serve_runtime(runtime: str) -> str:
    raw = str(runtime or "").strip().lower()
    if not raw:
        for rt in _PULL_SERVE_RUNTIMES:
            if shutil.which(_RUNTIME_BINARIES[rt]):
                return rt
        return "ollama"
    return _RUNTIME_ALIASES.get(raw, "")


def _validate_model_arg(model: str) -> tuple[str, str]:
    text = str(model or "").strip()
    if not text:
        return "", "Model identifier must not be empty."
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        return "", "Model identifier contains invalid control characters."
    if text.startswith("-"):
        return "", "Model identifier must not start with '-'."
    return text, ""


def _validate_port(port: int | None, default_port: int) -> tuple[int, str]:
    if port is None:
        return default_port, ""
    try:
        num = int(port)
    except (TypeError, ValueError):
        return 0, f"Invalid port: {port!r}"
    if num < 1 or num > 65535:
        return 0, f"Port out of range (1..65535): {num}"
    return num, ""


def _confirm_consent(prompt: str, *, yes: bool, interactive: bool | None = None,
                     confirm_fn=None) -> tuple[bool, str]:
    if yes:
        return True, ""
    is_tty = sys.stdin.isatty() if interactive is None else bool(interactive)
    if not is_tty and confirm_fn is None:
        return False, (
            "Confirmation required: pass --yes in non-interactive mode "
            "(or --dry-run to preview)."
        )
    try:
        if confirm_fn is not None:
            ans = str(confirm_fn(prompt) or "")
        else:
            ans = input(prompt)
    except (EOFError, KeyboardInterrupt):
        return False, "Cancelled by user."
    if ans.strip().lower() in ("y", "yes"):
        return True, ""
    return False, "Cancelled by user."


def _pull_plan(model: str, rt: str) -> tuple[list[str], str]:
    if rt == "ollama":
        exe = shutil.which("ollama") or "ollama"
        return [exe, "pull", model], "http://127.0.0.1:11434/api/pull"
    if rt == "lemonade":
        exe = shutil.which("lemonade-server") or "lemonade-server"
        return [exe, "pull", model], "http://127.0.0.1:8000/api/v1/pull"
    hf_exe = shutil.which("hf") or shutil.which("huggingface-cli")
    if hf_exe:
        argv = [hf_exe, "download", model]
    else:
        llama_exe = shutil.which("llama-server") or "llama-server"
        argv = [llama_exe, "-hf", model]
    repo = model.split(":", 1)[0]
    return argv, f"https://huggingface.co/{repo}"


def _serve_plan(model: str, rt: str, port: int) -> tuple[list[str], str, str]:
    if rt == "ollama":
        exe = shutil.which("ollama") or "ollama"
        return [exe, "serve"], f"http://127.0.0.1:{port}/v1", "ollama"
    if rt == "lemonade":
        exe = shutil.which("lemonade-server") or "lemonade-server"
        return ([exe, "serve", "--port", str(port)],
                f"http://127.0.0.1:{port}/api/v1", "lemonade")
    exe = shutil.which("llama-server") or "llama-server"
    is_local_gguf = (model.lower().endswith(".gguf")
                     or Path(model).is_file()
                     or ("/" not in model and "\\" not in model
                         and ":" not in model))
    flag = "-m" if is_local_gguf else "-hf"
    return ([exe, flag, model, "--host", "127.0.0.1", "--port", str(port)],
            f"http://127.0.0.1:{port}/v1", "llama-server")


def _exe_available(cmd0: str) -> bool:
    if not cmd0:
        return False
    p = Path(cmd0)
    if p.is_file():
        return True
    return shutil.which(cmd0) is not None


def pull_model(model: str, *, runtime: str = "", yes: bool = False,
               dry_run: bool = False, interactive: bool | None = None,
               confirm_fn=None, timeout: float = 1800.0) -> dict:
    """Consent-gated, argv-only model download for ollama/lemonade/llama.cpp."""
    clean_model, model_err = _validate_model_arg(model)
    if model_err:
        return {"ok": False, "action": "pull", "runtime": str(runtime or ""),
                "model": str(model or ""), "argv": [], "endpoint": "",
                "error": model_err}
    rt = _normalize_pull_serve_runtime(runtime)
    if not rt:
        return {"ok": False, "action": "pull", "runtime": str(runtime or ""),
                "model": clean_model, "argv": [], "endpoint": "",
                "error": f"Unsupported runtime {runtime!r}; choose ollama, lemonade, or llama.cpp."}

    argv, endpoint = _pull_plan(clean_model, rt)
    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "action": "pull",
            "runtime": rt,
            "model": clean_model,
            "argv": argv,
            "endpoint": endpoint,
            "confirmed": False,
        }

    ok_consent, consent_err = _confirm_consent(
        f"Pull model '{clean_model}' via {rt} ({proc.join_command(argv)})? [y/N] ",
        yes=yes, interactive=interactive, confirm_fn=confirm_fn,
    )
    if not ok_consent:
        return {
            "ok": False,
            "dry_run": False,
            "refused": True,
            "action": "pull",
            "runtime": rt,
            "model": clean_model,
            "argv": argv,
            "endpoint": endpoint,
            "confirmed": False,
            "error": consent_err,
        }

    if not _exe_available(argv[0]):
        return {
            "ok": False,
            "dry_run": False,
            "action": "pull",
            "runtime": rt,
            "model": clean_model,
            "argv": argv,
            "endpoint": endpoint,
            "confirmed": True,
            "error": f"Runtime executable not found on PATH: {argv[0]}",
        }

    try:
        sp = subprocess.run(
            argv, shell=False, capture_output=True, text=True,
            encoding="utf-8", errors="replace",
            timeout=max(1.0, float(timeout or 1800.0)),
        )
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return {
            "ok": False,
            "dry_run": False,
            "action": "pull",
            "runtime": rt,
            "model": clean_model,
            "argv": argv,
            "endpoint": endpoint,
            "confirmed": True,
            "error": f"{type(exc).__name__}: {str(exc)[:200]}",
        }

    stdout = (sp.stdout or "")[-2000:]
    stderr = (sp.stderr or "")[-2000:]
    err = ""
    if sp.returncode != 0:
        err = (stderr or stdout).strip()[:300] or f"exit {sp.returncode}"
    return {
        "ok": sp.returncode == 0,
        "dry_run": False,
        "action": "pull",
        "runtime": rt,
        "model": clean_model,
        "argv": argv,
        "endpoint": endpoint,
        "confirmed": True,
        "returncode": sp.returncode,
        "stdout": stdout,
        "stderr": stderr,
        "error": err,
    }


def serve_model(model: str, *, runtime: str = "", port: int | None = None,
                yes: bool = False, dry_run: bool = False,
                root: Path | str | None = None, config=None,
                interactive: bool | None = None, confirm_fn=None) -> dict:
    """Consent-gated, argv-only model serving via processes.start or native load."""
    clean_model, model_err = _validate_model_arg(model)
    if model_err:
        return {"ok": False, "action": "serve", "runtime": str(runtime or ""),
                "model": str(model or ""), "port": port, "argv": [],
                "endpoint": "", "error": model_err}
    rt = _normalize_pull_serve_runtime(runtime)
    if not rt:
        return {"ok": False, "action": "serve", "runtime": str(runtime or ""),
                "model": clean_model, "port": port, "argv": [],
                "endpoint": "",
                "error": f"Unsupported runtime {runtime!r}; choose ollama, lemonade, or llama.cpp."}
    use_port, port_err = _validate_port(port, _RUNTIME_DEFAULT_PORTS[rt])
    if port_err:
        return {"ok": False, "action": "serve", "runtime": rt,
                "model": clean_model, "port": port, "argv": [],
                "endpoint": "", "error": port_err}

    argv, endpoint, kind = _serve_plan(clean_model, rt, use_port)
    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "action": "serve",
            "runtime": rt,
            "model": clean_model,
            "port": use_port,
            "argv": argv,
            "endpoint": endpoint,
            "confirmed": False,
        }

    ok_consent, consent_err = _confirm_consent(
        f"Start {rt} serving '{clean_model}' at {endpoint} ({proc.join_command(argv)})? [y/N] ",
        yes=yes, interactive=interactive, confirm_fn=confirm_fn,
    )
    if not ok_consent:
        return {
            "ok": False,
            "dry_run": False,
            "refused": True,
            "action": "serve",
            "runtime": rt,
            "model": clean_model,
            "port": use_port,
            "argv": argv,
            "endpoint": endpoint,
            "confirmed": False,
            "error": consent_err,
        }

    # If the target local server is already online, prefer its native load API.
    probed = _probe_server({"kind": kind, "base_url": endpoint, "name": rt},
                           timeout=1.0)
    if probed.get("online"):
        if rt == "ollama":
            root_url = _root(endpoint)
            ok_load, detail, _resp = _post_json(
                f"{root_url}/api/generate", {},
                {"model": clean_model, "keep_alive": "5m"},
                timeout=ACTION_TIMEOUT,
            )
            return {
                "ok": bool(ok_load),
                "dry_run": False,
                "action": "serve",
                "runtime": rt,
                "model": clean_model,
                "port": use_port,
                "argv": argv,
                "endpoint": endpoint,
                "confirmed": True,
                "method": "native_load",
                "detail": detail,
                "error": "" if ok_load else detail,
            }
        load_res = load_server_model(
            {"kind": kind, "base_url": endpoint, "name": rt},
            clean_model, config=config,
        )
        return {
            "ok": bool(load_res.get("ok")),
            "dry_run": False,
            "action": "serve",
            "runtime": rt,
            "model": clean_model,
            "port": use_port,
            "argv": argv,
            "endpoint": endpoint,
            "confirmed": True,
            "method": "native_load",
            "load_result": load_res,
            "error": "" if load_res.get("ok") else str(load_res.get("detail") or "load failed"),
        }

    if not _exe_available(argv[0]):
        return {
            "ok": False,
            "dry_run": False,
            "action": "serve",
            "runtime": rt,
            "model": clean_model,
            "port": use_port,
            "argv": argv,
            "endpoint": endpoint,
            "confirmed": True,
            "error": f"Runtime executable not found on PATH: {argv[0]}",
        }

    from . import processes
    proj_root = Path(root or Path.cwd()).resolve()
    rec = processes.start(
        proj_root, argv, name=f"model-{rt}", cfg=config, wait=3.0,
    )
    proc_info = dict(rec)
    for path_key in ("cwd", "log"):
        if proc_info.get(path_key):
            proc_info[path_key] = Path(str(proc_info[path_key])).as_posix()
    ok_start = proc_info.get("status") == "running"
    return {
        "ok": ok_start,
        "dry_run": False,
        "action": "serve",
        "runtime": rt,
        "model": clean_model,
        "port": use_port,
        "argv": argv,
        "endpoint": endpoint,
        "confirmed": True,
        "method": "processes.start",
        "process": proc_info,
        "error": "" if ok_start else str(proc_info.get("error") or f"status={proc_info.get('status')}"),
    }


def select_prefix_affinity_server(servers: list[dict], *, prefix_sha: str,
                                  model_id: str) -> dict | None:
    """Pick the warm local server holding the best-matching prompt prefix.

    Thin wrapper over :func:`inference_opt.select_prefix_affinity_server`, kept
    on the server control plane so prefix-affinity routing sits beside the
    other local-server helpers. The import is deferred to first use; the call
    is best-effort and never raises.
    """
    from . import inference_opt
    return inference_opt.select_prefix_affinity_server(
        servers, prefix_sha=prefix_sha, model_id=model_id)


def runtime_fingerprint(server_kind: str, *, model: str = "",
                        template: str = "", version: str = "",
                        endpoint: str = "") -> dict:
    """Stable runtime/model/template/version/endpoint identity fingerprint.

    Thin wrapper over :func:`inference_opt.runtime_fingerprint`; covers
    llama.cpp, ollama, LM Studio, Lemonade, MLX-LM, vLLM, SGLang and the
    generic OpenAI-compatible runtime.
    """
    from . import inference_opt
    return inference_opt.runtime_fingerprint(
        server_kind, model=model, template=template, version=version,
        endpoint=endpoint)


def probe_server_capabilities(server_kind: str, *, probe_response=None) -> dict:
    """Probe ``grammar`` / ``prompt_lookup`` / ``speculative`` support.

    Thin wrapper over :func:`inference_opt.probe_server_capabilities`. It only
    reports support and never enables options by default.
    """
    from . import inference_opt
    return inference_opt.probe_server_capabilities(
        server_kind, probe_response=probe_response)


__all__ = [
    "GIB", "PROBE_TIMEOUT", "configured_local_servers",
    "evict_other_local_servers", "evict_resident_llms_for_image",
    "evict_same_server_llms_for_image", "format_server_states",
    "get_hardware_memory", "hardware_label", "is_local_url",
    "is_remote_server_state", "is_remote_server_url", "list_server_states",
    "load_server_model", "memory_badge", "normalize_url",
    "pin_server_model", "probe_server_capabilities", "pull_model",
    "runtime_fingerprint", "select_prefix_affinity_server",
    "server_flag_advice", "server_summary", "unload_all_local_servers",
    "unload_server_model",
]
