# Plyn Launcher

A small web app that turns your LG webOS TV on and opens a film or an episode in
[Plyn](https://github.com/plyn-tv/plyn) (PlxNative), the native Plex client for LG TVs, from your phone or computer.

1. Search your movies and shows, or pick from Continue Watching. Every Plex server your account
   can reach is read: your own and the ones shared with you.
2. Pick where to play it from. A title on several servers, or in several versions (4K and 1080p,
   say), is shown once with every option: server, resolution, HDR, codecs, bitrate and size. A
   show opens on its seasons and episodes, with the next one to watch marked.
3. Press **Play on TV** (or **Open on TV** to land on its page). The launcher wakes the TV
   with Wake-on-LAN if it is asleep, closes Plyn, and launches it with a
   [launch link](https://github.com/plyn-tv/plyn/blob/main/docs/launch-links.md) that names the server, the item and the version.

It runs in Docker on any always-on machine on the TV's network (a NAS, a Raspberry Pi, a home
server). It only reads your Plex libraries and never changes anything on them.

## What the TV needs

- **A way in: SSH or LG's remote API.** The *Control* switch on the page picks one (see
  [Two ways to reach the TV](#two-ways-to-reach-the-tv)). SSH needs a rooted TV that accepts an
  SSH login as `root` (e.g. the Homebrew Channel's SSH server); LG's remote API needs neither.
- **Plyn installed and signed in** to a Plex account that can see the servers you will pick
  from. Picking a version needs a Plyn build that reads the link's `media` key. An older build
  ignores it and plays its default version.
- **Stable or Debug.** The *App* switch on the page picks which Plyn install Play and Open
  launch: the stable app (`com.beb.plxnative`) or a debug build (`com.beb.plxnative.debug`), which
  installs alongside it with its own sign-in. The launcher remembers the choice, and a launch into
  an install the TV does not have stops with "… is not installed on the TV" (over SSH) or "the TV
  would not launch …" (LG remote).
- **Wake-on-LAN.** On webOS 4.x: *Settings → All Settings → General → Mobile TV On → Turn on via
  Wi-Fi* (the name differs a little between models). A webOS 4.5 TV drops SSH when it goes to
  standby, so without this the launcher can only reach a TV that is already on.
- **A fixed address.** Give the TV a DHCP reservation on your router so `TV_HOST` stays right.

## Setup

1. **Make an SSH key for the launcher and authorize it on the TV:**

   ```sh
   ssh-keygen -t ed25519 -N "" -f ~/.ssh/plyn_tv
   ssh root@<tv-ip> 'mkdir -p ~/.ssh && cat >> ~/.ssh/authorized_keys' < ~/.ssh/plyn_tv.pub
   ssh -i ~/.ssh/plyn_tv root@<tv-ip> echo ok     # must print ok with no password
   ```

   (If you cannot use a key, set `TV_SSH_PASSWORD` instead and drop the key volume.)

2. **Find the TV's MAC address** while it is on. Your router's list of connected devices shows it,
   or ask the TV over SSH and take the `link/ether` (or `HWaddr`) of the interface that carries
   the TV's IP address:

   ```sh
   ssh -i ~/.ssh/plyn_tv root@<tv-ip> 'ip addr 2>/dev/null || ifconfig'
   ```

   Use the MAC of the interface the TV is actually connected with (Wi-Fi and wired differ).

3. **Edit `docker-compose.yml`:** set `TV_HOST`, `TV_MAC`, and the key path on the left of the
   key volume.

4. **Start it:**

   ```sh
   docker compose up -d --build
   ```

5. Open `http://<docker-host>:8787`, press **Sign in with Plex** and approve the launcher on
   plex.tv. The sign-in is kept in `./data`, so you only do this once. (Or set `PLEX_TOKEN`.)

The first SSH connection trusts the TV's host key and pins it in `./data/known_hosts`. If you
reset the TV's SSH server and its key changes, the launcher refuses to connect until you delete
that line.

## Settings

All settings are environment variables in `docker-compose.yml`:

| Variable | Default | |
| --- | --- | --- |
| `TV_HOST` | (required) | The TV's IP address. |
| `TV_MAC` | (none) | The TV's MAC address. Without it a sleeping TV cannot be woken. |
| `TV_USER` / `TV_SSH_PORT` | `root` / `22` | SSH login. |
| `TV_SSH_KEY` | `/ssh/id_ed25519` | Private key inside the container. |
| `TV_SSH_PASSWORD` | (none) | Password login instead of a key (uses `sshpass`). |
| `TV_HOST_KEY_CHECKING` | `accept-new` | OpenSSH `StrictHostKeyChecking`. Use `yes` with your own `TV_KNOWN_HOSTS`. |
| `APP_ID` | `com.beb.plxnative` | The install launched until the page's switch picks another. An id other than stable or debug is added to the switch. |
| `CLOSE_FIRST` | `true` | Close Plyn before launching. Leave it on for webOS 4.x to 6.x, which read a link only on a cold launch. |
| `WOL_BROADCAST` | the TV's /24 + `255.255.255.255` | Comma-separated broadcast addresses for the magic packet. |
| `WAKE_TIMEOUT` | `180` | Seconds to keep trying to wake the TV. A TV that has slept overnight can take a while. |
| `LAUNCHER_PASSWORD` | (none) | Require this password (any user name) to use the web page. |
| `LISTEN_PORT` | `8787` | Port of the web page. |
| `PLEX_TOKEN` | (none) | Use this token instead of signing in from the page. |
| `PLEX_IGNORE_NETWORKS` | (none) | Comma-separated networks (`172.16.0.0/12, 10.88.0.0/16`) whose server addresses are never tried. A Plex server running in Docker advertises every bridge network it can see. Relay addresses are never ignored. |
| `DRY_RUN` | `false` | Log the TV commands instead of running them, to try the page without a TV. |

## Two ways to reach the TV

The *Control* switch under the header picks how the launcher talks to the TV. Both send Plyn the
same launch parameters, so Plyn behaves the same either way, and the launcher remembers the choice.

| | SSH | LG remote |
| --- | --- | --- |
| What it is | `luna-send` as `root` over SSH | LG's network remote API, the WebSocket service on ports 3001/3000 that LG's ThinQ app and Home Assistant use |
| The TV needs | root, SSH, the launcher's key | its remote-app access on (*LG Connect Apps* under Settings → Network on webOS 4; the name varies by model) |
| First use | mount the key (Setup) | press **Pair with TV** and accept the prompt on the TV, or just press Play and accept it then |
| Closing Plyn first | `closeByAppId`, then kills the process if it lingers | asks webOS to close it; nothing can force it |

Closing matters on webOS 4.x to 6.x: there Plyn reads a link only when it starts, and an app that
is already running only comes to the front ([launch-links.md](https://github.com/plyn-tv/plyn/blob/main/docs/launch-links.md)). With LG
remote the job log warns when Plyn is still in front after the close. If you see that warning and
the film does not open, LG's close did not end Plyn on your TV, and SSH is the reliable route.

The pairing key is kept in `./data/state.json`, and **Forget** drops it (the next use asks on the
TV again). Wake-on-LAN works the same with both.

## Networking and security

- The compose file uses **host networking** so the Wake-on-LAN broadcast reaches your LAN. On a
  bridged network the packet stays inside Docker; if you must bridge, set `WOL_BROADCAST` to your
  LAN's broadcast address and expect it to work only on some setups.
- Anyone who can open the page can turn your TV on and start films, and the launcher holds your
  Plex sign-in and a root key (or an LG remote pairing) for the TV. Keep it on your home network, and set
  `LAUNCHER_PASSWORD` if others share that network. Do not expose it to the internet.
- Plex tokens stay on the server side. The page gets posters through the launcher, never a token.
- A server's address is used only after it answers `/identity` as that server's own
  `machineIdentifier`, so no token is sent to a machine that has not proven which server it is.
  All of a server's addresses are tried at once, and the launcher stops waiting as soon as no
  address still pending could beat the best one that answered (local before remote, HTTPS before
  HTTP, relay last), so addresses that never answer cost no time once a good one has.

## Troubleshooting

| What you see | What to do |
| --- | --- |
| "the TV is asleep and TV_MAC is not set" | Set `TV_MAC`. |
| "the TV did not wake within 180 s" | Check *Turn on via Wi-Fi* is on, the MAC is the connected interface's, and the container uses host networking. Some TVs stop answering Wake-on-LAN after a long time unplugged; turn the TV on once with the remote. |
| "SSH to the TV failed: Permission denied" | The key is not in the TV's `~/.ssh/authorized_keys`, or the mounted path is wrong. Test with the `ssh -i` line in Setup. |
| "cannot reach LG's remote API on the TV" | The TV is off, or its remote-app access (*LG Connect Apps*) is off. Ports 3001 and 3000 must be reachable from the launcher's machine. |
| "the TV refused the launcher: 403 User denied access" | The prompt on the TV was declined. Press **Pair with TV** again and accept it. |
| "the TV would not launch …" (LG remote) | The TV's own reason follows, usually that the chosen install is not on the TV. |
| "the TV's SSH host key changed" | Expected after re-rooting or resetting the TV: delete the TV's line from `./data/known_hosts`. |
| A server shows as offline | None of its addresses answered as that server from the launcher's machine. A router that blocks `*.plex.direct` DNS stops HTTPS names on the LAN; the launcher then tries the plain local address, which fails only when the server is set to *Secure connections: Required*. |
| The TV turns on but Plyn stays on Home | The TV's Plyn is signed in to an account that cannot see that server, or the item is gone. Plyn writes a `deeplink:` line to its event log saying which. |
| The wrong version plays | The TV's Plyn build predates the `media` key; update it. |

## Development

The app is plain Python 3 with no dependencies outside the standard library, so it runs without
Docker too:

```sh
cd plyn-launcher
DATA_DIR=./data TV_HOST=<tv-ip> TV_MAC=<mac> TV_SSH_KEY=~/.ssh/plyn_tv python3 -m launcher
python3 -m unittest discover -s tests -v      # stub plex.tv, PMS and LG remote on loopback, fake ssh
```

The TV commands are the ones [Plyn's repository](https://github.com/plyn-tv/plyn) runs against the TV with its own tools
(see `launcher/tv.py`).
