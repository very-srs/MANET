# OpenTAKServer on one MANET radio

Bundle `1.8.4-p5` uses the upstream OpenTAKServer 1.8.4 wheel and seven local
patches. The build verifies the wheel hash and applies each patch with zero
fuzz.

1. ATAK clients connect with a certificate their radio issued. OTS accepts it
   for TLS CoT, Marti and plugin downloads when it chains to the mesh root
   through a trusted radio issuer. On first contact, OTS creates an ordinary
   user from the certificate's name. A certificate never signs in as an
   administrator.
2. Icon sets from a file in the image instead of a download on first start,
   and an administrator password read from a file at every start.
3. Settings for the key and certificate that sign OTS tokens and authenticate
   outgoing federation. MANET points them at an identity owned by the service,
   described under [Copies and moving the service](#copies-and-moving-the-service).
4. A federation connection that ends reconnects after its reconnect interval,
   up to its retry limit, or always with unlimited retries. Upstream pull
   request 481.
5. One federation event stream opens at connect, after the server reports
   SERVING. TAK Server registers a federate only on that stream. Upstream
   pull request 480.
6. A federate's groups and their manual mappings survive the peer sending its
   group list again, as it does after every reconnect. Upstream pull
   request 482.
7. The CoT listener looks up certificates for newly learned radio issuers
   from a read-only OpenSSL certificate directory during TLS handshakes.

Patches 4 to 6 are pending upstream. Drop each one when an OTS release
includes it.

## Where radios get it

Every MANET release carries this deployment as `manet-ots-arm64.tar`. Radios
flashed for a mesh with OpenTAKServer download it at first boot, and an offline
flash puts it on the card. Any other radio that was flashed with a mesh profile
can [install it later](#install-it-later). The rest of this section is for building the bundle
yourself.

On a connected Linux Docker host with ARM64 support, run from the checkout:

```sh
bash MANET/share/manet/ots/build-bundle.sh /tmp/manet-ots-arm64
```

An amd64 builder needs registered ARM64 emulation or a native ARM64 builder.
The script collects the Debian Trixie packages for Docker Engine and Compose,
builds the patched OTS image with its icon sets, builds the proxy image with
the OTS web UI 1.8.2 release, pulls the pinned ARM64-capable PostGIS and
RabbitMQ images, and writes a verified local repository and image archive.
The image versions and digests are in the builder and the Dockerfile. The
installer checks the digest printed for `SHA256SUMS` before accepting its
content checksums.

To flash radios with your own bundle, set `MANET_OTS_BUNDLE` to the output
directory and start the flasher with `--offline`. The flasher adds a FAT32
partition labelled `MANET_OTS` at the end of each card. A radio accepts only
the bundle it was flashed for and the one of its installed MANET release.
First boot grows the root filesystem up to that partition, installs OTS from
it, deletes it, and grows the root filesystem to the end of the card. Cards
need 16 GB or more. See
[OpenTAKServer on the card](../../../../docs/provisioning-internals.md#opentakserver-on-the-card).

## Provision and start

Answer **Run OpenTAKServer on this mesh?** when creating the mesh profile.
Every radio
flashed with that profile installs OTS. Whatever the answer, the flasher issues
each radio its own server-authentication certificate and private key for
`tak.mesh.local`, so it can run OTS later.
Radios from an earlier test provisioned with a different TAK hostname need
new server credentials for `tak.mesh.local`.

A radio flashed online downloads the bundle at first boot. To save the
download, copy the unpacked release file to the root of a FAT32 or ext4 USB
drive labelled `MANET_OTS` and connect it before first boot. Connect only
one: with two or more, the install stops. A card flashed offline with the
bundle on it uses its own copy, even with a drive connected. The installer
verifies the bundle, installs Docker from its local Debian
repository, and loads the images. Keep at least 3 GiB free on each radio for
the initial deployment. First boot leaves the OTS service stopped.

Connect directly to the radio you want to use as the host. Sign in to its web
admin page and open **Node Config → OpenTAKServer on this radio**. Select
**Start on this radio** and wait for **Running**. The host claims the fourth
usable IPv4 address in the mesh and announces it with gratuitous ARP. Radios
publish `tak.mesh.local` at this address to attached devices through DNS and mDNS.
Every radio's panel names the active host from the local registry. Other
radios disable **Start on this radio** while they see that announcement.
On the active host, **Copies of this service** ranks known radios by their
selected BATMAN V route estimates. Green starts at 60 Mbit/s, yellow at 30,
and red covers lower rates. Stale peers and unknown estimates stay visible
at the end of the list. The estimate is a planning aid. Select a radio and
choose **Check selected radio** to ask whether it can hold a copy, then
**Copy service here**. To move the service, choose **Move service here** on a
current copy. See [Copies and moving the service](#copies-and-moving-the-service).
For separate local instances, stop the current host before starting another.
The selected radio
starts OTS again after reboot until you stop it in the admin page. A radio
started this way has its own database. Copies follow the host's database.
Stop OpenTAKServer before changing the mesh IPv4 range, then start it again
after the radios have taken their new addresses.

To inspect the service and its logs:

```sh
sudo systemctl status manet-ots.service
sudo journalctl -u manet-ots.service -b
```

An existing `/etc/docker/daemon.json` stays as it is when it turns off
Docker's `iptables`, `ip6tables`, `ip-forward` and `ip-masq`. Otherwise the
installer names the settings to add and stops.

## Install it later

A radio flashed without OTS, or one whose download failed at first boot, gets
it from its own admin page. Connect the radio to the internet, open
**Node Config → OpenTAKServer on this radio** and select **Install
OpenTAKServer**. The panel shows the current step, and the reason if the
installation fails. The service stays stopped until you select
**Start on this radio**. The same over SSH:

```sh
sudo /usr/local/share/manet/ots/install.sh
```

The installer reads the installed MANET version, looks up that release on
GitHub and takes its bundle. It checks the download against the release
manifest. A `MANET_OTS` partition or drive comes first when one is connected,
and an absolute path to an unpacked bundle works too. Either must hold the
bundle of the installed MANET release or the one the radio was flashed for.
A repeated run keeps the database and OTS credentials.

The radio needs the certificates that come with flashing. Only the flashing
computer holds the mesh's root key, so they cannot be added over the network.
A radio without them says so in the panel, before any download. Flash it again
to add them. This concerns radios flashed with MANET 0.588 or older, and
radios flashed with 0.589 or 0.590 for a mesh without OpenTAKServer.

## Update

A MANET update does not touch the OTS version a radio runs. When the new
release carries a newer one, the panel names it and shows **Update
OpenTAKServer**. The radio downloads and checks the new version while the
server keeps running. It then stops OTS, switches to the new version and
starts it again, which takes a few minutes. The database and files stay in
place. If the switch fails, the old version starts again. There is no way back
to an older version once the new one has started.

With **Always Update OpenTAKServer** checked, the radio does this on its own
after every MANET update that brings a newer OTS version. The setting belongs
to that radio.

A radio that holds a copy updates the same way, and the copy goes on from
where it stopped. Copies keep streaming between two OTS versions. A move needs
the same version on both radios, so update both first. New copies need it too.

The files of the installed version are in `/var/lib/manet-ots/package`, a link
the installer switches in one step. The services run from there. The files a
MANET release ships are in `/usr/local/share/manet/ots`.
`manet_ots_package.py` manages both. Fixes to the shipped files that keep the
same OTS version take effect when the service next starts.

## Service and trust boundaries

The containers share one network namespace on a Docker bridge, and every OTS
listener inside it binds to loopback. The host exposes TCP 8089 for CoT and
8443 for Marti, plugin downloads and the web UI. It binds both sockets to
`br0` and relays through private Unix sockets. PostgreSQL, RabbitMQ and the OTS application listener
stay inside the namespace. Docker leaves the radio's firewall and forwarding
alone. MANET's firewall forwards and masquerades container bridges toward
`br0` and a gateway's uplink, which gives OTS outbound access for federation. PostgreSQL also has a private Unix socket
for the replication relay described below. PostgreSQL trusts every connection
inside the namespace, so the relay's certificate pins are what admit a copy. The broker entry point maps its actual
container hostname to loopback to preserve fast local AMQP startup. The
stack leaves OTS's optional MediaMTX and Mumble integrations disabled. TAK
clients can use the existing MANET video and voice services independently.

The server certificate for `tak.mesh.local` is valid for 825 days from the day
the radio was flashed. Flash the radio again before it ends.

Each radio issues ATAK client certificates with its own radio certificate.
An OTS host adds its own issuer on startup. It uses Alfred identity
fingerprints to find missing issuers and fetches their public certificates
from active mesh radios over a signed hello on TCP 8190. This lets CoT, Marti
and the plugin repository verify phones that present only their client
certificate. A phone may need to retry connecting while the host learns its
radio's certificate.
The learned certificates live in the service's
`app/phone-trust` tree and move with it. The CoT listener looks up new
issuers in its OpenSSL hash directory without a restart. Removing an issuer
or replacing a cached certificate under the same radio ID requires a stream
restart to clear OpenSSL's cache. nginx
reads a separate root-plus-issuers bundle and reloads gracefully when the
bundle changes.

A verified radio wipe order revokes the selected issuer fingerprint. The
host removes that issuer from both trust files, reloads nginx, and restarts
the CoT stream to clear cached certificate issuers. The revocation list
`app/phone-trust/revoked.json` moves with service copies. On promotion, the
receiving radio merges its local revocations before starting OTS. Clients
must have a leaf signed by an issuer in the current bundle, including clients
that present the full certificate chain. The `manet-ots:1.8.4-p4` image and
later versions enforce this check. Phones previously set up by the revoked radio
need a new ATAK package from a different radio.

OTS accepts certificates the radios issued for EUDs, which carry the `MANET EUD`
organizational unit, and creates an ordinary OTS user from the certificate's
name on first contact. It refuses a user with the administrator role, so the
OTS administrator still needs the admin password. Deactivate that user in the OTS web UI to cut a device
off. OTS serves no enrollment port. Automatic OTS host election and unplanned
failover remain separate work.

## Web UI and federation

The proxy serves the OTS web UI at `https://tak.mesh.local:8443/` from the
active host. A browser needs no client certificate for the UI or its admin
API. It trusts the page once the device has the mesh root, which every radio
offers as **Download mesh certificate** on its status page.
Sign in as `administrator` with the mesh admin password. Before each start,
`manet-ots.service` writes it to `/run/manet-ots/admin-password` and OTS sets
the account to it.

Starting with bundle `1.8.4-p5`, ATAK can download plugins from
`https://tak.mesh.local:8443/update`. The proxy serves the same files under
`/api/packages/`. Both paths require the same mesh client certificate as
Marti. The web UI uses the administrator's session to list and manage plugins
at `/api/packages` without the trailing slash.

To federate with another TAK server, use **Federation** in the web UI:

1. Upload the other server's CA certificate.
2. Add a federate for it. Its common name must match the name on the other
   server's certificate, which OTS checks when it connects.
3. Turn on automatic group mapping for the federate.
4. Add a connection to its address, port 9001 and protocol version 2, and
   choose the groups it shares.
5. Give the other administrator the mesh root, `/etc/manet/tak-pki/root.pem`,
   for their federation truststore. They then grant the new federate its
   groups and turn on federated group mapping for it. OTS delivers an
   incoming event only when it carries a group shared on both sides.

The OTS federation certificate download serves the mesh root.

OTS 1.8.4 only makes outgoing federation connections, so the radio opens no
federation port. The other server must be reachable from the mesh, usually
through a gateway radio's uplink. OTS presents the service identity, so a move
keeps the link without changes on the other server.

## Check a radio for a copy

Every radio with a radio certificate serves the signed hello on TCP 8190
through `manet-ots-peer.socket`. Standard radio setup and tools updates
enable it. Each connection runs `manet_ots_replica.py serve` once and exits.
The host closes the connection after a certificate fetch. Radios with OTS
installed also support copy and preflight requests. For those requests both
radios prove the radio certificate from their flash profile and the admin
password must match on both. The admin panel runs the copy check. To run it
by hand from the active host:

```sh
sudo python3 /usr/local/bin/manet_ots_replica.py check 10.30.0.12 --mac 02:00:00:00:00:12
```

The command prints each result and exits 0 when the radio is ready, 2 when it
is not, and 1 when the check could not run. The other radio reports:

- whether OTS is installed and stopped, with no TAK address claimed
- whether its packaged images, `compose.yml` and bundle digest match
- whether it is set up for the same OTS name with a valid server certificate
- its free space against the host's database and files plus 1 GiB
- whether it holds separate OTS data: another PostgreSQL cluster, uploads,
  or settings saved in `config.yml`
- whether an earlier copy of this service can be replaced. It must have been
  stopped cleanly, and the furthest point it replayed must fall within the
  host's timeline history. A former host that was stopped before its copy was
  promoted passes. One that kept writing afterward does not.
- whether it keeps a copy for another OTS host. A copy of the same service
  can follow the radio that took over from its host.
- its MANET version, which only warns when it differs

To see why another radio refused a request:

```sh
sudo journalctl -u 'manet-ots-peer@*' -b
```

## Copies and moving the service

A copy is a radio that keeps the OTS service's database and files ready to
take over. From the active host's admin page, check a radio, then choose
**Copy service here**. Several radios can hold copies at once. Each copy runs
only its PostgreSQL standby until it is moved to or removed.

The host makes a replication slot for the copy and sends it the host address
and the fingerprint of the host's OTS server certificate over TCP 8190. The
copy issues itself a replication client certificate from its radio
certificate and returns that fingerprint. Both ends accept only these pinned
certificates on TCP 8191. The copy runs `pg_basebackup` through its relay,
fetches the host's `app` tree, then keeps streaming in standby.
A seed cut by a power loss starts again at boot. The file stream carries a
digest, so a cut transfer is rejected.
A copy that falls more than 1 GiB of WAL behind loses its slot and shows
**Copy fell too far behind**. Stop copying and copy it again. Stopping a
copy ends its open connections to the host within a few seconds.

The panel follows each copy from the host's PostgreSQL statistics. A copy
shows its progress while copying, then **Streaming live updates** with a
marker while the host sends it changes over the mesh. A copy within 64 KiB
of the host shows **Current copy** with a green radio button.

During the initial copy each radio with an MT7916 raises its thermal duty
trigger to the stock firmware values (120 C trigger, 100 C restore). It
restores its earlier values when the copy finishes, if it fails, and at the
latest when a timer for the expected copy time expires. Streaming afterward
uses the normal thresholds.

**Move service here** on a current copy runs these steps from the host:

1. The host stops OTS application containers and releases `tak.mesh.local`.
   PostgreSQL and the relay keep serving the copy.
2. The copy fetches the final `app` tree and checks it against the host's
   digest.
3. The host shuts PostgreSQL down cleanly and reads the final checkpoint.
4. The host writes `fenced.json` and disables OTS, so it stays stopped after a
   reboot.
5. The copy promotes once it has replayed past the final checkpoint, starts
   OTS and claims `tak.mesh.local`. It records that it is promoting before it
   asks PostgreSQL. After a power loss it checks what PostgreSQL did and
   either finishes or drops the request, and reports a failure only once the
   database is certainly still a standby.

A failure before step 4 restarts OTS on the host. If the copy answers that it
could not promote, the host resumes too. If the copy's answer is lost, the
host stays stopped and shows **Ask the new host again**, which sends the
request again and waits for the copy's answer. If the moving radio
loses power before step 4, OTS restarts at boot and the panel offers
**Resume OTS here**. To move the service back later, copy it to the former
host from the new host. The former host passes the check as an earlier copy.
Other copies of the old host stop receiving changes after a move. Check and
copy them again from the new host. Their data counts as an earlier copy, so
they reseed without losing anything the new host holds.

The service carries its own signing identity in `app/service-identity`. The
first host issues it from its radio certificate. OTS signs API, mission and
federation tokens with it and presents it to federation peers, so tokens and
an established federation keep working after a move. Each radio keeps its own
ATAK-facing server certificate. Patch 0003 adds the OTS settings for this
identity, so radios need an OTS bundle built with it.

The same steps are available on the command line of the active host:

```sh
sudo python3 /usr/local/bin/manet_ots_replica.py copy 10.30.0.12 --mac 02:00:00:00:00:12
sudo python3 /usr/local/bin/manet_ots_replica.py copies
sudo python3 /usr/local/bin/manet_ots_replica.py promote-copy RADIO_ID
sudo python3 /usr/local/bin/manet_ots_replica.py uncopy RADIO_ID
```

On a copy, `journalctl -u manet-ots-seed -u manet-ots-copy -u manet-ots-upstream -b`
shows the initial copy and the standby. `/var/lib/manet-ots/replica.json`
records the host it follows. The host lists its copies in
`/var/lib/manet-ots/replicas.json`.

## Verify standby files on the bench

`state-manifest.py` checks the file portion of a planned handover. With writes
quiesced on the source and the candidate, capture the active copy's file
inventory and note the printed SHA-256:

```sh
sudo python3 /usr/local/share/manet/ots/state-manifest.py capture /var/tmp/ots-files.json
```

On the bench candidate, use the captured manifest and the expected SHA-256
from the source radio. This command checks the candidate's already staged
files and reports missing, changed, or extra files:

```sh
sudo python3 /usr/local/share/manet/ots/state-manifest.py verify /var/tmp/ots-files.json --sha256 EXPECTED_SHA256
```

The inventory hashes regular files under OTS `app/`, excluding `app/logs`.
It includes settings saved by OTS and uploaded files. The manifest contains paths and hashes. Do not
publish it, as paths may contain sensitive names. Keep `config.yml`
in protected storage because it contains secrets. The bench tool checks file
contents only. File transfer, PostgreSQL replay, credential readiness, and
service promotion require their own steps. A passing file check is one input to
the planned handover checkpoint.
