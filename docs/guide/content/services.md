# Shared services

## Marine

![Crayon drawing of three connected radios, with video, speech, and folder symbols above one and an arrow showing the job moving.](../assets/services-crayon.png)

### One radio takes a job

A radio can run little jobs, like a shared video stream or chats with the boys. If all the radios
choose another radio for this job, that radio takes over and the job continues.

You may need to reconnect when the job moves or you move too far away from your friends.

The TAK server can keep a spare copy on another radio. Your team can move the server to that radio.

Watch the admin page while your radio starts or stops the TAK server. It shows how long you have been waiting.

No TAK server on your radio yet? Give the radio internet and ask for it on the admin page. The radio fetches it by itself.

When a radio has internet, the TAK server can share with another team's TAK server. It keeps sharing after a move.

If your team has set up ATAK, connect to your own radio to get the setup file.
The TAK server also has a web page. Your radio gives you a certificate file so your browser trusts that page.
The TAK server learns to recognize your radio on its own.
It can also hand out ATAK plugins, so your phone gets them without internet.

## User

### What is available

| Service | What it does | What you provide |
|---|---|---|
| MediaMTX | Hosts media streams on an elected radio. | A compatible stream source and viewing application, with their stream settings. |
| Mumble | Hosts a Mumble voice server on an elected radio. | A Mumble client and the relevant account/channel settings. |
| Syncthing | Synchronizes configured files between peers, including the shared Mumble database. | Any additional folder configuration beyond the project defaults. |
| Time service | Shares one clock across the mesh. | GPS or internet when present, otherwise the best mesh clock; see [time](time.md). |

The [physical PTT voice system](voice.md) is a separate service from Mumble.
Installing a Mumble client is not required to use the radio's headset/PTT.
Likewise, a MediaMTX server does not create a camera feed on its own.

### Set up an ATAK connection

If your mesh runs OpenTAKServer, connect your phone
directly to your radio by Ethernet or its EUD Wi-Fi. Open `http://manet.local/`
in the phone's browser. Enter your callsign in **ATAK Callsign** and choose
**Generate ATAK package**. Callsigns use up to 24 letters, digits, dots, dashes,
and underscores, and cannot be `administrator`. Open the downloaded ZIP with
ATAK, or import it from ATAK's Import Manager. ATAK then connects to the mesh's
OpenTAKServer under that callsign, whichever radio hosts it.

Make a separate package for each phone. Several people can take packages from
one radio, such as a vehicle's, and its Radio Device Name stays the same. The ZIP holds the key that identifies
the phone to the server, so delete it once ATAK has imported it. ATAK may
need to retry its first connection while the server learns your radio's
certificate. The server
knows each phone by its callsign, so phones given the same callsign share one
user. To cut a phone off, deactivate the user with its callsign in the
OpenTAKServer web page.

### Get ATAK plugins from OpenTAKServer

OpenTAKServer can give plugins to every phone on the mesh, without internet.
The server needs version 1.8.4-p5 or newer. If the admin page of its radio shows
**Update OpenTAKServer**, [update it first](#install-or-update-opentakserver).

Sign in to its [web page](#use-the-opentakserver-web-page), open **Plugin
Updates**, and choose **Upload Plugin**. Give the APK and the ATAK version it
was built for. To upload a file with the same name again, delete the old plugin
from the list first.

The ATAK package from your radio sets up the phone. In ATAK, open **TAK Package
Mgmt** from **Plugins**, choose **Sync Now** in the menu, and confirm with
**OK**. The server's plugins for your ATAK version appear in the list.

If your phone got its ATAK package from an older MANET version, you can keep
it. Open **Settings** in the menu of **TAK Package Mgmt**, turn on **Update Server**,
choose **Quick Configure Update Server URL from a TAK Server**, and select the
MANET TAK server. If ATAK asks for a user name and password, the
server did not accept the phone's certificate. Cancel, and check that ATAK is
connected to the server.

Turn on **Auto Sync** in the same settings if ATAK should look for new
plugins each time it starts.

### Choose the OpenTAKServer host

If OpenTAKServer is on the radio already, sign in to the
chosen radio's web admin page. In **Node Config**, select **Start on this
radio** under **OpenTAKServer on this radio**. The panel shows the host
announced on the mesh, including on radios without a local OTS installation.
Other radios disable **Start on this radio** while they see the active host.

While you wait for a start or stop, the panel shows how much time has passed.
The first start takes about three minutes. As the server starts, you can see
which parts are ready and which are still waiting. If it fails to start, the
panel shows any known parts that were not ready and gives you a command to
check the radio's log.

On the active host, **Copies of this service** lists known radios by the
BATMAN V path estimate in Mbit/s. Unknown paths appear last. The panel warns
when a slower path may lengthen the copy. Select a radio and choose **Check
selected radio**. The active host asks that radio over the mesh, and the row
shows **Ready for a copy** or **Not ready**. The list under it gives each
result, such as a different OTS package, too little free space, or OTS data of
its own that a copy would replace. A check changes nothing on either radio.

On a ready radio, choose **Copy service here**. The row shows the copy's
progress, then **Streaming live updates** with a blinking marker while the
host sends it each change over the mesh. A copy that has caught up shows
**Current copy** with a green radio button. You can keep copies on several
radios. **Stop copying** ends a copy.

To move the service, select a current copy and choose **Move service here**. The
host stops serving, hands its last changes and files to the copy, and stays
stopped. The copy starts OTS and takes over `tak.mesh.local`. TAK clients
reconnect to the same name with their existing certificates. A move takes a
little over a minute. To move it back later, copy the service to the old host
from the new one, then move it there.

If the move cannot finish, the panel says why. **Resume OTS here** or **Ask
the new host again** appears when it needs your choice. Radios with a copy
and the former host show that role in this panel and cannot be started on
their own.

### Install or update OpenTAKServer

A radio that was flashed without OpenTAKServer can get it later. Connect the
radio to the internet, open **Node Config** in its web admin page, and select
**Install OpenTAKServer** under **OpenTAKServer on this radio**. The download is
about 540 MB, and the radio needs 4 GB of free space. The panel shows each step.
You can leave the page while the radio works. When it is done, select **Start on
this radio**.

If the panel says the radio has no certificates for OpenTAKServer, flash the
radio again. Only the flashing computer can make them. Radios flashed with
MANET 0.588 or older have none.

Updating MANET keeps the OpenTAKServer version your radio has. When there is a
newer one, the panel shows **Update OpenTAKServer**. The server keeps running
during the download, then stops for a few minutes. Your users and data stay. To
have a radio do this on its own with every MANET update, check **Always Update
OpenTAKServer** on that radio. Leave it off if you want to choose the time.

Copies keep working while the radios have different versions. Update both radios
before you move the server.

### Use the OpenTAKServer web page

OpenTAKServer has its own web page at `https://tak.mesh.local:8443/`, served
by whichever radio runs it. If your browser opens `tak.mesh.local:8443` with
HTTP, the server redirects you to HTTPS. Sign in as `administrator` with the
mesh admin password. ATAK keeps using the same address with its own
certificate.

The browser warns about this page until your device trusts the mesh. To stop
the warning, open `http://manet.local/` and choose **Download mesh
certificate**. **How to install it** below the button has the steps for
Android, iPhone, Windows, Mac, and Linux. You do this once on each device, and
it keeps working when the service moves to another radio. The same button is in **Node Config**, under
**OpenTAKServer on this radio**. Install the certificate only for a mesh
whose owner you trust.

To share with another TAK server, open **Federation** on that page. Upload the
other server's CA certificate, add it as a federate with the name on its server
certificate and automatic group mapping, and add a connection to its address on
port 9001 with the groups to share. Give its administrator the file from
**Download mesh certificate** to trust. They grant your server the same groups
and turn on federated group mapping. The other server must be reachable from the
mesh, usually through a radio with internet. If the link drops, OpenTAKServer
tries again after the connection's reconnect interval. Turn on unlimited retries
to keep it trying. A move keeps the link, because the new host presents the same
identity.

### Find the current host and address

Expand nodes on the [dashboard](dashboard.md) to see which services they
advertise. MediaMTX and Mumble use reserved service addresses, so clients
can keep the same destination when another radio takes over. The host
radio's own mesh address and the shared service address have different jobs.

With the example mesh range `10.30.0.0/24`, MediaMTX uses `10.30.0.2` and
Mumble uses `10.30.0.3`. OpenTAKServer uses the fourth usable address
(`10.30.0.4` in this example). Each radio publishes `tak.mesh.local` to its
attached devices through DNS and mDNS. Use addresses derived from your
configured range. A MediaMTX RTSP client also needs the stream's path.

### What happens when radios move or leave

Radios compare their reported mesh connections to choose a host. The current
host gets a preference so small fluctuations do not constantly move a
service. A shutting-down or unheard node is excluded. When the host changes,
the old host keeps the service running until the new one has it up, so the
gap is short.

Enable each service on every radio. A radio with the service turned off can
still be chosen as host, and then the current host keeps serving and waits for
it indefinitely. The flasher's MediaMTX default is off, so this is easy to hit.

If the mesh splits, each disconnected group may run its own host. When the
groups meet again, they settle on a winner. A stable service address helps
applications reconnect, but it does not transfer a live video or voice
session without interruption.

Mumble's saved accounts and channels are copied through the shared folder
when hosts change. Changes made in the last few seconds before a hand-over
can land in the old host's retired copy instead of on the new host. A sudden
power loss or unsynchronized partition can still leave the newest changes
unavailable. Keep a separate backup of
important configuration. Syncthing is a file synchronization mechanism.
Deletions and unwanted changes can synchronize too. Radios synchronize with each
other over the mesh or a shared local network, never through Syncthing's public
servers, even when they have internet.

## Developer

### ATAK connection packages

The status page's `POST /api/atak/package` builds the package on the radio the
phone is attached to. The same DHCP-pool and same-origin JSON checks apply as
for the other password-free writes. `manet_tak_package.py` creates an RSA 2048
key and a client certificate named by the callsign, with organizational unit
`MANET EUD`. The radio's intermediate signs it, and it takes the intermediate's
validity period, so a radio whose clock is not yet set still issues usable
certificates. The Mission Package holds the key, the certificate, and the
intermediate in a legacy PKCS #12 file that Android reads. It also holds the
mesh root as the truststore, a `cot_streams` entry for
`tak.mesh.local:8089:ssl`, and `locationCallsign`. The radio keeps no record of
the package.

TLS checks the chain to the mesh root. For phones that send only their client
certificate, the active OTS host learns the radio issuer from the mesh. It
looks for missing fingerprints in Alfred type 67 and fetches issuers from
active radios inside the configured mesh subnet. A signed hello on TCP 8190
proves each radio's certificate. CoT looks up learned issuers in the OpenSSL
hash directory and nginx reloads its verification bundle for Marti. The
trust files move with the service.

MANET's OTS patch 0001 then
accepts only a client certificate with the `MANET EUD` unit, so the radios'
replication and service certificates cannot sign in as users. It finds or
creates an ordinary OTS user named by the certificate. It refuses a user with
the administrator role, which keeps the OTS administrator behind the admin
password, and the radio refuses the callsign `administrator`. A deactivated
user is refused at the phone's next connection. Certificates are not revoked.
[Status page routes](../../../MANET/node_tools/README.md#web-interface)

### Ranking and stable ownership

MediaMTX and Mumble use the same deterministic election helper. Candidates
must have a valid MAC, finite nonnegative `MEAN_THROUGHPUT_MBPS`, a state
other than SHUTTING_DOWN/STALE, and an observation no more than 300 seconds
old in the receiver's boot-clock domain. Invalid or future observation
times fail eligibility. An unreadable registry is distinct from an empty
eligible set.

The metric is the mean of the best BATMAN throughput path per originator,
so two interfaces to one originator do not create two samples. Among eligible
advertised incumbents, the greatest raw metric wins incumbent status, with
lowest MAC breaking ties. That one incumbent receives a 10 Mbit/s scoring
bonus. The greatest resulting score wins, again with lowest MAC on ties.
For example, a host with metric 20 scores 30. A challenger at 29 does not
displace it. A challenger at 31 does.

Elections wait for address allocation and run at most once per fifteen
seconds of boot uptime. A settled pass is answered by the resident runtime
without starting any process. Each service serializes local transitions. This
prevents overlapping local starts/stops, but cannot impose global mutual
exclusion across disconnected partitions. Rejoining and fresh registry
exchange cause losing hosts to release ownership.

A host that loses the ranking keeps serving until the winner has claimed both
addresses. It releases on the winner's IPv4 ARP, its IPv6 neighbor
advertisement, a reply to its own probe, or the winner's fresh serving flag in
the registry. Each wait is bounded to 12 seconds per pass. On this mesh the
ARP normally never arrives, because BATMAN's distributed ARP table absorbs it,
so the IPv6 advertisement usually ends the overlap in well under a second.

Every radio must have the service enabled. A radio with `mtx=n` or `mumble=n`
can still win the ranking. The current host then keeps serving and waits
indefinitely, with one log line saying so.

### Virtual addresses and application lifecycle

MediaMTX claims the first usable IPv4 host plus one, and Mumble plus two:
`.2` and `.3` in the example `/24`. These lie in the range reserved ahead
of ordinary node allocations. IPv6 helpers derive stable service `/128`
addresses using the normalized mesh ULA prefix and service-specific suffix
logic. The winner starts the service first, checks that the unit is active
and its listeners are up, and only then claims both addresses and announces
them. If the start fails, it stops the unit and retries at the next pass, and
the old host keeps the service. On a CIDR change the old IPv4 service
addresses are retired. IPv6 service addresses do not depend on the CIDR.

MediaMTX listens on all addresses (RTSP 8554, WebRTC 8889) and Mumble on
64738 TCP and UDP. IPv6 clients work, and the listener already exists before
the service address moves. Client stream paths and publisher behavior belong
to the application's configuration.
Moving the listener address does not move a TCP socket, encoder, or pending
media buffer. Documentation and applications must handle reconnection.

### OpenTAKServer copies and moves

The active OTS host checks another radio through TCP 8190 on that radio's mesh
address. Radios with OTS installed listen there through a socket unit bound to
`br0`, and each connection starts one short-lived process. Both radios sign
statements with the radio certificate issued when they were flashed, and each
statement covers a nonce from both sides. The shared admin password encrypts the
request and the reply. The registry entry only locates the radio: the check
fails unless the radio at that address proves the selected bridge MAC. The
destination compares its own OTS package, server certificate, free space,
PostgreSQL cluster, and files with the host's description. It refuses a copy
over a separate OTS database or uploads. A cluster with the host's system
identifier counts as an earlier copy only when it was stopped cleanly and its
last checkpoint lies within the host's timeline history. A former host that kept
writing after its copy was promoted fails this check.

A copy runs a PostgreSQL standby that streams through a relay on TCP 8191. Each
end accepts only the other's certificate fingerprint, exchanged over the
authenticated request. The host reads each copy's progress and delay from its
own replication statistics. During a move the host stops OTS, waits for the copy
to hold the final files, shuts PostgreSQL down cleanly, and writes a fence
before it asks the copy to promote. The copy promotes only after it has replayed
the host's last checkpoint. Tokens and federation use a signing identity that
belongs to the service and moves with its files. [OTS deployment
guide](../../../MANET/share/manet/ots/README.md#copies-and-moving-the-service)

### OpenTAKServer installation and versions

Each MANET release carries one OTS bundle with the container images. A radio
installs the bundle of the MANET version it runs, checked against the release
manifest. A MANET update replaces the shipped Compose files but not the images,
so `manet_ots_package.py` keeps the files of the installed OTS version in
`/var/lib/manet-ots/package`, and the services run from there. An update loads
the new images first, stops OTS, replaces that directory in one rename and
starts OTS again. If a step before the rename fails, the old version starts
again.

The flasher issues every radio a server certificate for `tak.mesh.local`,
because only the flashing computer holds the mesh's root key. A radio cannot
sign one for itself: its own certificate may only sign client certificates.
Without the server certificate, the installer stops before the download.

A move is refused when the two radios have different bundles. A newer OTS
version can change the database so that an older one cannot read it.
[Installation and update mechanism](../../node-tools-internals.md#opentakserver-installation-and-updates)

### OpenTAKServer network and web page

When you open **Node Config**, the OTS panel checks the radio every five
seconds. It uses the radio's elapsed time for starts and stops, then counts up
in your browser between checks. During a start, it reads container readiness
for each check. [Start and stop progress](../../node-tools-internals.md#opentakserver-start-and-stop-progress)

The OTS containers share one network namespace on a Docker bridge. Every OTS
listener binds to loopback inside it, and host sockets on `br0` relay ATAK's
8089 and 8443. The bridge gives OTS outbound access through the container NAT
that every radio installs: to the mesh, and through a gateway radio's uplink
to the internet. Docker leaves the radio's firewall and forwarding alone.

The proxy on 8443 serves the OTS web UI and its API to browsers. It redirects
plain HTTP on that port to HTTPS at the same address and path. Marti
requests and plugin downloads need a verified mesh client certificate. Plugins
are below `/api/packages/`, and the proxy serves the same files below
`/update/`, the path ATAK uses for a TAK Server. OTS checks the certificate for
both as it does for Marti, so a deactivated user gets no plugins. OTS sets its
`administrator` account to the mesh admin password each time it starts.
The federation API requires that administrator.
Each federation connection runs in its own process, which OTS 1.8.4 lets exit
for good when its peer is unreachable. MANET's patch restarts it after the
connection's reconnect interval, within its retry settings, until an
administrator disables or deletes it. Another patch opens one event stream at
connect, which TAK Server needs to register OTS as a federate. A third keeps
an administrator's group mappings when the other server sends its groups
again. The image
carries OTS's icon sets, which OTS otherwise downloads on first start, so an
offline mesh has them too. [OTS deployment guide](../../../MANET/share/manet/ots/README.md#web-ui-and-federation)

### Mumble state transfer and Syncthing

Before Mumble starts, its winner copies the database from the shared
Syncthing folder. The serving host exports its database whenever it changes,
at the 15-second election cadence. A host that loses stops Mumble after the
winner claims, then saves its final copy under `retired/<owner>/` in the
shared folder instead of over the shared file. The newest three copies per
owner are kept, none older than 30 days. Integrity checks and backups guard
those local transfers. Syncthing peer management discovers
device IDs through the registry, adds peers to the configured share, and
restarts only when its configuration changes. At each start it also turns off
Syncthing's global discovery, relays, NAT mapping, reports, and update checks,
which leaves local discovery as the only way peers find each other.

Database synchronization and host election are different consistency
mechanisms. A shared filename is not a transactional multi-writer database.
Changes made in the last export interval before a hand-over are not on the new
host, but they are in the old host's retired copy and can be restored by hand.
An abrupt loss can prevent the departing host's final copy. Concurrent
partition hosts can diverge. The implementation does not guarantee lossless
application state or continuous sessions across that case.

Time servers use their own source qualification and client selection, not
this MediaMTX/Mumble scoring helper. See [time ownership](time.md) and the
[service-election reference](../../../docs/node-tools-internals.md#service-elections).
