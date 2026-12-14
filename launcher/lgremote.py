"""The TV through LG's own network remote API: the WebSocket service ("SSAP") that LG's ThinQ phone
app and Home Assistant use, on port 3001 (wss) or 3000 (ws). It needs no root and no SSH key; the
TV asks once, on screen, whether to allow the launcher, and hands back a client key that the
launcher keeps in DATA_DIR.

The launch is `ssap://system.launcher/launch {"id", "params"}`: the same parameters SAM hands the
app as with `luna-send` over SSH (Plyn's `docs/launch-links.md`), so Plyn needs no change. The close is
`ssap://system.launcher/close {"id"}`. Unlike the SSH route there is no `fuser -k` behind it, so
whether a close leaves the next launch a cold one (which webOS 4.x to 6.x need for a link to be
read) is for each TV to show; the job log says when the app is still in front after the close.

The pairing manifest is the public one every SSAP client sends (taken from aiowebostv 2.0.3,
`handshake.py`): LG's signed "LG Remote App" manifest, then the same permissions unsigned when a
newer firmware refuses the signature.
"""
from __future__ import annotations

import copy
import json
import socket
import time
from contextlib import contextmanager

from .config import Config
from .tv import Controller, Log, TvError
from .ws import WebSocket, WsError

# (secure, port): wss first, ws as the fallback older firmware needs.
ENDPOINTS = ((True, 3001), (False, 3000))
REPLY_TIMEOUT = 10
PROMPT_TIMEOUT = 60
CLOSE_SETTLE_S = 2
CONNECT_HINT = ("check that the TV is on the network and that its remote-app access is on "
                "(LG Connect Apps under Settings → Network on webOS 4; the name varies by model)")

SIGNATURE = (
    "eyJhbGdvcml0aG0iOiJSU0EtU0hBMjU2Iiwia2V5SWQiOiJ0ZXN0LXNpZ25pbm"
    "ctY2VydCIsInNpZ25hdHVyZVZlcnNpb24iOjF9.hrVRgjCwXVvE2OOSpDZ58hR"
    "+59aFNwYDyjQgKk3auukd7pcegmE2CzPCa0bJ0ZsRAcKkCTJrWo5iDzNhMBWRy"
    "aMOv5zWSrthlf7G128qvIlpMT0YNY+n/FaOHE73uLrS/g7swl3/qH/BGFG2Hu4"
    "RlL48eb3lLKqTt2xKHdCs6Cd4RMfJPYnzgvI4BNrFUKsjkcu+WD4OO2A27Pq1n"
    "50cMchmcaXadJhGrOqH5YmHdOCj5NSHzJYrsW0HPlpuAx/ECMeIZYDh6RMqaFM"
    "2DXzdKX9NmmyqzJ3o/0lkk/N97gfVRLW5hA29yeAwaCViZNCP8iC9aO0q9fQoj"
    "oa7NQnAtw=="
)

MANIFEST = {
    "appVersion": "1.1",
    "manifestVersion": 1,
    "permissions": [
        "LAUNCH", "LAUNCH_WEBAPP", "APP_TO_APP", "CLOSE", "TEST_OPEN", "TEST_PROTECTED",
        "CONTROL_AUDIO", "CONTROL_DISPLAY", "CONTROL_INPUT_JOYSTICK",
        "CONTROL_INPUT_MEDIA_RECORDING", "CONTROL_INPUT_MEDIA_PLAYBACK", "CONTROL_INPUT_TV",
        "CONTROL_POWER", "CONTROL_TV_SCREEN", "READ_APP_STATUS", "READ_CURRENT_CHANNEL",
        "READ_INPUT_DEVICE_LIST", "READ_NETWORK_STATE", "READ_RUNNING_APPS",
        "READ_TV_CHANNEL_LIST", "WRITE_NOTIFICATION_TOAST", "READ_POWER_STATE",
        "READ_COUNTRY_INFO", "CONTROL_INPUT_TEXT", "CONTROL_MOUSE_AND_KEYBOARD",
        "READ_INSTALLED_APPS", "READ_SETTINGS",
    ],
    "signatures": [{"signature": SIGNATURE, "signatureVersion": 1}],
    "signed": {
        "appId": "com.lge.test",
        "created": "20140509",
        "localizedAppNames": {"": "LG Remote App", "ko-KR": "리모컨 앱", "zxx-XX": "ЛГ Rэмotэ AПП"},
        "localizedVendorNames": {"": "LG Electronics"},
        "permissions": [
            "TEST_SECURE", "CONTROL_INPUT_TEXT", "CONTROL_MOUSE_AND_KEYBOARD", "READ_INSTALLED_APPS",
            "READ_LGE_SDX", "READ_NOTIFICATIONS", "SEARCH", "WRITE_SETTINGS",
            "WRITE_NOTIFICATION_ALERT", "CONTROL_POWER", "READ_CURRENT_CHANNEL", "READ_RUNNING_APPS",
            "READ_UPDATE_INFO", "UPDATE_FROM_REMOTE_APP", "READ_LGE_TV_INPUT_EVENTS",
            "READ_TV_CURRENT_TIME",
        ],
        "serial": "2f930e2d2cfe083771f68e4fe7bb07",
        "vendorId": "com.lge",
    },
}


def registration(client_key: str | None, signed: bool = True) -> dict:
    manifest = copy.deepcopy(MANIFEST)
    if not signed:
        manifest.pop("signatures")
        manifest["permissions"] = sorted({*manifest["permissions"], *manifest.pop("signed")["permissions"]})
    payload: dict = {"forcePairing": False, "pairingType": "PROMPT", "manifest": manifest}
    if client_key:
        payload["client-key"] = client_key
    return {"type": "register", "id": "register_0", "payload": payload}


class Refused(TvError):
    """The TV answered and said no: retrying cannot help."""


class NotPaired(Refused):
    pass


class _Lost(TvError):
    """The connection failed or went quiet: worth another try right after a wake."""


class Session:
    """One connection: register, then request/response by id."""

    def __init__(self, ws: WebSocket):
        self.ws = ws
        self._n = 0

    def _next(self, want_id: str, timeout: float) -> dict:
        deadline = time.monotonic() + timeout
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise socket.timeout()
            try:
                msg = json.loads(self.ws.recv_text(left))
            except ValueError:
                continue
            if isinstance(msg, dict) and msg.get("id") == want_id:
                return msg

    def request(self, uri: str, payload: dict | None = None, timeout: float = REPLY_TIMEOUT) -> dict:
        self._n += 1
        rid = f"req_{self._n}"
        self.ws.send_text(json.dumps({"id": rid, "type": "request", "uri": f"ssap://{uri}",
                                      "payload": payload or {}}))
        try:
            msg = self._next(rid, timeout)
        except socket.timeout:
            raise _Lost(f"the TV did not answer {uri} within {timeout:g} s") from None
        body = msg.get("payload") if isinstance(msg.get("payload"), dict) else {}
        if msg.get("type") == "error":
            raise Refused(f"{uri}: {msg.get('error') or body.get('errorText') or 'error'}")
        if body.get("returnValue") is False:
            raise Refused(f"{uri}: {body.get('errorText') or body.get('errorCode') or 'refused'}")
        return body

    def register(self, client_key: str | None, log: Log, allow_prompt: bool) -> str:
        # Newer firmware wants the system info asked for before registration; older firmware
        # refuses it unregistered, which is fine: the answer is not used.
        self.ws.send_text(json.dumps({"id": "sys_info", "type": "request",
                                      "uri": "ssap://system/getSystemInfo", "payload": {}}))
        try:
            self._next("sys_info", 3)
        except socket.timeout:
            pass
        msg: dict = {}
        for signed in (True, False):
            self.ws.send_text(json.dumps(registration(client_key, signed)))
            try:
                msg = self._next("register_0", REPLY_TIMEOUT)
            except socket.timeout:
                raise _Lost("the TV did not answer the registration") from None
            if msg.get("type") != "error" or not signed:
                break
            log(f"The TV refused the signed manifest ({msg.get('error')}): trying it unsigned.")
        body = msg.get("payload") if isinstance(msg.get("payload"), dict) else {}
        if msg.get("type") == "response" and body.get("pairingType") == "PROMPT":
            if not allow_prompt:
                raise NotPaired("the launcher is not paired with the TV yet")
            log("The TV is asking whether to allow the launcher: accept the prompt on the TV "
                f"(within {PROMPT_TIMEOUT} s).")
            try:
                msg = self._next("register_0", PROMPT_TIMEOUT)
            except socket.timeout:
                raise Refused(f"nobody accepted the prompt on the TV within {PROMPT_TIMEOUT} s") from None
            body = msg.get("payload") if isinstance(msg.get("payload"), dict) else {}
        if msg.get("type") == "error":
            raise Refused(f"the TV refused the launcher: {msg.get('error') or 'error'}")
        key = body.get("client-key") or client_key
        if msg.get("type") != "registered" or not key:
            raise Refused(f"pairing did not complete (the TV answered {msg.get('type')!r})")
        return key


class LgRemote(Controller):
    name = "lg"

    def __init__(self, cfg: Config, state, *, endpoints=ENDPOINTS, connect=WebSocket.connect, **kw):
        super().__init__(cfg, **kw)
        self.state = state
        self.endpoints = tuple(endpoints)
        self._connect = connect

    @property
    def paired(self) -> bool:
        return bool(self.state.get("lg_client_key"))

    def forget(self) -> None:
        self.state.update(lg_client_key=None)

    # ------------------------------------------------------------------ session ---
    @contextmanager
    def _session(self, log: Log, allow_prompt: bool):
        if not allow_prompt and not self.paired:
            # An unpaired registration puts the prompt on screen: only ask when someone will answer.
            raise NotPaired("the launcher is not paired with the TV yet")
        host = self.cfg.tv_host
        errors = []
        ws = None
        for secure, port in self.endpoints:
            try:
                ws = self._connect(host, port, secure, timeout=8)
                break
            except WsError as e:
                errors.append(str(e))
        if ws is None:
            raise _Lost(f"cannot reach LG's remote API on the TV ({'; '.join(errors)}): {CONNECT_HINT}")
        try:
            session = Session(ws)
            stored = self.state.get("lg_client_key")
            key = session.register(stored, log, allow_prompt)
            if key != stored:
                self.state.update(lg_client_key=key)
                log("Paired: the TV allowed the launcher.")
            yield session
        except (WsError, OSError) as e:
            raise _Lost(f"the connection to the TV failed: {e}") from None
        finally:
            ws.close()

    # --------------------------------------------------------------------- wake ---
    def reachable(self) -> bool:
        if self.cfg.dry_run:
            return True
        return any(self._port_open(self.cfg.tv_host, port) for _, port in self.endpoints)

    def power_state(self, log: Log) -> str | None:
        if self.cfg.dry_run:
            return "Active"
        with self._session(log, allow_prompt=False) as s:
            return s.request("com.webos.service.tvpower/power/getPowerState").get("state")

    def turn_on_screen(self, log: Log) -> None:
        with self._session(log, allow_prompt=True) as s:
            try:
                s.request("com.webos.service.tvpower/power/turnOnScreen")
            except Refused:
                s.request("com.webos.service.tv.power/turnOnScreen")

    # ------------------------------------------------------------------- pair ---
    def pair(self, log: Log) -> None:
        if problems := self.cfg.problems("lg"):
            raise TvError("; ".join(problems))
        if self.cfg.dry_run:
            log("[dry run] would pair with LG's remote API on the TV")
            return
        self.wake(log)
        if self.paired:
            log("Checking the stored pairing…")
        with self._session(log, allow_prompt=True) as s:
            try:
                s.request("system.notifications/createToast", {"message": "Plyn Launcher can control this TV"})
            except TvError:
                pass
        log("The launcher can control the TV.")

    # ----------------------------------------------------------------- launch ---
    def launch(self, link: dict, log: Log, app_id: str | None = None) -> None:
        app_id = app_id or self.cfg.app_id
        if problems := self.cfg.problems("lg"):
            raise TvError("; ".join(problems))
        payload = {"id": app_id, "params": {"plex": link}}
        what = "Opening" if link["action"] == "open" else "Playing"
        if self.cfg.dry_run:
            if self.cfg.close_first:
                log(f"[dry run] would send system.launcher/close {json.dumps({'id': app_id})}")
            log(f"[dry run] would send system.launcher/launch {json.dumps(payload)}")
            return
        self.wake(log)
        last: TvError | None = None
        for attempt in range(3):
            try:
                with self._session(log, allow_prompt=True) as s:
                    if self.cfg.close_first:
                        self._close(s, app_id, log)
                    log(f"{what} it in {app_id} through LG's remote API…")
                    try:
                        s.request("system.launcher/launch", payload, timeout=15)
                    except Refused as e:
                        raise Refused(f"the TV would not launch {app_id}: {e}") from None
                log("Sent. The TV should be on its way there.")
                return
            except _Lost as e:
                last = e
            # Right after a wake the TV's services can still be starting: try again shortly.
            log(f"Retrying ({last})…")
            self._sleep(3)
        raise last or TvError("launch failed")

    def _close(self, s: Session, app_id: str, log: Log) -> None:
        try:
            s.request("system.launcher/close", {"id": app_id})
            log(f"Closed {app_id}, so the link reaches a fresh start.")
        except Refused as e:
            log(f"The close was refused ({e}); fine if it was not running.")
        self._sleep(CLOSE_SETTLE_S)
        try:
            front = s.request("com.webos.applicationManager/getForegroundAppInfo").get("appId")
        except Refused:
            return
        if front == app_id:
            log(f"Warning: {app_id} is still in front after the close. On webOS 4.x to 6.x a "
                "running app ignores the link and only comes to the front.")
