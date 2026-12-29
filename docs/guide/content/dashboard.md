# Read the dashboard

## Marine

![Crayon drawing of a phone showing connected radios, with a magnifying glass enlarging one radio and its links.](../assets/dashboard-crayon.png)

### Look. Tap. Look closer and then think.

1. **Connect to your radio.** Use its cable or Wi-Fi access point.
2. **Open [the status page](http://manet.local/).** Look for your friends' radios there.
3. **Tap a radio.** See its connections and details.

Turn your phone sideways to see the map beside the radios. Upright works too.
If the page says the connection was lost, it is showing the last status it
received. Check your connection to the radio.

A radio being on does not mean it can hear the others. A line on the map does not promise a particular download speed.

A **Radio Device Name** beside a radio tells you which radio it is, such as
the vehicle or person carrying it. Type one in **Radio Device Name** and press
**Save**. You do not need the admin password.

If the mesh runs OpenTAKServer, the **ATAK Callsign** row below it makes an
ATAK package for your phone. See
[Set up an ATAK connection](services.md#user-set-up-an-atak-connection).
**Download mesh certificate** is for the TAK server's web page. ATAK does not
need it.

ATAK phones share this radio's position. Under **ATAK PHONES**, choose which
phone sets the group's location. You do not need the admin password.

Need to change radio settings? Open [Manage](http://manet.local/manage/) and ask an adult for help with the admin password.

## User

### Start with the status page

Connect your phone or computer to the radio you want to inspect, then open **[http://manet.local/](http://manet.local/)**. The status page needs no password and refreshes about every 15 seconds while visible. If the name does not resolve, use that radio's local IP address (your device's default gateway). See [device connections](connect.md) if you cannot reach it.

Use landscape on a phone to see the topology and node list side by side.
Management puts its sections down the left edge. Portrait stacks the status
panels and puts the management sections above the content. Tap a node's name
row to expand or collapse its details. Controls inside the details stay open.
If a refresh fails, a notice says the displayed status is from the last
successful update. It clears automatically when the radio responds again.

When your phone opens **Manage**, the address changes from `manet.local` to
this radio's own IP address before you sign in. Keep that page open through
a hotspot reconnect. If the radio receives a new address allocation, reopen
`manet.local` and sign in again. The Uplink list recovers saved built-in scans
after reconnecting and shows their age. A scan older than five minutes needs
a rescan before connecting.

The topology shows the mesh as seen by this radio. The links are logical connections. They do not indicate physical distance or direction. Expand a node to inspect its addresses, uptime, radio interfaces, attached devices, and hosted services. GPS and battery information appear when available. This radio's own panel also shows its installed MANET version. Include it when reporting a problem. Check which interface carries a route: a peer may still be reachable through HaLow even when its Wi-Fi link is absent.

![The MANET status dashboard showing mesh topology and the node list.](../../images/webui/status-topology.png)

Radio entries can show a **Radio Device Name** alongside their hostname. Set or
clear your radio's name in **Radio Device Name** at the top of this public
page, then press **Save**. No admin password is needed. Anyone connected to
this radio can change it. It works with static
and automatic channels. The label is manually assigned to the radio, so it
does not prove who is connected or controlling location.

### Choose the ATAK controlling phone

When ATAK is enabled, this radio's expanded panel includes **ATAK PHONES**. It
lists present callsigns, **Wired** or **Wi-Fi**, and **Controls location**. Tap
**Set location from this phone** beside another phone to choose it without an
admin login. Wait for the panel to refresh. Everyone still receives the radio's
position. Only the controller can supply a manual point or acknowledge its GPS
alerts. The choice persists across reboot and takes priority while that phone
is present. See [location and ATAK](location.md) for replacement-phone behavior.

### Understand what the numbers mean

Link values in Mbit/s are BATMAN's estimate of throughput for choosing paths. They are not the result of a file transfer or a speed test. A high radio connection rate also does not guarantee that an application will achieve that speed across several hops.

Peer information is shared over the mesh and can arrive later than a local change. Pay attention to stale or missing observations.

### Find the right management tab

Open **[Manage](http://manet.local/manage/)** and sign in with the admin password chosen at flashing time. The Wi-Fi AP password, radio user password, and the management password serve different purposes.

| Tab | Use it for |
|---|---|
| Topology | Inspect nodes and their interfaces. |
| Radio config | Radio interfaces on/off, supported channel controls, and Wi-Fi transmit power. |
| Measure | Run iperf throughput or ping measurements. |
| Sessions | Review and download saved measurement results. |
| Uplink | Scan one of this node's mesh radios or its onboard Wi-Fi, tap a network in the scrolling list, then connect. When the onboard Wi-Fi runs the phone hotspot, choose whether the hotspot moves to the 5 GHz mesh radio or turns off while connected. The current network and its state appear at the top. Hotspots matching this radio's own hotspot naming pattern are omitted. When the saved network comes from a different access point, **Use this access point** appears with the current network. |
| Voice | Check audio health, choose a talk group, or coordinate a codec change. |
| Node config | Change local client settings and shared mesh settings. |

See [changing settings](settings.md) before applying a change that could disconnect the mesh.

### Check recovery and measure a path

Expand **Mesh recovery** in management or this node's status panel. It explains observed and agreed Wi-Fi channels, acknowledgements, recovery holds, and the last verified clock source. A ready HaLow interface alone is not evidence of a connected peer.

An expired agreement keeps the observed channels visible. If the radio cannot
refresh its observations, it retains the last known channels and peer count
until a successful read replaces them.

For an actual performance check, use **Measure**, select the peer, direction, and test, then keep the radios in place while it runs. The radio you are connected to is always the source. Throughput tests use the network, so schedule them when that traffic will not disturb voice or other work. Use a meaningful session label and export results from **Sessions** for comparison.

Your login lasts up to 48 hours on this radio. A reboot, web-service restart, or admin-password change requires a new login. An expired login does not mean the mesh has failed.

For test selection and interpretation, continue to
[measure a connection](measurements.md). The [radio controls](radios.md),
[internet](internet.md), [services](services.md), and [power](power.md)
chapters explain the corresponding status and management results.

## Developer

### Local radio status page

CSS uses screen orientation and height for the landscape phone layout, while
portrait keeps stacked panels. Public node disclosures are native buttons
with `aria-expanded`. Refresh restores focus to the same node disclosure.
Management uses labelled tabs and panels, with arrow keys and Home/End for
navigation. The portrait topology divider supports keyboard resizing between
180 and 640 pixels. The public refresh notice retains the previous topology
and clears only after `/api/data` succeeds. These presentation changes add no
radio operations or polling requests.

Public node rows and management topology cards display the local
`device_name` or a peer's registry `DEVICE_NAME`. The hostname remains visible.
Names are escaped as text. Local edits are visible before the next telemetry
publication, while peers retain the last received label until it is replaced.
The public editor posts only `device_name` to `/api/device-name`. It admits
clients in this radio's DHCP pool with bounded same-origin JSON, then saves
the local label under the management write lock and invalidates cached status.
Other configuration still requires an admin session. Polling preserves drafts,
and an in-flight status response cannot overwrite a completed name save.

`mesh-status.py` serves port 80 and includes the management handlers from
`manet_manage.py`. Public read-only routes include `/api/data`, `/api/local`,
`/api/peer/<ip>`, and `/api/debug`. `/api/local` reports the installed
release from the first line of `/etc/manet_version.txt`. Peers do not yet
publish theirs. Management and `/api/admin/*` require a
session. Application checks admit only localhost and this node's client
pool, read on each request, so other radios get 403 even before the firewall
rule exists. `manet-ui-firewall.sh` applies the same limit to port 80 as soon
as the node claims its pool, as described in the [connection guide](connect.md).

Every HTML page carries a Content-Security-Policy. Scripts run only with a
fresh per-response nonce, controls use event listeners instead of inline
handlers, and all resources are same-origin. Inline styles are still allowed.
Pages also send `nosniff` and same-origin referrer headers.

No network bandwidth is used for this display. The server combines live BATMAN originator, neighbor, and gateway queries with `/var/run/mesh_node_registry`, `/etc/mesh.conf`, and allocation state. Peer details come from Alfred-derived records. Even though the route is named `/api/peer/<ip>`, it does not fetch a remote node's HTTP page. `manet_peer_radios.py` constructs the interface displays from locally saved data.

This is a local observer of a distributed system, so the displayed fields do
not all describe one instant:

| Observation | What it establishes | What it does not establish |
|---|---|---|
| Live BATMAN originator/neighbor query | The local forwarding view and available next-hop information | That every other node sees the same topology |
| A peer's Alfred telemetry | The last reported radio, service, and operating state | The peer's current settings between publications |
| Local allocation and configuration | Which addresses/settings this node owns or intends to use | Successful remote application of a shared change |
| A measurement result | Observed traffic performance between its endpoints during that test | Permanent capacity or a guaranteed radio path |

Identity and telemetry join on the Alfred publisher MAC. To avoid making a
cached record look alive forever, the registry refreshes a peer's observation
age only when its telemetry payload changes. Local boot time measures that
age even before clocks synchronize. After 300 seconds without a change the
registry marks it stale and removes its address claim. The dashboard's
short HTTP cache sits on top of this longer publication/freshness process.
Refreshing the browser cannot force a peer to publish new measurements.
See [registry freshness](../../../docs/node-tools-internals.md#data-management).

### ATAK controller handoff

The local panel reads `/run/manet-atak/status.json` and removes expired phone
leases using monotonic time and the current boot ID. `POST /api/atak/controller`
requires a local DHCP-pool source, JSON, and a same-origin Origin/Referer when
provided. No admin cookie is needed. A bounded atomic `controller.json` producer
file carries the selected UID, request ID, session, boot, and BOOTTIME timestamp.
The existing ATAK event cycle rechecks presence/path and the five-second envelope
before persisting the choice. HTTP 202 reports a queued request. The next status
snapshot shows the actual controller. Normal status refresh/caching remains in
place, with no new polling loop.

### Freshness, load, and sessions

Status collections share a five-second cache, with two seconds for voice and configuration. At most eight HTTP connections and two status collections run concurrently. A busy server can return 503 with a retry delay. Background tabs stop polling. These bounds protect radio work from dashboard load.

`manet_recovery_status.py` combines local ACS, last-channel-change, and time with the local registry. Observations older than 45 seconds are not treated as current recovery evidence. Display failures must not stop control or recovery.

The ACS daemon atomically publishes current channels, members, and reachability
in every phase. Failed reads retain the last known display values within the
running daemon. Each tick clears membership freshness until a validated view
replaces it, so retained members cannot trigger the manager's RF scan gate.

`manet_web_sessions.py` keeps token digests and monotonic 48-hour login deadlines in memory. Sessions are per node. Local EUD HTML on `manet.local` redirects to the internal EUD IP before login. APIs and non-EUD clients retain their origin. Tokens are not transferred between nodes. Tests or tooling that restart the server must sign in again.

Concurrent viewers share fixed cache keys, so opening more tabs does not
create an independent radio-query workload for every request. Management
writes are serialized and invalidate cached observations when they finish.
Authentication is checked before cached management data is served. A 503
therefore can mean that the observation budget is busy, not that the mesh
has lost all peers.

A session uses a random token whose digest and absolute deadline stay in
the web process. Monotonic timing prevents an NTP/GPS correction from
extending the login. Restarting the process loses the session store, while
an observed admin-password change invalidates existing sessions. This is
separate from persistent replay protection for commands sent between radios.

### Measurements and evidence

Measurements run `iperf3` or `ping` against the selected peer. They do not use the encrypted configuration transaction path. Record endpoints, direction, selected route, radio settings, and physical conditions when interpreting results. A dashboard estimate cannot establish the actual packet path or end-to-end throughput.

- [Web routes, limits, and management reference](../../../MANET/node_tools/README.md#web-interface)
- [Web implementation and recovery display internals](../../../docs/node-tools-internals.md#web-interface)
- [Status server](../../../MANET/node_tools/mesh-status.py)
- [Management implementation](../../../MANET/node_tools/manet_manage.py)
