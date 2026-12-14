"""Configuration, read once from the environment (docker-compose.yml documents every key)."""
from __future__ import annotations

import ipaddress
import os
import re
from dataclasses import dataclass, field

MAC_RE = re.compile(r"^[0-9A-Fa-f]{2}([:-]?[0-9A-Fa-f]{2}){5}$")
APP_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
# The Plyn installs the page offers to launch. A debug build installs alongside the stable app.
INSTALLS = (("com.beb.plxnative", "Stable"), ("com.beb.plxnative.debug", "Debug"))


def _bool(value: str | None, default: bool) -> bool:
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


def _int(value: str | None, default: int) -> int:
    try:
        return int(value) if value not in (None, "") else default
    except ValueError:
        return default


@dataclass(frozen=True)
class Config:
    data_dir: str = "/data"
    listen_host: str = "0.0.0.0"
    listen_port: int = 8787
    # Optional HTTP Basic password for the web UI (any user name).
    password: str = ""

    plex_tv_url: str = "https://plex.tv"
    # Optional: a token supplied up front instead of the in-app "Sign in with Plex" flow.
    plex_token: str = ""
    product: str = "Plyn Launcher"

    tv_host: str = ""
    tv_mac: str = ""
    tv_user: str = "root"
    tv_ssh_port: int = 22
    tv_ssh_key: str = "/ssh/id_ed25519"
    tv_ssh_password: str = ""
    # accept-new: trust the TV's key the first time and pin it in DATA_DIR/known_hosts.
    tv_host_key_checking: str = "accept-new"
    tv_known_hosts: str = ""
    # The install launched until the page picks another (the page's choice is kept in DATA_DIR).
    app_id: str = "com.beb.plxnative"
    # Close the app before launching: webOS 4.x-6.x only reads a link on a cold launch.
    close_first: bool = True

    wol_broadcasts: tuple[str, ...] = field(default_factory=tuple)
    wol_port: int = 9
    wake_timeout: int = 180

    # Log the TV commands instead of running them (try the UI without a TV).
    dry_run: bool = False

    # Server addresses never to try (a server in Docker advertises every bridge it can see).
    ignore_networks: tuple = field(default_factory=tuple)

    @property
    def known_hosts(self) -> str:
        return self.tv_known_hosts or os.path.join(self.data_dir, "known_hosts")

    @property
    def broadcasts(self) -> tuple[str, ...]:
        """Where the magic packet goes: the configured list, else the TV's /24 and the global one."""
        if self.wol_broadcasts:
            return self.wol_broadcasts
        out = []
        if re.match(r"^\d+\.\d+\.\d+\.\d+$", self.tv_host):
            out.append(".".join(self.tv_host.split(".")[:3]) + ".255")
        out.append("255.255.255.255")
        return tuple(out)

    def installs(self) -> list[tuple[str, str]]:
        """The installs the page offers: stable and debug, plus APP_ID when it names another."""
        out = list(INSTALLS)
        if self.app_id not in dict(out) and APP_ID_RE.match(self.app_id):
            out.append((self.app_id, self.app_id))
        return out

    def problems(self, control: str = "ssh") -> list[str]:
        """What stops a launch, in words the UI can show. The SSH key matters only over SSH."""
        out = []
        if not self.tv_host:
            out.append("TV_HOST is not set")
        if self.tv_mac and not MAC_RE.match(self.tv_mac):
            out.append("TV_MAC is not a MAC address")
        if not APP_ID_RE.match(self.app_id):
            out.append("APP_ID is not a webOS app id")
        if control == "ssh" and not self.dry_run and not self.tv_ssh_password:
            key = self.tv_ssh_key
            if os.path.isdir(key):
                # Docker makes an empty folder when a bind mount's host path does not exist.
                out.append(
                    f"{key} is a folder, not a key: the key's path on the host did not exist when "
                    "the container was created, so Docker made an empty folder instead (with "
                    "`sudo docker compose`, `~` means /root). Fix the path in docker-compose.yml "
                    "and recreate the container")
            elif not os.path.isfile(key):
                out.append(f"no SSH key at {key} (mount one, or set TV_SSH_PASSWORD)")
            elif not os.access(key, os.R_OK):
                out.append(f"the SSH key at {key} is not readable inside the container")
        return out

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "Config":
        e = os.environ if env is None else env
        bcasts = tuple(b.strip() for b in e.get("WOL_BROADCAST", "").split(",") if b.strip())
        return cls(
            data_dir=e.get("DATA_DIR", "/data"),
            listen_host=e.get("LISTEN_HOST", "0.0.0.0"),
            listen_port=_int(e.get("LISTEN_PORT"), 8787),
            password=e.get("LAUNCHER_PASSWORD", ""),
            plex_tv_url=e.get("PLEX_TV_URL", "https://plex.tv").rstrip("/"),
            plex_token=e.get("PLEX_TOKEN", ""),
            tv_host=e.get("TV_HOST", "").strip(),
            tv_mac=e.get("TV_MAC", "").strip(),
            tv_user=e.get("TV_USER", "root"),
            tv_ssh_port=_int(e.get("TV_SSH_PORT"), 22),
            tv_ssh_key=e.get("TV_SSH_KEY", "/ssh/id_ed25519"),
            tv_ssh_password=e.get("TV_SSH_PASSWORD", ""),
            tv_host_key_checking=e.get("TV_HOST_KEY_CHECKING", "accept-new"),
            tv_known_hosts=e.get("TV_KNOWN_HOSTS", ""),
            app_id=e.get("APP_ID", "com.beb.plxnative").strip(),
            close_first=_bool(e.get("CLOSE_FIRST"), True),
            wol_broadcasts=bcasts,
            wol_port=_int(e.get("WOL_PORT"), 9),
            wake_timeout=_int(e.get("WAKE_TIMEOUT"), 180),
            dry_run=_bool(e.get("DRY_RUN"), False),
            ignore_networks=parse_networks(e.get("PLEX_IGNORE_NETWORKS", "")),
        )


def parse_networks(value: str) -> tuple:
    """`172.16.0.0/12, 10.88.0.0/16` -> networks. A malformed entry stops the launcher at start,
    so a typo never silently ignores nothing."""
    out = []
    for part in (value or "").replace(";", ",").split(","):
        part = part.strip()
        if part:
            try:
                out.append(ipaddress.ip_network(part, strict=False))
            except ValueError:
                raise SystemExit(f"PLEX_IGNORE_NETWORKS: '{part}' is not a network (e.g. 172.16.0.0/12)")
    return tuple(out)
