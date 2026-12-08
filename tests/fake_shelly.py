"""Shellys in memory for the backup tests and the demo of the UI tests: a Gen2+ device
(FakeShelly) answering the RPC methods a backup reads and writes, and a Gen1 device
(FakeGen1) with /settings, its endpoints, /settings/actions and /settings/login. No
connection is opened. FakeShelly with defaults True also keeps a default configuration
(Sys.CreateDefaultConfig, Sys.ClearDefaultConfig)."""

import asyncio
import base64
import copy
import io
import json
import zipfile

import shelly
import shelly_backup
from shelly import DeviceError, ShellyError, UnsupportedError

SCRIPT = "// Küche ☀ – light\nlet n = 0;\nfunction tick() { n++; }\nTimer.set(1000, true, tick);\n"


NATIVE_KEY = "Xk9-device-made-key-0042"  # the key the fake creates for its device backups


NATIVE_MANIFEST = {"model": "SNSW-001X16EU", "app_name": "Plus1", "fw_ver": "2.2.0", "device_name": "Kitchen"}


def native_zip(encrypted=True, files=("data/config.bin", "data/fs.bin"), manifest=None, plain=(), name="manifest.json"):
    """A device backup as a Shelly writes it: an unencrypted manifest (manifest: its fields,
    default NATIVE_MANIFEST with "encrypt" as encrypted; False: no manifest; bytes: written
    as they are) and the other entries as AES entries of the WinZip format – the flag of an
    encrypted entry (bit 0) and compression method 99 in the local and the central headers –
    unless encrypted is False or the entry is named in plain. zipfile cannot encrypt, so the
    headers are set in the bytes; the content stays junk."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        if manifest is not False:
            fields = {**NATIVE_MANIFEST, "encrypt": encrypted, "created_at": 1_800_000_000}
            body = manifest if isinstance(manifest, bytes) else json.dumps(fields if manifest is None else manifest)
            archive.writestr(name, body, compress_type=zipfile.ZIP_DEFLATED)
        for number, entry in enumerate(files):
            archive.writestr(entry, bytes([7 + number]) * 300)
    blob = bytearray(buf.getvalue())
    sealed = {entry.encode() for entry in files if encrypted and entry not in plain}
    # (signature, offset of the flags, offset of the method, offset of the name length, offset of the name)
    for signature, flags, method, length, start in ((b"PK\x03\x04", 6, 8, 26, 30), (b"PK\x01\x02", 8, 10, 28, 46)):
        at = blob.find(signature)
        while at >= 0:
            size = int.from_bytes(blob[at + length : at + length + 2], "little")
            if bytes(blob[at + start : at + start + size]) in sealed:
                blob[at + flags] |= 0x1
                blob[at + method : at + method + 2] = (99).to_bytes(2, "little")
            at = blob.find(signature, at + 4)
    return bytes(blob)


class FakeShelly:
    """A Gen2+ Shelly in memory: answers the RPC methods a backup reads and writes, and
    with native True the methods of a device backup (Sys.CreateBackup and its friends)."""

    def __init__(self, mac="AABBCC00000A"):
        self.config = {
            "sys": {
                "device": {
                    "name": "Kitchen",
                    "mac": mac,
                    "fw_id": "20260101-1/1.4.0",
                    "eco_mode": False,
                    "profile": "switch",
                },
                "cfg_rev": 7,
                "sntp": {"server": "time.google.com"},
            },
            "switch:0": {"id": 0, "name": None, "initial_state": "off", "auto_off": False, "auto_off_delay": 60.0},
            "input:0": {"id": 0, "type": "switch"},
            "wifi": {
                "sta": {"ssid": "Home", "is_open": False, "enable": True, "ipv4mode": "dhcp", "ip": None},
                "sta1": {"ssid": None, "is_open": True, "enable": False},
                "ap": {"ssid": "ShellyAP", "is_open": True, "enable": False},
            },
            "mqtt": {"enable": False, "server": None, "user": "mq", "pass": "hunter2"},
        }
        self.scripts = {
            1: {"name": "auto-light.js", "enable": True, "running": True, "code": SCRIPT},
            2: {"name": shelly.BLE_PROXY_SCRIPT, "enable": True, "running": True, "code": "// ha"},
        }
        self.jobs = [
            {
                "id": 1,
                "enable": True,
                "timespec": "0 0 22 * * *",
                "calls": [{"method": "Switch.Set", "params": {"id": 0, "on": False}}],
            }
        ]
        self.hooks = [
            {
                "id": 1,
                "cid": 0,
                "enable": True,
                "event": "input.toggle_on",
                "name": "Motion",
                "urls": ["http://192.168.1.2:8123/api/webhook/abc"],
            }
        ]
        self.calls = []
        self.refused = set()  # leaf names SetConfig refuses
        self.restart_for = set()  # components whose change asks for a restart
        self.down = False  # True: the device does not answer
        self.restarts = 0
        self.chunk = 16  # bytes of code per Script.GetCode answer
        # Device backup (native): firmware that lists Sys.CreateBackup
        self.native = False
        self.native_plain = False  # True: the backup the device writes is not encrypted
        self.native_error = None  # error the device reports for the backup after the restart
        self.native_stuck = False  # True: no new backup after the restart
        self.native_params = []  # params of every Sys.CreateBackup
        self.backup_pending = False
        self.backup = None  # the archive the device holds
        self.backup_created = None
        self.uptime = 5000
        self.upload = bytearray()
        self.manifest = {**NATIVE_MANIFEST, "encrypt": True}  # what Sys.UploadBackup reports
        self.restored = []  # keys of every Sys.RestoreBackup the device accepted
        # Default configuration: firmware that lists Sys.CreateDefaultConfig
        self.defaults = False
        self.default_password = None  # set by the first Sys.CreateDefaultConfig, needed by later calls
        self.default_exists = False
        self.default_created = None
        self.default_pending = None  # password of a default configuration written at the next restart
        self.default_size = 30_000  # bytes the current setup needs
        self.default_max = 57_344  # bytes a default configuration may take
        self.default_error = None  # error the device reports for it after the restart
        self.default_params = []  # params of every *DefaultConfig call
        # Component states of Shelly.GetStatus (device health); uptime in sys follows self.uptime
        self.status = {
            "sys": {},
            "wifi": {"sta_ip": "192.168.1.10", "status": "got ip", "ssid": "Home", "rssi": -62},
            "switch:0": {"id": 0, "output": False, "temperature": {"tC": 41.36, "tF": 106.4}},
        }

    def component(self, namespace, params):
        key = namespace.lower() + (f":{params['id']}" if "id" in params else "")
        if key not in self.config:
            raise UnsupportedError("Not supported by this device")
        return key

    @staticmethod
    def merge(node, values):
        for key, value in values.items():
            if isinstance(value, dict) and isinstance(node.get(key), dict):
                FakeShelly.merge(node[key], value)
            else:
                node[key] = value

    @staticmethod
    def leaves(values):
        for key, value in values.items():
            if isinstance(value, dict):
                yield from FakeShelly.leaves(value)
            else:
                yield key

    def listed(self, rows, key):
        return {key: copy.deepcopy(rows)}

    async def rpc(self, method, params=None):
        await asyncio.sleep(0)
        if self.down:
            raise TimeoutError()
        params = params or {}
        self.calls.append(method)
        namespace, _, verb = method.partition(".")
        if method in ("Shelly.ListMethods", "Sys.GetStatus") or method.endswith(("Backup", "DefaultConfig")):
            return self.native_rpc(method, params)
        if method == "Shelly.GetConfig":
            return copy.deepcopy(self.config)
        if method == "Shelly.GetStatus":
            status = copy.deepcopy(self.status)
            status["sys"] = {**status.get("sys", {}), "uptime": self.uptime}
            return status
        if verb == "SetConfig" and namespace != "Script":
            key = self.component(namespace, params)
            refused = self.refused & set(self.leaves(params["config"]))
            if refused:
                raise ShellyError(f"Device reports: invalid value for {sorted(refused)[0]}")
            self.merge(self.config[key], params["config"])
            self.config["sys"]["cfg_rev"] += 1
            return {"restart_required": key in self.restart_for}
        if namespace == "Script":
            return self.script(verb, params)
        rows = {"Schedule": self.jobs, "Webhook": self.hooks}.get(namespace)
        if rows is None:
            raise UnsupportedError("Not supported by this device")
        if verb == "List":
            return self.listed(rows, "jobs" if namespace == "Schedule" else "hooks")
        if verb == "Create":
            if params.get("event") in self.refused:
                raise ShellyError(f"Device reports: unknown event {params['event']}")
            new = max((r["id"] for r in rows), default=0) + 1
            rows.append({**copy.deepcopy(params), "id": new})
            return {"id": new}
        row = next(r for r in rows if r["id"] == params["id"])
        if verb == "Update":
            row.update(copy.deepcopy(params))
        elif verb == "Delete":
            rows.remove(row)
        return {}

    def script(self, verb, params):
        if verb == "List":
            return {
                "scripts": [
                    {"id": i, "name": s["name"], "enable": s["enable"], "running": s["running"]}
                    for i, s in self.scripts.items()
                ]
            }
        if verb == "Create":
            new = max(self.scripts, default=0) + 1
            self.scripts[new] = {"name": params["name"], "enable": False, "running": False, "code": ""}
            return {"id": new}
        script = self.scripts[params["id"]]
        if verb == "GetCode":
            raw = script["code"].encode()
            part = raw[params["offset"] : params["offset"] + self.chunk]
            return {"data": part.decode("utf-8", "replace"), "left": len(raw) - params["offset"] - len(part)}
        if verb == "PutCode":
            assert len(params["code"].encode()) <= shelly_backup.PUT_CHUNK
            script["code"] = (script["code"] if params["append"] else "") + params["code"]
        elif verb == "SetConfig":
            script.update(params["config"])
        elif verb == "Delete":
            del self.scripts[params["id"]]
        elif verb == "Start":
            script["running"] = True
        elif verb == "Stop":
            if not script["running"]:
                raise ShellyError("Device reports: script is not running")
            script["running"] = False
        return {}

    def native_rpc(self, method, params):
        """The methods of a device backup (only with native) and Sys.GetStatus."""
        if method == "Shelly.ListMethods":
            defaults = ["Sys.CreateDefaultConfig", "Sys.ClearDefaultConfig"] if self.defaults else []
            return {"methods": ["Shelly.GetConfig", "Sys.GetStatus"] + (["Sys.CreateBackup"] if self.native else []) + defaults}
        if method == "Sys.GetStatus":
            error = self.native_error if self.uptime == 0 else None
            status = {"uptime": self.uptime, "backup": {"created": self.backup_created, "error": error}}
            if self.defaults:
                status["default_config"] = {
                    "exists": self.default_exists, "created": self.default_created, "max_size": self.default_max,
                    "error": self.default_error if self.uptime == 0 else None,
                }
            return status
        if method.endswith("DefaultConfig"):
            return self.default_rpc(method, params)
        if not self.native:
            raise UnsupportedError("Not supported by this device")
        if method == "Sys.CreateBackup":
            self.native_params.append(dict(params))
            self.backup_pending = True
            return {"key": NATIVE_KEY, "restart_required": True}
        if method == "Sys.DownloadBackup":
            part = self.backup[params["offset"] : params["offset"] + params["len"]]
            return {"data": base64.b64encode(part).decode(), "left": len(self.backup) - params["offset"] - len(part)}
        if method == "Sys.UploadBackup":
            if params["offset"] == 0:
                self.upload = bytearray()
            assert params["offset"] == len(self.upload)
            self.upload += base64.b64decode(params["data"])
            return {"manifest": dict(self.manifest)} if params["final"] else {}
        if method == "Sys.RestoreBackup":
            if params.get("key") != NATIVE_KEY:
                raise ShellyError("Device reports: wrong key for the backup")
            self.restored.append(params["key"])
            self.restart()
            return {}
        raise UnsupportedError("Not supported by this device")

    def default_rpc(self, method, params):
        """Sys.CreateDefaultConfig and Sys.ClearDefaultConfig (only with defaults)."""
        if not self.defaults:
            raise UnsupportedError("Not supported by this device")
        self.default_params.append(dict(params))
        if self.default_password is not None and params.get("password") != self.default_password:
            raise DeviceError("Device reports: Wrong password (code -103)", -103, "Wrong password")
        if method == "Sys.CreateDefaultConfig":
            if self.default_size > self.default_max:
                detail = f"Not enough space ({self.default_size} > {self.default_max} bytes)"
                raise DeviceError(f"Device reports: {detail} (code -108)", -108, detail)
            self.default_pending = params["password"]
            return {"restart_required": True}
        if method == "Sys.ClearDefaultConfig":
            self.default_exists, self.default_created, self.default_password = False, None, None
            return {}
        raise UnsupportedError("Not supported by this device")

    def restart(self):
        self.restarts += 1
        self.uptime = 0
        if self.default_pending is not None and not self.default_error:
            self.default_password, self.default_pending = self.default_pending, None
            self.default_exists, self.default_created = True, 1_800_000_100 + self.restarts
        for script in self.scripts.values():
            script["running"] = script["enable"]
        if self.backup_pending and not self.native_stuck and not self.native_error:
            self.backup_pending = False
            self.backup = native_zip(encrypted=not self.native_plain)
            self.backup_created = 1_800_000_000 + self.restarts


class FakeGen1:
    """A Gen1 Shelly in memory: /settings and its endpoints, /settings/actions and
    /settings/login. user is the user name of its login; max_user > 0 cuts a user name
    sent to /settings/login to that length (a firmware that shortens it silently)."""

    def __init__(self, actions=True, user="admin", max_user=0):
        self.max_user = max_user
        self.settings = {
            "device": {"type": "SHSW-1", "mac": "AABBCC00000B"},
            "name": "Hall",
            "fw": "20230913-112003/v1.14.0-gcb84623",
            "time": "12:00",
            "unixtime": 1700000000,
            "login": {"enabled": False, "username": user, "password": "old"},
            "wifi_ap": {"enabled": False, "ssid": "shelly1", "key": "apkey"},
            "wifi_sta": {"enabled": True, "ssid": "Home", "ipv4_method": "dhcp", "ip": None},
            "mqtt": {"enable": False, "server": "192.168.1.3:1883", "user": ""},
            "coiot": {"enabled": True, "update_period": 15},
            "sntp": {"server": "time.google.com", "enabled": True},
            "cloud": {"enabled": False, "connected": False},
            "led_status_disable": False,
            "mode": "relay",
            "relays": [
                {
                    "name": None,
                    "ison": False,
                    "has_timer": False,
                    "default_state": "off",
                    "auto_off": 0.0,
                    "schedule_rules": ["0700-0123456-on"],
                }
            ],
        }
        self.actions = {"out_on_url": [{"index": 0, "urls": [], "enabled": False}]} if actions else None
        # Answer of /status (device health): the device's own temperature and its Wi-Fi connection
        self.status = {
            "wifi_sta": {"connected": True, "ssid": "Home", "ip": "192.168.1.11", "rssi": -71},
            "uptime": 86400,
            "temperature": 52.04,
            "overtemperature": False,
        }
        self.calls = []

    async def get(self, path, params=None):
        await asyncio.sleep(0)
        pairs = list(params or [])
        self.calls.append((path, pairs))
        if path == "/status":
            return copy.deepcopy(self.status)
        if path == "/settings/actions":
            if self.actions is None:
                raise UnsupportedError("Not supported by this device")
            if pairs:
                values = dict(p for p in pairs if p[0] != "urls[]")
                self.actions[values["name"]][int(values["index"])] = {
                    "index": int(values["index"]),
                    "urls": [v for k, v in pairs if k == "urls[]" and v],
                    "enabled": values["enabled"] == "true",
                }
            return {"actions": copy.deepcopy(self.actions)}
        if path == "/settings/login":
            login, values = self.settings["login"], dict(pairs)
            if "enabled" in values:
                login["enabled"] = values["enabled"] == "1"
            if "username" in values:
                login["username"] = values["username"][:self.max_user or None]
            if "password" in values:
                login["password"] = values["password"]
            return {"enabled": login["enabled"], "unprotected": False, "username": login["username"]}
        target = self.settings
        if path.startswith("/settings/relay/"):
            target = self.settings["relays"][int(path.rsplit("/", 1)[1])]
        elif path in ("/settings/sta", "/settings/cloud"):
            target = self.settings["wifi_sta" if path.endswith("sta") else "cloud"]
        for key, value in pairs:
            if key == "bad":
                raise ShellyError("Shelly rejected the request (HTTP 400)")
            typed = {"true": True, "false": False}.get(value, value)
            if key == "schedule_rules":
                typed = value.split(",") if value else []
            elif key in ("auto_off", "coiot_update_period"):
                typed = float(value) if key == "auto_off" else int(value)
            if key.startswith("mqtt_"):
                self.settings["mqtt"][key[5:]] = typed
            elif key == "coiot_update_period":
                self.settings["coiot"]["update_period"] = typed
            elif key in target:
                target[key] = typed  # an unknown parameter is ignored, as on a real device
        return copy.deepcopy(target)
