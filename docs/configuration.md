# Configuration

boardctrl separates **mechanism** (this repository) from **knowledge about your installation**
(configuration). This page describes where configuration is read from and every file format.

## Profiles

Everything a host knows about hardware is a **platform**: a directory with the same shape, whoever
wrote it. A host reads its shipped platforms first and the site last, so the site wins:

| Profile | Contents | Location |
|---|---|---|
| Shipped | Public hardware knowledge: SoC facts, board header pin maps, hooks for public tool formats | `platforms/<name>/` in this repository |
| Site | Your hosts, build servers, SDK trees, boot and flash recipes, probe images, boards, hints, site plugins | first existing of `$BOARDCTRL_SITE`, `~/.config/boardctrl/site`, `/etc/boardctrl/site` |
| Core | Generic fallbacks a host always has (the `hooks/` directory) | this repository |

It is one mechanism, not three: each platform contributes the same kinds of directories —
`boards/`, `socs/`, `hooks/`, `sdk/{families,servers,workspaces,instances}/`, `duts/`, `hints/` and
`providers/` (provider code) — and a file in a later layer replaces the file with the same name in an
earlier one. SoC facts are deep-merged key by key, so a site can add probe images to a shipped
platform without copying it.

The shipped platforms are complete enough to run a board on their own, and each one is an example of the
files a platform can carry: `platforms/spacemit/` for boards, SoCs, hooks and hints, `platforms/rockchip/`
for what a partial SoC file looks like. `tests/fixtures/site/` shows the files only a site has — hosts, DUT
records, SDK trees, remotes, deploy targets and site plugins — and is complete enough to copy.

A rule of thumb for contributors: if anyone who buys the hardware sees the same thing — boot-ROM
output, a header pinout, a vendor's documented image format — it can go in a shipped platform. Anything about
your machines, accounts, trees or procedures belongs in the site.

## Site layout

```text
site/
├── boardctrl.yaml           # optional settings for this layer
├── .boardctrl-ignore               # optional: files deploy/install scripts do not ship
├── remotes.json             # board hosts the CLI talks to
├── hosts/<host>.yaml        # configuration of each boardctrld
├── deploy/<host>.env        # how deploy.sh reaches and installs each host
├── boards/<board>.yaml      # GPIO header pin maps (if no shipped platform has yours)
├── socs/<soc>/              # SoC facts and probe images
├── sdk/families/*.yaml      # build styles          ─┐
├── sdk/servers/*.yaml       # build servers           │ see sdk.md
├── sdk/workspaces/*.yaml    # shared source trees     │
├── sdk/instances/*.yaml     # SDK targets            ─┘
├── duts/*.yaml              # boards declared statically (probed ones live on the host)
├── hooks/<kind>/<name>      # site-specific hooks, e.g. a flash tool wrapper
├── hints/*.md               # notes for agents and people
├── socs/<soc>/*.md          # one SoC's notes, beside its soc.yaml
├── skills/<id>.md           # one SDK's skill
└── providers/<name>/provider.py  # provider code: implementations of a role (see porting.md)
```

`tests/fixtures/site/` contains a working example of every file; the test suite runs against it. A site
that still carries code under `modules/<name>/module.py` is read too — the name sites used before providers.

### .boardctrl-ignore

`tar --exclude-from` patterns (one per line) for site files that `deploy.sh` and
`install-client.sh` must not copy to hosts and clients, such as notes or test records.

### hints/*.md

Free-form Markdown shown by `boardctrl hints` and included in every `SKILL.md` that `boardctrl install`
writes. Use them for conventions agents should follow at your site. Hints are copied to hosts and
clients, so do not put secrets in them.

## Host configuration (`hosts/<host>.yaml`)

```yaml
host:
  id: lab-1                      # must match the file name and deploy/<host>.env
  description: lab bench 1
server:
  bind: 0.0.0.0                  # default 127.0.0.1 (local only)
  port: 8765
  state_dir: /var/lib/boardctrl        # leases, probed boards, runtime GPIO settings, artifact cache
  auth_token: null               # set it whenever bind is not 127.0.0.1, here or as BOARDCTRL_TOKEN in
                                 # /etc/boardctrl/boardctrld.env on the host (see SECURITY.md)
env:                             # values hooks receive: see "Host environment" below
  BSP_TFTP_SERVER: 192.0.2.20
  BSP_SDK_OUTPUT: /srv/sdk-output
  BSP_SERIAL_LOG_DIR: /root/.serial-mux/logs
  BSP_SMTTY: smtty
providers:                       # what this host loads, by name; `modules:` is the key sites wrote before
  gpio:                         # dut drives reset lines through it (`gpio_relay:` and the role name still load it)
    board: example-40pin         # a boards/<id>.yaml from a platform or the site
    backend: sysfs               # sysfs | gpiod | mock
    hw_timeout_s: 3.0            # GPIO calls slower than this mark the backend degraded
    pinmux: true                 # read pinctrl state to flag pins muxed to other functions
    max_pulse_ms: 60000
    protected: [P29]             # pins that must never be driven (probe skips them too)
    channels:                    # baseline channel modes, see gpio-relay.md
      P11: {mode: button}
    aliases:                     # read-only baseline aliases
      bench/fan: P13
  sdk: {}                        # serve the SDK catalog (list/show/plan) over HTTP
  dut:                            # the framework's own: always on, configured here
    smtty: smtty                 # serial-mux client and daemon commands
    serial_mux: serial-mux
    serial_log_dir: ~/.serial-mux/logs
    fastboot: fastboot
    hook_dirs: []                # extra hook directories, searched first
    product_dir: "{artifacts_dir}"  # what hooks call the product: a path, or a template with
                                 # {sdk} / {artifacts_dir}; absent = the artifact directory itself
    flash:                       # `dut flash` packages (see cli.md "Flashing a package")
      max_package_bytes: 17179869184  # largest package the host takes, uploaded or downloaded (16 GiB)
      url_cache_ttl_s: 86400     # a server with no ETag/Last-Modified is not asked again for this long; 0 = off
    cache:                       # the artifact cache (pulled builds, packages): what it keeps; 0 turns a limit off
      ttl_s: 604800              # an entry unused this long is removed (7 days)
      max_bytes: 53687091200     # kept under this size (50 GiB), least recently used first
      min_free_bytes: 5368709120 # and the disk under it keeps this much free (5 GiB)
                                 # entries a running job uses are never removed; `status` shows modules.dut.cache
    network:                     # what hooks tell a board to use (all keys optional)
      board_subnet: 192.0.2.0/24 # the boards' DHCP subnet (no default: boardctrl does not run that DHCP)
      host_address: 192.0.2.20   # this host on the board network (default: server.bind or an announced address)
      export_address: 192.0.2.20 # the address other machines use (default: an announced address, else host_address)
    ssh_console:                 # optional: `ssh boardctrl-<dut>@host` opens that board's console
      enabled: false
      prefix: boardctrl-
    slots:
      auto_console: true         # every new serial adapter gets a slot and a serial-mux console of its own
      patterns: []               # device globs the probe/consoles hook scans (default: ["ttyUSB*"])
      exclude: []                # ttys that are not slots, e.g. [/dev/ttyACM*] (a debug probe's CDC port)
    probe:
      pin_order: [history, relay, number]   # which reset lines to try first: lines slots had before,
                                            # lines set up as relays/buttons, then by pin number
      retry_ambiguous: 1         # press a line that made several consoles speak again, this many times
      watch_s: 3.0               # how long to watch consoles/USB after each reset pulse
      pulse_ms: 1000             # reset pulse width while probing
      usb_vids: []               # USB vendor ids to consider (default: from the SoC facts)
      default_soc: null          # used when no boot-ROM fingerprint matches
      default_sdks: {}           # per SoC; empty = every SDK target of that SoC
```

Relative paths are resolved against the directory of the host file. Environment variables
`BOARDCTRL_BIND`, `BOARDCTRL_PORT`, `BOARDCTRL_STATE_DIR` and `BOARDCTRL_TOKEN` override the `server` keys.

### Host environment

The top-level `env:` map holds values for hooks: any name, as many as you need. Hooks receive
the map as `req["env"]`, in their process environment, and may use `${NAME}` and
`${NAME:-default}` in their `args` (see [hooks/README.md](../hooks/README.md)).

```yaml
env:
  BSP_TFTP_SERVER: 192.0.2.20       # literal values
  BSP_SDK_OUTPUT: /srv/sdk-output
  BSP_SERIAL_LOG_DIR: /root/.serial-mux/logs
  BSP_SMTTY: smtty
  BSP_HOME: env:HOME                # `env:NAME`: take boardctrld's process environment
```

A string written exactly as `env:NAME` is a reference to the environment boardctrld runs with;
this works anywhere in the host file (top level, `server`, `providers`, nested lists and maps), so
paths and tokens need not be repeated. `env:NAME` is resolved once at startup; when `NAME` is
unset, boardctrld refuses to start and names it. For the service, put such variables in
`/etc/boardctrl/boardctrld.env`.

Hook arguments expand from the **host env map** (not from the whole process environment), so a
hook gets the same values whether it reads `req["env"]`, its own environment, or an `args` entry.

### Product and network for hooks

`providers.dut.product_dir` says where hooks on this host find a build's product. It may be a
literal path, or a template with `{sdk}` (the SDK instance id) and `{artifacts_dir}` (the
artifact directory on the build server); with no value the artifact directory itself is passed.
`boardctrl dut flash` package hooks always get the unpacked package directory instead. This is an opaque path supplied to
the hook: boardctrl does not mount Samba/CIFS, translate Windows/UNC paths, or redirect the SDK's SSH artifact pulls through
it. A hook may run `scp` itself or use a share the site manages separately.

`providers.dut.network` gives hooks the board network facts they would otherwise guess: the
boards' DHCP subnet, this host's address there, and the address other machines use. Missing
keys default from `server.announce.addresses` (first entry) and `server.bind` (a concrete
address); `board_subnet` has no default because boardctrl does not run the boards' DHCP server.

### Site images

Images a host stages (probe images, images a `media_boot` stages) are often not yours to publish. Keep them
out of the shipped platforms: put the file in `<site>/socs/<soc>/`, or list it in the site's `socs/<soc>/soc.yaml`
with its hash and where it comes from, and keep the file out of git:

```yaml
images:
  handoff:
    file: handoff.bin
    sha256: <hex>
    source: {git: git@git.example.org:team/tools.git, ref: <commit>, path: boot/handoff.bin}
    # or source: {url: https://…}, or source: {file: /path/on/this/machine}
```

`boardctrl images sync` fetches each listed image no layer holds into `<site>/.blobs/<sha256>/<file>`,
once, and keeps it only if it hashes to its `sha256`; `deploy.sh` runs it before shipping the site,
so hosts get the images and never fetch anything. Put `.blobs/` in the site's `.gitignore`. A newer
image is a new `sha256` and `ref` (or a new entry) and another sync.

### Host registry

A board host that gets its address from DHCP, or sits behind NAT, can tell a registry where it
is instead of being listed by hand in every `remotes.json`. The registry is a `boardctrld` with
the `registry` provider, typically on a machine every host and client can reach:

```yaml
# hosts/registry.yaml — a registry needs no other provider
host: {id: registry}
server: {bind: 0.0.0.0, port: 8765, state_dir: /var/lib/boardctrl, auth_token: null}
providers:
  registry:
    stale_s: 300          # hosts not heard from for this long are no longer offered to clients
    trust_proxy: false    # true behind a reverse proxy: take the address from X-Forwarded-For
```

Each board host announces itself with `server.announce`:

```yaml
server:
  announce:
    url: http://registry.example.internal:8765
    interval_s: 60        # how often (default 60)
    ssh_user: root        # clients then get an ssh route for tunnels and `boardctrl dut pipe`
    addresses: []         # extra addresses to offer; default: this machine's own
    token: null           # the registry's API token, if it has one (or $BSP_REGISTRY_TOKEN)
```

Each host also watches for serial devices (`/dev/ttyUSB*`) and USB devices
coming and going (`providers.dut.watch_ports`, on by default; `{interval_s: 2}` sets how often it
looks, `false` turns it off). A change is published on the host as `dut.ports` and announced to
the registry at once with the host's current ports, and the registry publishes `registry.ports`
with what was added and removed, so a newly cabled board is noticed within seconds.

The registry records the address each announcement came from and offers it first, so a host
behind NAT is reached at the address others see. `$BSP_REGISTRY_URL` sets `announce.url` from
the environment. `boardctrl status` on the host shows the last announcement; on the registry, `boardctrl
registry list` (and `GET /api/v1/registry/list`) shows the hosts.

### Console logins

With `providers.dut.ssh_console.enabled: true`, the host keeps one system user per board, named
`<prefix><dut>`. Logging in as that user over ssh (no password) attaches to the board's console
and nothing else: there is no shell, port forwarding is disabled, and Ctrl-A Ctrl-X ends the session (picocom's keys;
Ctrl-C and every other key go to the board).
The users follow the board registry automatically — they are created when a board is added,
renamed with it, and deleted (ending open sessions) when it is removed. Disabling the option
removes the users and every file boardctrl installed for them. `boardctrl dut logins` lists the ready-to-use
`ssh` commands. Only enable it on networks where everyone may use the boards' consoles.

## Boards (`duts/*.yaml`)

```yaml
id: example-board
host: lab-1
board: board-x                   # board model, free text
soc: soc-b                       # a SoC id
description: shelf 2, left
console: {alias: example-board}  # serial-mux alias; add `device: /dev/ttyUSB0` to start one,
                                 # `prompt: "# $"` to override the SDK's shell prompt
fastboot: {usb: "usb:1-1.2"}     # the selector `fastboot devices -l` shows
control:
  backend: gpio-relay            # actor: gpio-relay | human (alias: manual); it does not decide media boot
  reset: {pin: P33, mode: button, pulse_ms: 1000}
  fdl:
    strategy: strapped           # topology, independent of actor:
                                 # strapped: every reset enters FDL; media_boot is needed to boot the media
                                 # button: on-demand FDL; a plain reset boots media, no media_boot wrapper
                                 # unset: topology unknown; enter-fdl refuses to guess
    # pin: P35
    # expect: {console: "...", fastboot: "..."}   # override the SoC's download_mode
  human:                         # human backend only (all optional)
    timeout_s: 900
    reset: "press the red button"
    fdl: "hold BOOT, press RESET, release BOOT"
sdks: []                         # empty = every SDK target of the board's SoC
```

Probed and bound boards are stored on their host; `boardctrl dut export --dir DIR` writes them in this format, one file per board.

## Clients

### remotes.json

```json
{
  "remotes": {
    "lab-1": {
      "url": "http://192.0.2.20:8765",
      "fallback_urls": ["http://lab-1.example.internal:8765"],
      "ssh": "root@192.0.2.20",
      "token": null,
      "description": "lab bench 1"
    }
  }
}
```

The client tries `url`, then each fallback, then HTTP tunnelled through `ssh` (the host's API
on its loopback interface, reached with `ssh … curl`).

With `"registry": "http://registry.example.internal:8765"` at the top level (or
`$BSP_REGISTRY`), the client also lists every host that announced itself there recently (see
[Host registry](#host-registry)). A host listed in the file as well keeps its token, ssh route
and description, and is tried at its announced addresses first. A registry that cannot be read
is reported by `boardctrl hosts` and otherwise ignored. `<site>/remotes.json` is shared by all
users of the site; `boardctrl remote add/remove/use` edits a personal overlay at
`~/.config/boardctrl/remotes.json` (or `$BOARDCTRL_CONFIG`, or `$XDG_CONFIG_HOME/boardctrl/remotes.json`).

### Which hosts a command uses

1. `--url URL`, else `-r NAME[,NAME…]` (case-insensitive, unique prefixes allowed; `-r all`
   for every host), else `$BOARDCTRL_URL`, else `$BOARDCTRL_REMOTE`.
2. Without any of these: a `boardctrld` with its DUT answering on `127.0.0.1:8765`
   (local mode, when you run boardctrl on a board host), else the default set with `boardctrl remote use`, else every remote.

Board commands (`boardctrl dut …`) find the host that owns the board by asking all selected hosts.
Host commands (`boardctrl gpio …`, `relay`, `button`, …) run on each selected host in turn; commands
that change state refuse to run when more than one host is selected. With `--stateless`
(`BOARDCTRL_STATELESS=1`) the personal overlay, the saved default and saved lease tokens are ignored
and a host must be named explicitly.

### Files the client writes

| File | Contents |
|---|---|
| `~/.config/boardctrl/remotes.json` | Personal remotes and the default remote |
| `~/.config/boardctrl/leases.json` | Lease tokens of the boards and SDKs you hold (mode 0600) |

## Environment variables

| Variable | Used by | Meaning |
|---|---|---|
| `BOARDCTRL_SITE` | all | Site directory |
| `BOARDCTRL_URL`, `BOARDCTRL_REMOTE` | client | Host selection (see above) |
| `BSP_REGISTRY` | client | Registry to list announced hosts from (like `"registry"` in `remotes.json`) |
| `BSP_REGISTRY_URL`, `BSP_REGISTRY_TOKEN` | host | Registry this host announces itself to, and its token |
| `BOARDCTRL_TOKEN` | client, host | API token: sent by the client (like `--token`); required by the host for changes |
| `BOARDCTRL_STATELESS` | client | `1`: ignore saved defaults and lease tokens |
| `BOARDCTRL_LEASE`, `BSP_LEASE`, `BSP_SDK_LEASE` | client | Lease token for `dut` / `sdk` commands |
| `BOARDCTRL_HOLDER`, `BSP_HOLDER` | client | Holder name for leases (default `$USER`) |
| `BOARDCTRL_HOOKS_PATH`, `BSP_HOOKS_PATH` | host | Hook directories, searched before the site's |

`BSP_*` names are still read when the `BOARDCTRL_*` one is unset; the `env:` map of a host config keeps whatever
names a site's hooks use (the examples use `BSP_*` for that reason).
| `BOARDCTRL_CONFIG` | client | Path of the personal `remotes.json` |
| `BSP_SDK_CATALOG` | client | An extra SDK catalog directory, highest priority |
| `BSP_SDK_LOCAL` | client | `1`: run SDK operations locally instead of over ssh (on the build server) |
| `BSP_HOOKS_PATH` | host | Extra hook directories (`:`-separated), searched first |
| `BOARDCTRL_BIND`, `BOARDCTRL_PORT`, `BOARDCTRL_STATE_DIR` | host | Override `server.*` in the host config (also settable in `/etc/boardctrl/boardctrld.env`) |
