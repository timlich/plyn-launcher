"""Wake the television and open a title in Plyn on it.

The commands are the ones Plyn's repository (https://github.com/plyn-tv/plyn) runs against a rooted webOS TV:

- Wake-on-LAN to the TV's /24 broadcast and 255.255.255.255, port 9, resent every 20 s while
  SSH stays closed (Plyn's `.agents/skills/wake-tv`: a webOS 4.5 set in standby drops SSH entirely; an
  overnight wake took 18 s, a long-cold one up to 3 minutes).
- `luna-send -n 1` silently does nothing without a controlling TTY, so one-shot calls run under
  `script -qc ... /dev/null` (the wake-tv and tv-lock tools do the same).
- The launch is `luna-send -i`, which must stay subscribed for the launch to take; it is killed
  after a few seconds (Plyn's Makefile `run` and `tools/tv-session.sh`).
- The close is Plyn's Makefile `kill`: `closeByAppId`, then `fuser -k` on the binary, because SAM
  can keep a stale "running" state after a hard kill and then ignore the next launch.

The launch parameters follow Plyn's `docs/launch-links.md`: `{"plex": {"server", "ratingKey", "action",
"media"}}`.
"""
from __future__ import annotations

import json
import re
import shlex
import socket
import subprocess
import time
from typing import Callable

from .config import Config

APPS_ROOT = "/media/developer/apps/usr/palm/applications"
MACHINE_RE = re.compile(r"^[A-Za-z0-9-]{1,128}$")
LAUNCH_HOLD_S = 6
WOL_RESEND_S = 20
POLL_S = 3

Log = Callable[[str], None]


class TvError(Exception):
    pass


class NotInstalled(TvError):
    """The chosen install is not on the TV: retrying cannot help."""


def build_link(server: str | None, rating_key: str, action: str = "play",
               media: int | str | None = None) -> dict:
    """The `plex` launch object, with every value checked so it is safe to quote."""
    rk = str(rating_key).strip()
    if not rk.isdigit() or len(rk) > 20:
        raise TvError("ratingKey must be digits")
    link: dict = {"ratingKey": rk, "action": "open" if action == "open" else "play"}
    if server:
        if not MACHINE_RE.match(server):
            raise TvError("server must be a machineIdentifier")
        link["server"] = server
    if media not in (None, "", 0, "0"):
        m = str(media).strip()
        if not m.isdigit() or len(m) > 18:
            raise TvError("media must be a Media id")
        link["media"] = m
    return link


def magic_packet(mac: str) -> bytes:
    digits = re.sub(r"[^0-9A-Fa-f]", "", mac)
    if len(digits) != 12:
        raise TvError("TV_MAC is not a MAC address")
    return b"\xff" * 6 + bytes.fromhex(digits) * 16


def send_wol(mac: str, broadcasts: tuple[str, ...], port: int) -> None:
    packet = magic_packet(mac)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        for b in broadcasts:
            try:
                s.sendto(packet, (b, port))
            except OSError:
                pass


def tcp_open(host: str, port: int, timeout: float = 1.5) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def luna_once(uri: str, payload: str = "{}") -> str:
    """A one-shot luna call, under `script` so luna-send has the TTY it needs."""
    inner = f"luna-send -n 1 -f {uri} {shlex.quote(payload)}"
    return f"script -qc {shlex.quote(inner)} /dev/null"


def installed_check(app_id: str) -> str:
    """Stop the script, saying so, when the install is not on the TV: webOS's launch call would
    otherwise fail with nothing on screen and the launcher would report success."""
    appdir = f"{APPS_ROOT}/{app_id}"
    return f"[ -d {shlex.quote(appdir)} ] || {{ echo not-installed; exit 0; }}"


def close_script(app_id: str) -> str:
    appdir = f"{APPS_ROOT}/{app_id}"
    payload = json.dumps({"id": app_id})
    return (
        f"(luna-send -i luna://com.webos.applicationManager/closeByAppId {shlex.quote(payload)} "
        f">/dev/null 2>&1 & P=$!; sleep 2; kill $P 2>/dev/null); "
        f"fuser -k {shlex.quote(appdir + '/plxnative')} >/dev/null 2>&1; sleep 1; echo closed"
    )


def launch_script(app_id: str, link: dict) -> str:
    payload = json.dumps({"id": app_id, "params": {"plex": link}}, separators=(",", ":"))
    return (
        f"luna-send -i luna://com.webos.applicationManager/launch {shlex.quote(payload)} "
        f">/dev/null 2>&1 & LP=$!; sleep {LAUNCH_HOLD_S}; kill $LP 2>/dev/null; echo launched"
    )


class Controller:
    """How the launcher reaches the TV. Waking is shared; each way of talking to it says whether
    the TV answers, reads its power state, turns the screen on and launches."""

    name = ""

    def __init__(self, cfg: Config, *, sleep=time.sleep, clock=time.monotonic, wol=send_wol,
                 port_open=tcp_open):
        self.cfg = cfg
        self._sleep, self._clock, self._wol, self._port_open = sleep, clock, wol, port_open

    def reachable(self) -> bool:
        raise NotImplementedError

    def power_state(self, log: Log) -> str | None:
        raise NotImplementedError

    def turn_on_screen(self, log: Log) -> None:
        raise NotImplementedError

    def launch(self, link: dict, log: Log, app_id: str | None = None) -> None:
        raise NotImplementedError

    # ---------------------------------------------------------------------- wake ---
    def wake(self, log: Log) -> None:
        """Until the TV answers and the panel is on, sending the magic packet every 20 s."""
        if self.reachable():
            state = self._safe_power_state(log)
            if state in (None, "Active"):
                return
            if state == "Screen Off":
                log("The screen is off: turning it on.")
                self.turn_on_screen(log)
                return
            log(f"The TV reports '{state}': waking it.")
        if not self.cfg.tv_mac:
            raise TvError("the TV is asleep and TV_MAC is not set, so it cannot be woken")
        deadline = self._clock() + self.cfg.wake_timeout
        next_packet = 0.0
        log("Sending Wake-on-LAN…")
        while self._clock() < deadline:
            if self._clock() >= next_packet:
                self._wol(self.cfg.tv_mac, self.cfg.broadcasts, self.cfg.wol_port)
                next_packet = self._clock() + WOL_RESEND_S
            if self.reachable() and self._safe_power_state(log) in (None, "Active"):
                log("The TV is awake.")
                # Services keep starting for a moment after the TV starts answering.
                self._sleep(4)
                return
            self._sleep(POLL_S)
        raise TvError(f"the TV did not wake within {self.cfg.wake_timeout} s")

    def _safe_power_state(self, log: Log) -> str | None:
        try:
            return self.power_state(log)
        except TvError:
            return None


class Tv(Controller):
    """The TV over SSH: `luna-send` as root, which needs a rooted TV and a key."""

    name = "ssh"

    def __init__(self, cfg: Config, *, run=subprocess.run, **kw):
        super().__init__(cfg, **kw)
        self._run = run

    # ----------------------------------------------------------------------- ssh ---
    def ssh_argv(self) -> list[str]:
        c = self.cfg
        argv = ["ssh", "-p", str(c.tv_ssh_port),
                "-o", f"StrictHostKeyChecking={c.tv_host_key_checking}",
                "-o", f"UserKnownHostsFile={c.known_hosts}",
                "-o", "ConnectTimeout=8", "-o", "ServerAliveInterval=3", "-o", "ServerAliveCountMax=3",
                "-o", "LogLevel=ERROR", "-T"]
        if c.tv_ssh_password:
            argv = ["sshpass", "-e", *argv, "-o", "PreferredAuthentications=password",
                    "-o", "PubkeyAuthentication=no"]
        else:
            argv += ["-o", "BatchMode=yes", "-o", "PreferredAuthentications=publickey",
                     "-o", "IdentitiesOnly=yes", "-i", c.tv_ssh_key]
        return argv + [f"{c.tv_user}@{c.tv_host}", "sh -s"]

    def ssh(self, script: str, log: Log, timeout: float = 40) -> str:
        if self.cfg.dry_run:
            log(f"[dry run] would run on the TV: {script}")
            return ""
        env = None
        if self.cfg.tv_ssh_password:
            import os
            env = {**os.environ, "SSHPASS": self.cfg.tv_ssh_password}
        try:
            p = self._run(self.ssh_argv(), input=script, capture_output=True, text=True,
                          timeout=timeout, env=env)
        except subprocess.TimeoutExpired:
            raise TvError("the TV stopped answering over SSH") from None
        if p.returncode != 0:
            # Every line: the one that says why ("Load key ...: Is a directory") is rarely the last.
            err = list(dict.fromkeys(l.strip() for l in (p.stderr or "").splitlines() if l.strip()))
            detail = " | ".join(err)[:600] if err else f"exit {p.returncode}"
            if "Host key verification failed" in (p.stderr or ""):
                detail = ("the TV's SSH host key changed; delete its line from "
                          f"{self.cfg.known_hosts} if that is expected")
            raise TvError(f"SSH to the TV failed: {detail}")
        return p.stdout

    # ---------------------------------------------------------------------- wake ---
    def reachable(self) -> bool:
        if self.cfg.dry_run:
            return True
        return self._port_open(self.cfg.tv_host, self.cfg.tv_ssh_port)

    def power_state(self, log: Log) -> str | None:
        if self.cfg.dry_run:
            return "Active"
        out = self.ssh(luna_once("luna://com.webos.service.tvpower/power/getPowerState"), log, timeout=20)
        m = re.search(r'"state"\s*:\s*"([^"]+)"', out)
        return m.group(1) if m else None

    def turn_on_screen(self, log: Log) -> None:
        self.ssh(luna_once("luna://com.webos.service.tvpower/power/turnOnScreen"), log, timeout=20)

    # -------------------------------------------------------------------- launch ---
    def launch(self, link: dict, log: Log, app_id: str | None = None) -> None:
        app_id = app_id or self.cfg.app_id
        if problems := self.cfg.problems("ssh"):
            raise TvError("; ".join(problems))
        self.wake(log)
        steps = [installed_check(app_id)]
        if self.cfg.close_first:
            steps.append(close_script(app_id))
        steps.append(launch_script(app_id, link))
        what = "Opening" if link["action"] == "open" else "Playing"
        log(f"{what} it in {app_id}…")
        last: TvError | None = None
        for attempt in range(3):
            try:
                out = self.ssh("; ".join(steps) + "\n", log, timeout=40)
                if "not-installed" in out:
                    raise NotInstalled(f"{app_id} is not installed on the TV")
                if self.cfg.dry_run or "launched" in out:
                    log("Sent. The TV should be on its way there.")
                    return
                last = TvError("the TV did not confirm the launch")
            except NotInstalled:
                raise
            except TvError as e:
                last = e
            # Right after a wake the TV's services can still be starting: try again shortly.
            log(f"Retrying ({last})…")
            self._sleep(3)
        raise last or TvError("launch failed")
