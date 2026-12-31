# Provisioning internals

How the flashers build an image: the template tokens, where the substitution
lists live, and how operator setup scripts are embedded. Operator-facing
instructions are in
[`MANET/provisioning/README.md`](../MANET/provisioning/README.md).

This file is for someone developing on the project. It is not user
documentation.

---

### Template tokens

`linux-flasher.sh` and `windows.ps1` bake mesh settings into the image by substituting
`__TOKEN__` placeholders in those templates at flash time. Edit the templates
using the tokens, not concrete values; a leftover `__MESH_SSID__` in a flashed
image means the substitution list in the flasher was not updated.

Tokens (same set on Linux and Windows):

`__HARDWARE_MODEL__` `__EUD_CONNECTION__` `__LAN_AP_SSID__` `__LAN_AP_KEY__`
`__MAX_EUDS_PER_NODE__` `__INSTALL_MEDIAMTX__` `__INSTALL_MUMBLE__`
`__VOICE_ENABLED__` `__MESH_SSID__` `__MESH_SAE_KEY__` `__LAN_CIDR_BLOCK__`
`__AUTO_CHANNEL__` `__RADIO_USER__` `__RADIO_PW__` `__REGULATORY_DOMAIN__`
`__HALOW_REGULATORY_DOMAIN__` `__ADMIN_PW__` `__AUTO_UPDATE__`
`__RELEASE_VERSION__` `__INSTALL_URL__` `__INSTALL_SHA256__`

Adding a new flash-time setting means the token in both templates **and** the
`sed` / `-replace` list in both flashers. The lists live in `linux-flasher.sh`
(`flash_rpi` and the Rock 3A path) and in `windows.ps1`, in
`Expand-ProvisioningTokens`, which is one list covering the Raspberry Pi path,
the Rock 3A path, and the window.

The window adds no third list. It uses the Windows engine to save and load
the same `config.conf` profile format as the Linux flasher, then calls
`Build-ProvisioningScript` for each card.

### Mesh certificate provisioning

A profile contains `config.conf`, `mesh-id`, `root.pem` and a password-protected
`root.p12`. Linux uses OpenSSL, and Windows uses .NET Framework 4.7.2 or
later. Both derive the archive password with PBKDF2-HMAC-SHA256 (600,000
iterations, salted with the mesh ID). Linux exports PKCS#12 with the
TripleDES/SHA-1 format supported by Windows' native importer. Creation
stages a complete profile in the local profile store before renaming it
into place. A legacy settings file lacks a CA and requires an explicit
initialization choice. Each flash independently creates a random radio ID and
RSA intermediate. The root has a path length of one. The radio intermediate
has a path length of zero and the client authentication purpose. Radio IDs
are independent of the MAC-derived hostname.

Both flashers render the same `mesh-pki-install.sh` block under the template's
mesh PKI marker. The default payload contains the two IDs, the public root,
the intermediate certificate and the intermediate key. Each radio uses that
intermediate to sign its phones' ATAK client certificates.

Each radio also receives its own root-signed server certificate and key for
`tak.mesh.local`, whether or not the mesh profile chose OpenTAKServer. Only the
flashing computer can issue them, and with them any radio can install OTS
later. A profile with OpenTAKServer adds the SHA-256 digest of the OTS bundle
to install at first boot. The server certificate is valid for 825 days,
the longest that Apple devices accept, and a radio's own certificate for three
years. Nothing renews them: flash the radio again before then. The first-boot
script stages all these files with root-only access at `/etc/manet/tak-pki` and
installs them before first-boot network work. If interrupted after installation but
before clearing the script, a retry accepts only identical credentials.
The installer syncs the installed files, removes the embedded block from
the on-disk script and syncs the updated script. This removes the accessible
copy from the boot file. It does not securely erase old blocks on flash media.
The OpenTAKServer stack starts in a stopped state. You can start or stop it
from the admin page.
Treat an unbooted card and a provisioned radio as signing credentials for
their mesh. Revoking a lost radio's intermediate is outside this provisioning
step and requires support from the enrollment and validation services.
The signing and installation paths need no network or additional node
packages. Rock 3A image customization is repeated for each destination card
to prevent two cards from receiving the same intermediate.

`RADIO_USER` is the SSH login name in saved flasher configurations. Loading a
configuration without that key resets it to `radio`, even after a custom
account was previously loaded. Both host engines validate usernames before
rendering `__RADIO_USER__`. Raspberry Pi first boot creates the account with
`useradd`, while the Rock 3A host path writes the account into the mounted
image and refuses name or UID/GID collisions.

Both templates persist the selected name as `ssh_user` in `/etc/mesh.conf`.
Runtime setup, SSH recovery, Syncthing, and Mumble resolve that local account
and its home directory. It is a flash-time account choice, not an account
rename operation on a running radio and not a mesh-wide setting. The SSH
password is installed into the account database, not added to `mesh.conf`.

Scripts from `additional-scripts/` are inserted **after** substitution and are
never token-substituted, so a script containing a literal `__ADMIN_PW__`
retains it.

They are inserted at an anchor rather than appended. Both templates carry the
line:

```
# >>> MANET_ADDITIONAL_SCRIPTS <<<
```

The flashers replace that line with the generated heredocs, and remove it when
there is nothing to embed. An anchor is required because neither template
executes to its final line: `firstrun.sh.template` ends with completion
messages and `rock3a-provision.sh.template` ends with `reboot`, so an appended
block would never run. A template with the anchor removed causes the flasher to
abort rather than produce an image whose scripts have no effect.

---

## What each launcher fetches

Both launchers select a published release before downloading setup code. Stable
reads `/releases/latest/download/manet-release.json`; development lists published
releases and selects by `published_at` and release ID, excluding drafts and
unrelated releases without a MANET manifest. Both then use the selected tag's
fixed download URL for `manet-flasher.zip` and verify its size and SHA-256.

The publisher builds the ZIP from committed provisioning sources, with a copy
of `manet_release.py`. `MANET/releases/publish.py:PROVISIONING` lists its inputs.
The Linux launcher runs `linux-flasher.sh`; Windows runs the GUI or console
engine. `MANET_RELEASE_FILE` passes the selected manifest, and
`MANET_FLASHER_WORK` keeps saved settings, downloaded images, tool paths, and
operator setup scripts outside the temporary extracted bundle. No source files
are overwritten. `--local-scripts` explicitly runs a checkout's scripts against
the selected published packages.

The Linux launcher passes its embedded Python program with `-c`, preserving
stdin for the interactive engine. The Windows launcher carries its PowerShell
bootstrap below the batch entry point and passes channel options through UAC.
Network or verification failures stop startup; there is no fallback to a
cached build from a different channel.

At flash time `prepare-release.py` (Linux) and `Expand-ProvisioningTokens`
(Windows) insert the install URL, digest, and version. First boot checks all three
before extraction. The selected package cannot drift to another release between
imaging and first boot. Deleted prereleases require reflashing old test images.

---

## Offline setup

An offline card carries everything a CM4 first boot otherwise downloads, so
the radio provisions with no network at all. It holds two release files in the
root of its boot partition: the board's install package and the board's
offline bundle. Only `cm4` has a bundle, which also serves the Raspberry Pi 4B.
Without the option the flashers run the original flow, and the templates find
nothing on the card.

### The offline bundle

`MANET/packaging/build-offline-bundle.py` builds `cm4-offline.tar`, an
uncompressed tar with `debs/*.deb` and an `apt-ftparchive` `debs/Packages`
index, `yq_linux_arm64`, the MediaMTX archive, a `VERSION` copy of the version
files, and `os-image.json` recording the Raspberry Pi OS image it was built for.

The packages are resolved against the exact image both flashers write. The
builder reads `PI_OS_IMAGE_URL` from `linux-flasher.sh` and refuses to run if
`windows.ps1` names a different one. It downloads that image, checks it against
the `.sha256` Raspberry Pi publishes beside it, and loop-mounts its root
partition. apt's lists and downloads go to bind-mounted folders outside the
image, so the image needs no resizing. In a qemu-user chroot it installs the
`00-manet-kernel` preferences and runs `manet-kernel-protect.py --board rpi4`,
as first boot does before its first apt command, so the resolver cannot pull a
kernel. Then it runs `apt-get install --download-only` for each provisioning
install in order. `install_steps()` reads those from `firstrun.sh.template`
(the main list without recommends, then `mumble-server` with recommends) and
from the two `install_packages` calls in `radio-setup.sh`. A fifth install site
stops the build until the builder knows about it. yq and MediaMTX are
downloaded from their releases and checked against the template pins.

The bundle for the current image holds 163 packages, about 175 MiB with yq and
MediaMTX. The install removes `systemd-timesyncd` (chrony replaces it) and
upgrades 32 base packages, as an online first boot does.

### Release records

`publish.py` requires `cm4-offline.tar` beside the package archives.
`check_offline_bundle` checks its sidecar, that `VERSION` matches the committed
version files, that `os-image.json` names the image in the committed
`linux-flasher.sh`, that yq and MediaMTX match the committed template pins, and
that a package repository is present. The manifest gains the asset and an
`os_image` record (`url`, `sha256`, `size`). `validate_manifest` requires that
record whenever an offline bundle is listed and checks that the URL is a
Raspberry Pi download. Older releases have neither and still validate.
`promote` verifies the bundle when the manifest lists one.

### Kits

`--make-kit DIR` (both launchers) selects the stable or development manifest and
fills `DIR` with `manet-flasher.zip`, both launchers, `cm4-install.tar.gz`,
`cm4-offline.tar`, the image named by `os_image`, the manifest, a `tools`
folder, and `ots-bundle`, which is the release's `manet-ots-arm64.tar`
unpacked. Every file
is checked against its size and digest, a download goes to `.partial` first,
and a verified file already present is kept, so a second run resumes. The
marker `MANET-OFFLINE-KIT.txt` is removed at the start and written last, so a
half-filled folder is not taken for a kit. The Windows launcher makes kits
before its UAC relaunch, since a folder needs no administrator access. Both
write the same kit, so either computer can use it.

`tools` holds the programs the flashing computer may lack, pinned by name, URL,
size and SHA-256 in `MANET/provisioning/flasher-tools.json`: the Raspberry Pi
Imager AppImages for x86_64 and aarch64, its Windows installer, and the
Windows rpiboot installer, all GitHub release files from Raspberry Pi. The
launchers read the pins from the flasher ZIP after checking it, accept only
`github.com/raspberrypi/rpi-imager` and `usbboot` release URLs whose last part
is the file name, and refuse a release whose ZIP has no pins. `publish.py`
requires exactly those four programs and ships the file in the ZIP, so each
engine checks the kit's copies against the pins beside it. There is no Linux
rpiboot, since it would need a build for each distribution.

A launcher that finds the marker in its own folder, or the folder above (its
`manet-flasher` or `MANET Flasher` working copy), runs from the kit. It reads
the kit's manifest, checks the flasher ZIP and image against it, and starts the
engine with `MANET_OFFLINE=1`, `MANET_KIT_DIR`, and `MANET_OS_IMAGE`. Nothing
in that path calls curl or `Invoke-WebRequest`. `--development` and
`--local-scripts` are refused, since a kit is fixed to one release. A missing
host tool stops the run with a list of what to install. The Linux preflight
does not offer its package-manager install, and the Windows prerequisites page
does not download installers. The exceptions are the programs in `tools`. The
Linux engine unpacks the kit's imager when it needs one (see
[Finding a usable rpi-imager](#finding-a-usable-rpi-imager)). On Windows the
prerequisites page installs from a checked temporary copy of the kit's file,
and the console flow offers the kit's installer before its file picker, from
`Find-ProgramPath -KitTool`. The window refuses Rock 3A, which would need the
Armbian image and a network.

### Flasher side

`--offline` reaches the engines as `MANET_OFFLINE=1`. The Windows launcher sets
it in batch and passes `--offline` again through the UAC relaunch, because an
elevated process does not inherit the caller's environment. The GUI seeds its
confirmation-page checkbox from it, keeps it ticked and locked in a kit, and
clears and disables it for boards without a bundle. Both engines refuse other
boards straight after board selection.

`prepare-release.py` and `Get-ReleaseInstallAsset` return the install asset and,
when the release has one, the offline asset. `fetch_release_file` and
`Get-ReleaseFile` take a file from the kit, or keep one verified copy per board
in `packages/` under `MANET_FLASHER_WORK`, downloading to `.partial` and
renaming only after the digest matches. The offline digest fills the templates'
`__OFFLINE_SHA256__`, which is empty on every other flash. With
`MANET_OS_IMAGE` set, the engines give rpi-imager the kit's image file in place
of the URL, after checking that its name matches the one they would download.

The copy happens after rpi-imager exits:

1. The imager's eject would take the card away first, so the engines pass
   `--disable-eject` when the imager accepts it. Linux asks the binary the
   same way `imager_state_of` does, with no device, and treats an
   `Unknown option` reply as unsupported. For an offline run that answer
   makes `imager_state_of` report `ejects`, so `resolve_rpi_imager` moves on
   to its own copy before any card is written. Windows decides from the file
   version without running the program. It passes the flag only to a build
   whose file version is 1.9 or later, or to `rpi-imager-cli.cmd`, which only
   2.x ships, and refuses offline setup with any other imager. Passing the
   flag to an older build would fail the whole run. The option first appears
   in rpi-imager 1.9.0. 1.8.5 ejects through udisks2 on Linux after every
   write.
2. Linux rereads the partition table, takes the card's first partition, and
   requires `blkid` to report `vfat`. Windows takes the lowest-numbered
   partition, adds a drive letter if it has none, and requires a FAT volume.
3. Both require free space for the files plus 32 MiB, which covers the kernel
   and overlay files (about 12 MB) that first boot extracts onto the same
   partition while the files are still there. The stock image leaves about
   437 MB free.
4. Each file is written as `<name>.partial`, renamed, and hashed on the card
   against the digest from the manifest. That catches a cached file replaced
   since it was checked, for example by a second flasher sharing `packages/`.
   If any file fails, every file and partial is removed again. The volume is
   then flushed and unmounted (Linux) or the added drive letter is removed
   (Windows).

A card that does not get both files is a failed flash, because it cannot set
itself up offline. Linux stops the run. Windows reports the card as failed.
Linux keeps the automount hold from `flash-target.py` in place during the copy,
so the desktop does not mount the partition underneath it.

### Node side

The readiness block runs `bootstrap_local_package` and `bootstrap_offline_bundle`
before it waits. Each looks for its file under `/boot/firmware/` and then
`/boot/`, and accepts it only if its SHA-256 matches the digest pinned in the
script. The offline bundle's name is the install asset's with `-install.tar.gz`
replaced by `-offline.tar`. With an empty `__OFFLINE_SHA256__` the bundle is
never considered. A matching install package alone drops the GitHub release
from the resources the gate waits for. With both, the gate does not run, and no
probe or clock request is sent.

The package step hard-links the card copy to `/root/morse-pi-install.tar.gz`,
or copies it when the two are on different filesystems, as they are on a
Raspberry Pi. The usual digest and version checks follow.

After kernel protection, the Raspberry Pi template's offline block unpacks the
bundle into `/var/lib/manet-offline`, checks that `VERSION` matches the selected
release, and writes two files. `/etc/apt/manet-offline.list` names the bundle as
a `[trusted=yes]` file repository. `/etc/apt/apt.conf.d/99manet-offline` points
`Dir::Etc::SourceList` at that list, `Dir::Etc::SourceParts` at an empty
folder, and turns translations off. That one drop-in moves every apt command to
the bundle, including radio-setup's `install_packages` and the admin and voice
setup units, without changing them. The bundle carries no repository signature.
Its integrity comes from the pinned digest, and its packages were fetched with
apt's signature checks when the bundle was built. The yq and MediaMTX steps copy
from the unpacked bundle when it is there and keep their pinned digest checks.

radio-setup's `have_package_network` returns at once while the drop-in exists.
After radio-setup records `complete`, it removes the drop-in, the list, and
`/var/lib/manet-offline`, so apt returns to the image's own sources. When a
retry finds the card files missing or damaged and falls back to downloading,
the offline block removes any drop-in and bundle an earlier offline attempt
left, so apt uses the image's sources and `have_package_network` checks the
network again. The card copies are removed at the end of the earlier
provisioning stage, after `mesh-provision` is disabled and a `sync` has written
that to disk. A power cut before that point leaves the stage enabled with the
files in place, and a cut after it leaves only the space they take. A run that
fails earlier keeps everything in place for the retry. Both templates run
`dpkg --configure -a` before using APT so a retry can finish configuring
interrupted packages. The readiness,
package, yq, MediaMTX, and cleanup blocks are identical in both templates. The
offline apt block exists only in `firstrun.sh.template`.

### Where OpenTAKServer comes from

Each release carries the OTS bundle as `manet-ots-arm64.tar`, one file for
every board. The manifest lists it like any other asset, and its `ots_bundle`
record repeats the digest of the `SHA256SUMS` inside and names its version. A mesh profile only
records `INSTALL_OTS="y"`. The flasher takes the digest from the release it
is flashing, puts it in the radio's certificates as `ots-bundle.sha256`, and
fills in `__OTS_URL__` and `__OTS_SHA256__` in the first-boot template. First
boot installs OTS only when that digest file is there. A
release without a bundle stops the flash before anything is written.

First boot saves the URL and digest in `/var/lib/manet-ots/bundle-source` and
runs `install.sh`. A `MANET_OTS` partition or USB drive comes first. Without
one, the installer downloads the release file, going on where it stopped
when the connection drops, for up to five attempts. It checks the archive
before unpacking it, then checks every file inside against the digest from the
certificates. As for the other first-boot downloads, certificate dates do not
count then, because the clock can still be wrong. The checksum decides. If the
download fails, setup finishes without OTS. Node Config then offers
**Install OpenTAKServer** once the radio has internet.

After first boot the installer no longer uses the saved URL. It asks
`manet_ots_package.py` for the manifest of the installed MANET release, over
HTTPS with certificate checks, and takes the URL, sizes and digests from there.
A radio updated since it was flashed therefore gets the bundle that matches
its Compose files.
[Install it later](../MANET/share/manet/ots/README.md#install-it-later)

### OpenTAKServer on the card

The OTS bundle is about 500 MB. The boot partition has about 437 MB free,
less the install package and offline bundle, and the root partition has
about 300 MB free until first boot grows it. Windows also cannot write ext4.
An offline flash from a mesh profile with OpenTAKServer therefore gives the
bundle its own partition. A connected computer downloads the bundle once and
keeps it unpacked in `packages/ots-bundle`. An offline kit has it in
`ots-bundle`, and the flasher accepts it only if it is the one of the kit's
release. To use a bundle you built yourself, set `MANET_OTS_BUNDLE` to the
full path of its folder before you launch the flasher with `--offline`. The
Windows launcher passes that path through its UAC relaunch. A radio with such
a bundle gets no download address, because the release's bundle has another
digest.

On the flashing computer, `check_ots_bundle` (Linux) or `Assert-OtsBundle`
(Windows) checks the folder's `SHA256SUMS` once per
run. The manifest must list `VERSION`, `images.tar.gz` and `debs/Packages`,
and `VERSION` must be the version in the release manifest, for `arm64`. The
radio's installer accepts no other. The radio's certificates use the
manifest's digest as `OTS_BUNDLE_HASH`. Both flashers check the card size before writing the
image. The card must hold 520 MiB for the pinned image's boot area, at least
8 GiB for root, and space for the OTS bundle and FAT32 overhead.

After imaging and copying the offline files, `add_ots_partition` on Linux or
`Add-OtsPartition` on Windows adds partition 3 at the end of the card, aligned to
1 MiB and sized for the bundle plus FAT32 overhead, formats it FAT32 with the
label `MANET_OTS`, copies the files listed in `SHA256SUMS`, and checks them on
the card. Before adding the partition, both flashers require exactly the boot
and root partitions and recheck the space available for root. Linux uses
`sfdisk --append` and `mkfs.vfat` and checks after a remount. Windows uses
`New-Partition -MbrType FAT32` and `Format-Volume`. If adding the bundle fails,
the flasher attempts to delete the partition it created and reports the failure.

The flasher leaves `cmdline.txt` alone. At first boot Raspberry Pi OS's
initramfs script `resize_early` asks parted to grow partition 2 to the end of
the device. Parted refuses with "Can't have overlapping partitions" and
changes nothing. The initramfs runs each script as its own process and
ignores its exit status, so boot continues. `set_partuuid` still gives the
card a new disk ID and removes `resize` from the command line. This was
checked with the image's own parted 3.6 on a terminal, which neither prompts
nor writes. Check it again when the pinned image changes.

On the radio, the "card root growth" block at the start of `provision-mesh.sh`
runs `grow_root` on every provisioning run. It grows root into any free space
after it, up to the next partition or the end of the device, with
`sfdisk -N 2` and `,+`, tells the kernel with `partx -u`, and then runs
`resize2fs`, which also finishes a growth a power cut interrupted. Gaps under
1 MiB are left alone. Root normally fills the card already, and then only
`resize2fs` runs and finds nothing to do. The OTS step installs from the
partition through `install.sh`, which finds it by label. When several
devices carry the `MANET_OTS` label, the partition on the radio's own card
wins over a USB drive. Without one on the card, exactly one USB drive may carry
the label, and two or more stop the install with an error. After a
successful install, `remove_ots_partition` flushes the install writes to disk,
deletes the card's partition and runs `grow_root` again. A `MANET_OTS`
partition on another disk, such as a USB drive, is left alone. With no `MANET_OTS` and an
existing `compose.env`, a rerun treats OTS
as installed, because the partition goes only after the install succeeds.

The install takes a few minutes, mostly loading the images. The provisioning
stage schedules `radio-setup-run-once.service` after the OTS step and after
the Raspberry Pi template writes its boot settings. If a power cut leaves
both stages enabled, systemd orders radio setup after the provisioning rerun.

A bench harness ran the flasher's function and the template's functions
against a 16 GB loop device holding the pinned image, using the image's parted
and Trixie's e2fsprogs 1.47. The laptop's 1.46 cannot read the image's
`orphan_file` feature, and qemu cannot pass the online resize ioctl through.
It cut power after each step that changes the table or the filesystem. Every
run ended with root at the end of the device, its filesystem filling it, and a
clean `e2fsck`. A 16 GB CM4 flashed offline from Linux, with power pulled while
the images were loading, reran the stage, installed OTS, removed the partition,
and finished with root filling the eMMC.

### Tests

`test_first_boot_downloads.py` runs the readiness gate with both files on the
card in each location, with the bundle alone, unpinned, or mismatched. It also
runs the offline apt block against a fixture bundle and reads the drop-in back
with `apt-config`, and covers yq and MediaMTX from the bundle and radio-setup's
offline check. `test_offline_bundle.py` covers the builder's install steps,
`check_offline_bundle`, and the manifest record. `test_release_provisioning.py`
makes and uses kits with both launchers and fails any network use from a kit,
runs the flasher functions against stand-in block-device tools, and checks that
the imager arguments are unchanged without the option. `test_ots_card.py` runs
`grow_root`, `remove_ots_partition` and the OTS install step against a stand-in
sysfs and disk tools, and checks both flashers' partition placement, their
refusal of small cards, and the order of their steps. The Windows functions
run in PowerShell with the Storage cmdlets stood in for, so the copy to a
drive letter is checked only on Windows.

---

## First boot without a trusted clock

### Bounded resource readiness

Both templates use the same readiness block before the logging-clock fetch,
archive download, and APT transactions. It sends bounded HTTP HEAD requests to
`deb.debian.org/debian/dists/trixie/InRelease`, the exact selected MANET release
asset unless a matching copy is on the card, and the pinned MediaMTX release
asset when selected. A card with both offline files skips the gate entirely
(see [Offline setup](#offline-setup)). Redirects are
followed through GitHub's download hosting. The HTTP Date endpoint is also
probed but remains optional, matching the following best-effort clock step.
There is no ICMP requirement. Success means the required resource endpoints
returned HTTP 200, not a guarantee that later downloads cannot fail.

HEAD probes discard their responses and ignore TLS certificate validity while
the clock may be wrong. Actual artifacts still require the pinned SHA-256 and
version checks below, and APT still authenticates its repositories. The gate
uses `/proc/uptime` for a five-minute total budget, including requests and
retry sleeps. Each request gets at most ten seconds, or the remaining budget
if smaller, with a three-second connection timeout. Clock corrections cannot
extend the wait.

Before waiting, the templates create the standard provisioning state and an
early standalone status reader if the archive has not supplied the full one.
The MOTD symlink therefore works on the base image. Timeout records
`STATE=incomplete`, `PHASE=bootstrap-network`, timestamps, and the platform's
log path, plus a failure list naming resources. PWR/its board alias uses a
100 ms on/off timer while waiting. Timeout uses the existing red heartbeat
and green solid failure pattern, with missing LEDs tolerated.

Failure exits before disabling `mesh-provision.service`. On Rock, the
success-only `ExecStartPost` also leaves `.mesh-not-provisioned` in place.
Restoring access and rebooting retries the same stage, or an operator can
restart that service directly. The banner recommends this early-stage retry
instead of invoking the not-yet-installed radio setup. A successful retry
clears the old failure list and records running status until later setup
records its final verdict.

### Kernel package protection

After verifying the install archive's checksum and version, both templates
extract only `etc/apt/preferences.d/00-manet-kernel` and
`usr/local/bin/manet-kernel-protect.py`, then run the helper before the first
APT command. Missing files or a failed helper abort provisioning. The full
archive is still extracted after package setup. Rock 3A's initial
`apt upgrade -y` therefore runs with the pins, holds, and hook guards installed.
The helper waits for APT's frontend lock while it changes hooks, so it does
not replace an entry point underneath an existing package transaction.

The policy and helper are required inputs to every install/tools builder.
`stage_kernel_protection` runs after the SBC overlay is staged, so an older
overlay cannot replace the current policy. No new flasher token is needed.
The existing hardware token selects Pi or Rock 3A hook protection. See
[kernel ownership and recovery](kernel-6.18-morse-port.md#81-apt-owns-userland-manet-releases-own-the-kernel).

### Download verification

The install archive's URL, version, and SHA-256 come from the selected release
manifest through the existing `__INSTALL_*__` and `__RELEASE_VERSION__`
tokens. Both templates also carry identical `YQ_VERSION`, `YQ_SHA256`,
`MEDIAMTX_VERSION`, and `MEDIAMTX_SHA256` constants. These constants are baked
into the image with the template. `test_first_boot_downloads.py` asserts the
pins and download/verification blocks agree between templates, and exercises
the actual Linux rendering commands. The Windows rendering test checks that
all four constants survive substitution too.

No new flasher tokens or release bundle inputs are needed. To update yq or
MediaMTX, obtain the new artifact's SHA-256 from that project's published
release checksums, then change both its version and digest in both templates.
Update the expected pins in `test_first_boot_downloads.py` and run the
provisioning tests. yq uses `yq_linux_arm64`; MediaMTX uses
`mediamtx_<version>_linux_arm64.tar.gz`. The current pins are yq v4.54.1 and
MediaMTX v1.15.3.

These three artifact downloads use `curl --insecure`. Each restricts
both the original URL and redirects to HTTPS, and checks SHA-256 before use.
yq downloads to a temporary file before `install`; MediaMTX downloads and
extracts inside a private temporary directory. A failed fetch or hash check
exits immediately. There are no curl/wget configuration files or exported
settings that could weaken verification for operator scripts or later tools.
The readiness HEAD probes above also ignore certificate validity but discard
all data and never install their responses.

The test's unverified artifact allowlist is empty. Two other network fetch
categories are explicitly accounted for: APT's changing repository metadata
and packages use repository signatures and package hashes, while the HTTP
HEAD request to `http://google.com` supplies only a logging timestamp. Neither
uses a hash baked into the image. Pinning the Date response would prevent it
from providing the current time; pinning all APT responses would require a
separate frozen repository and dependency manifest. The Date request has a
timeout, and a missing or rejected response does not stop provisioning.

Each provisioning process writes `/etc/apt/apt.conf.d/99no-time-checks.conf`
with `Acquire::Check-Date "false";` before its first APT command. Raspberry Pi
has two processes: the imager's wrapper and its generated post-network
script. Each installs its own exit/signal cleanup and recreates the override
on retries. Explicit cleanup happens before disabling the provisioning
service, staging operator scripts, or rebooting, as appropriate to the phase.
An uncatchable termination or power loss can leave the file until the next
provisioning attempt; that attempt recreates and later removes it.

`Acquire::Check-Date` disables release metadata date and expiry checks. It
does not disable package signature checks or HTTPS certificate validation
for an APT source using HTTPS. The image's APT sources must remain usable
without a trusted clock; custom HTTPS repositories may require a correct
clock. See Debian 13's
[apt.conf(5), Acquire group](https://manpages.debian.org/trixie/apt/apt.conf.5.en.html#THE_ACQUIRE_GROUP).
Once provisioning completes, normal date and certificate validation applies
again, including to operator setup scripts, node updates, and manual installs.

## CM4 disk enumeration

The Linux CM4 path takes a disk inventory before `rpiboot` and polls afterward
for at most sixty seconds. One new writable disk must report the same nonzero
size in two consecutive one-second observations. Multiple new disks are an
error, even if one is still reporting zero size. `lsblk` failures stop the flow;
existing disks and loop devices cannot become the automatic target.

`flash-target.py` is included in the release flasher bundle. It checks the whole
disk and all descendant devices, rejects active mapped storage and mounts outside
`/media` or `/run/media`, and reports disk identity for confirmation. The selected
fingerprint includes name, major/minor number, capacity, model, serial, WWN, and
the kernel disk sequence when available. `prepare` rechecks it, unmounts allowed
desktop mounts, then rechecks identity and mount state. Linux calls it before
wipefs, dd, and rpi-imager.

Desktop automounting raced the unmount. GNOME reads each new mount for a few
seconds, so `umount` failed with "target is busy", and an ext4 mount doing
journal recovery could finish after the unmount, leaving the old rootfs mounted
read-write while rpi-imager wrote the new image. Two changes close this. A udev
rule in `/run/udev/rules.d/99-manet-flash-noauto.rules` sets `UDISKS_AUTO=0`,
which udisks and GNOME honor: `hold-cm4` installs it for the rpiboot mass
storage device (USB `0a5c:0001`) before `rpiboot` runs, so a CM4 eMMC is never
automounted, and `prepare` installs it for the chosen disk. The flasher removes
the file on exit. `prepare` then retries the unmount for up to 30 seconds and
requires the disk to open with `O_EXCL` on two checks a second apart. A mount
still in progress already claims the device, though `lsblk` does not show it
yet. If the disk stays busy, the error names the processes using the mount. Batch flashing requires typed confirmation for each
target and blank input never authorizes a write. These checks are tested with
simulated inventories; physical unplug/replug behavior still needs a bench test.

## Finding a usable rpi-imager

The flasher passes `--first-run-script`, which is the only way the generated
setup script reaches the card. Builds before 1.8 do not have that option and
reject it *after* the image has been written, so the card looks flashed and
boots a stock Raspberry Pi OS. Ubuntu 22.04 still ships 1.7.2.

Capability is tested, not inferred from the version, and the test has three
outcomes rather than two:

| Outcome | How it shows |
|---|---|
| usable | takes the option |
| too-old | `Unknown option 'first-run-script'` |
| ejects | offline runs only: `Unknown option 'disable-eject'` |
| broken | dies in the dynamic loader before parsing anything |

The third case is why a version comparison alone is not enough. Ubuntu 24.04's
1.8.5 package is new enough on paper, and on a 22.04 host it will not start at
all because it wants a newer `GLIBCXX`. A version check reads that as fine. The
probe passes `--first-run-script` with no device, so the option parser rejects
it long before anything could be opened.

`resolve_rpi_imager` takes the first match:

1. a copy this flasher unpacked, when it is *strictly* newer than the system
   one, on the assumption it was put there deliberately
2. the system `rpi-imager`, when the probe says it works for this run
3. the package manager, when its candidate is 1.8.0 or later (1.9.0 for an
   offline run)
4. the AppImage pinned in `flasher-tools.json`, unpacked once: from the kit's
   `tools` folder without asking on a kit run, otherwise downloaded after a
   `[Y/n]`

Nothing replaces a working system install. That rule exists because doing it
once, from a non-interactive test where an empty answer took the `[Y/n]`
default, removed a working 1.9.6 from a machine and left 1.7.2 in its place.

The AppImage is unpacked with `--appimage-extract` rather than run directly.
That costs about 110 MB and avoids FUSE entirely, so no root is needed to set
it up and no re-extraction happens per flash. The copy goes in the working
folder, or in `~/.cache/manet-flasher/imager` on a kit run, because the
unpacked tree holds symbolic links that a FAT32 stick cannot store. Raspberry
Pi publishes AppImages for x86_64 and aarch64. Any other host falls back to
its distribution's package or to Flathub.

GitHub publishes a SHA-256 for every release file, which `flasher-tools.json`
pins, and the copy must match it before it is unpacked. The unpacked imager is
then probed like any other. Probes run with a throwaway `XDG_DATA_HOME`,
because 2.x registers an `rpi-imager://` URL handler naming whichever copy
answered. Two version banner formats exist and
both print on stderr: `rpi-imager version 1.7.2` on 1.x, and
`Raspberry Pi Imager v2.0.11.1` on 2.x.
