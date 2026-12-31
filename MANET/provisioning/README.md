# Provisioning Guide

How to flash a card and bring up a new mesh radio.
For a step-by-step walkthrough, see [Flash a radio](https://very-srs.github.io/MANET/flash.html) in the field guide.

---

## How it works

There are two phases. First you flash a card on your own computer, by running
**`flash-a-radio.sh`** on Linux or double-clicking **`Flash a Radio.cmd`** on
Windows (`windows.ps1` is still there if you prefer the console). That walks you
through choosing a new or existing mesh, picking the hardware, and writing
the image. Your mesh settings are baked into the image as it is written.

Then you put the card in the node, connect Ethernet, and power it on. A service
embedded in the image runs as soon as the network is up, downloads what it
needs, configures the radio interfaces, and reboots into a working mesh node.

After provisioning, `apt upgrade` is safe for userland updates. MANET pins
distribution kernel and boot packages and disables their boot-copy hooks, so
APT keeps the MANET kernel, DTBs, and boot initramfs. Existing nodes receive
this protection through a tools update. Kernel changes and kernel security
fixes come through MANET releases, including CM4 tools updates with a matched
kernel payload. See
[kernel updates and recovery](../../docs/kernel-6.18-morse-port.md#81-apt-owns-userland-manet-releases-own-the-kernel).

CM4 provisioning sets `auto_initramfs=0`. MANET's CM4 kernel has MMC and ext4
built in and boots without an initramfs. The image's stock initramfs8 belongs
to a different kernel. RPi5 keeps its image's matched kernel/initramfs settings.
Do not disable its initramfs without qualifying its root-device drivers and
filesystem in the selected kernel. Updating CM4 EEPROM through rpiboot during
provisioning is possible future hardening for unattended kernel-trial recovery.
The current flasher does not perform that EEPROM update.

---

## Prerequisites

You will need:
- A supported SBC. The **Compute Module 4 (CM4) is the current reference platform**. Raspberry Pi 5 and Radxa Rock 3A are also supported, though both are currently deprioritized because of thermal limits in enclosed builds. See the main README for the hardware support table.
- A Linux or Windows computer to flash from
- An SD card or cm4 eMMC, appropriate for your hardware
- Ethernet internet access on the node during its first boot, unless the card was written for [offline setup](#offline-setup)

### Windows: the short version

1. Download the single file
   **[`Flash-a-Radio.cmd`](https://github.com/very-srs/MANET/releases/latest/download/Flash-a-Radio.cmd)**
   and put it in a folder of its own.
2. Double-click it.
3. Say yes when Windows asks for permission.
4. Follow the steps in the GUI.

Every page, with a screenshot of each: [Windows: step by step](#windows-step-by-step).

The launcher downloads the supporting files and offers to install required tools.

The launcher creates a **`MANET Flasher`** folder beside a standalone copy.
Your tool settings (`.mesh-configs`) and setup scripts (`additional-scripts`) stay
there. Mesh profiles live on the flashing computer in the location below. Each run downloads and verifies the selected release's setup scripts
into a temporary directory, then removes that directory when the window closes.
A failed download stops the launcher before a card is written.

The window then checks for `rpi-imager` and, for a CM4, `rpiboot`, and downloads and runs
their installers for you if they are missing. Only Rock 3A needs tools it cannot fetch.

Windows may show *"Open File - Security Warning"* the first time, because the file came
from the internet. Choose **Run**.

A source checkout also uses the published stable scripts by default. Source
files are never overwritten. Use the development options below when testing.

Why the `.cmd` exists at all: Windows will not run a `.ps1` on a double-click, and
writing to a card needs Administrator. It deals with both, then starts
`manet-flasher.ps1`, which is a front end over `windows.ps1`. The same code decides what
goes on the card either way, and settings saved in one are read by the other and by
`flash-a-radio.sh`.

If you would rather use the console, run `windows.ps1` from an elevated PowerShell. It
behaves exactly with the same mesh profile choices.

### Required tools (Linux host)

| Tool | Purpose | Install |
|------|---------|---------|
| `rpi-imager` | Flashing Raspberry Pi boards | `sudo apt install rpi-imager` |
| `rpiboot` | Mounting CM4 eMMC | `sudo apt install rpiboot` |
| `losetup` | Mounting Armbian image for Rock 3A | included in `util-linux` |
| `xz` | Decompressing downloaded Armbian images | `sudo apt install xz-utils` |
| `bc` | Network CIDR calculations | `sudo apt install bc` |
| `openssl` | Generating keys and issuing radio certificates | usually pre-installed |

> **CM4 on Linux:** `rpi-imager` and `rpiboot` are both required.

After `rpiboot`, Linux waits up to sixty seconds for the eMMC to enumerate.
It requires one new writable disk with a stable, nonzero size. If several new
disks appear, it stops before imaging; disconnect unrelated storage and retry.

> **Raspberry Pi (5 / 4B) on Linux:** `rpi-imager` is required. `losetup` and `xz` are not required.

> **Rock 3A on Linux:** `rpi-imager` is not needed. `rpiboot` is not needed. You do need `losetup`, `xz`, `bc`, and `openssl`.

### Required tools (Windows host)

| Tool | Purpose | Install |
|------|---------|---------|
| `rpi-imager` | Flashing Raspberry Pi boards | The gui installs it for you, or [download it](https://downloads.raspberrypi.com/imager/imager_latest.exe) |
| `rpiboot` | Mounting CM4 eMMC | The gui installs it for you, or [usbboot releases](https://github.com/raspberrypi/usbboot/releases) (CM4 only) |
| Ext2Fsd | Mounting ext4 partitions for Rock 3A | [Ext2Fsd on SourceForge](https://sourceforge.net/projects/ext2fsd/), then start its service. Rock 3A only |
| 7-Zip | Unpacking the Armbian `.img.xz` | [7-zip.org](https://www.7-zip.org/download.html). Rock 3A only, and WSL will do instead |

**Nothing here has to be installed by hand for a Raspberry Pi or a CM4.** Windows
PowerShell and the window toolkit it draws with are part of Windows, and the window
downloads and runs the `rpi-imager` and `rpiboot` installers for you. `Flash a Radio.cmd`
runs on a machine with nothing prepared for it at all.

Only Rock 3A needs tools the flasher cannot fetch, and Rock 3A is not a priority platform.

Some checks are better when a tool happens to be present: your setup scripts get a full
`bash -n` parse if Git for Windows or WSL is installed, and a reduced one otherwise. That
is a bonus, not a requirement, and the flasher never asks you to go and install anything
for it.

> **Finding these tools:** `windows.ps1` does not assume they are on the C: drive. It
> checks the usual install folders on *every* fixed drive, then `PATH`, then its own
> directory. If it still cannot find one it opens a window asking you to point at the
> program, with a **Download it** button if you do not have it yet. Your answer is saved
> in `.mesh-configs\tool-paths.json`, so you are only asked once per machine.
>
> A wrong answer cannot get stuck. Pointing at something that is clearly not the right
> program (`notepad.exe`, say) is used for that run only and never saved, and a saved
> location that then fails to flash is dropped automatically. The next run searches
> again, and only asks you if the search still comes up empty. Deleting
> `.mesh-configs\tool-paths.json` clears every saved location.

> **CM4 on Windows:** the script runs `rpiboot` for you, the same way the Linux script
> does. Connect the module in USB-boot mode when prompted. The script then reports which
> disk appeared so you can pick the right one.

> **Rock 3A on Windows (password hashing):** The script pre-creates your selected SSH user (default `radio`) by writing directly to `/etc/shadow`, which requires generating a Linux SHA-512 password hash on your Windows machine. The script tries `openssl` (available if Git for Windows is installed), then WSL, then Python. If none of these are available the SSH account will be created with a locked password. You can still log in as `root` (password `1234`) and run `passwd <your-SSH-username>` to set it manually. Having Git for Windows installed is the easiest way to satisfy this.

### Files needed from this directory

Download just `Flash a Radio.cmd` on Windows or `flash-a-radio.sh` on Linux.
The launcher downloads the selected release's complete flasher bundle. Linux
requires Python 3, curl and OpenSSL. Windows uses PowerShell 5.1 with
.NET Framework 4.7.2 or later.

The bundle contains `linux-flasher.sh`, the Windows GUI and console engine,
both first-boot templates, and the release helper. Your own `additional-scripts/`
folder stays beside the launcher and is embedded into the image as before.
See [Additional setup scripts](additional-scripts/README.md).

### New and existing meshes

Choose **Set up a new mesh** for a new network. Name the mesh, enter its
settings, and set a unique CA passphrase of at least 12 characters. The flasher creates
a profile directory containing the saved settings, a public root certificate,
and the encrypted root signing key. Back up the whole directory and store the
password separately.

Choose **Provision a radio on an existing mesh** to reuse its settings and
root. Unlock the root with its CA password. Every flash gets a new radio
identity and its own intermediate signing key. You can move a complete mesh
profile to another flashing computer. A legacy settings file can be imported
when you are setting up the mesh's first CA. If a CA already exists, restore
its complete profile.

Profiles live in `${XDG_CONFIG_HOME:-$HOME/.config}/manet/meshes` on Linux
and `%LOCALAPPDATA%\MANET\meshes` on Windows. The flashers generate and issue
certificates on that computer, including when using a downloaded offline kit.
On Windows they use the operating system's .NET cryptography.

The card receives the public root and that radio's intermediate and key.
Keep the card under your control while preparing and booting it. First boot
installs the credentials in `/etc/manet/tak-pki` and removes the embedded copy
from the first-boot script.

### OpenTAKServer for the mesh

Enable OpenTAKServer in the mesh profile to install it on every radio flashed
with those settings. Each radio downloads it at first boot, about 500 MB. With
[offline setup](#offline-setup) the flasher puts it on the card instead, which
needs a card or eMMC of 16 GB or more. Radios use the shared name
`tak.mesh.local`. After provisioning, open **Node Config** in the chosen
radio's web admin page and start OpenTAKServer there.

Without it, the flasher still gives every radio the certificates that
OpenTAKServer needs. You can install the server later from a radio's web admin
page.
[Start the host and move the service](../share/manet/ots/README.md)

### Stable and development installs

Normal runs select the stable GitHub release marked **Latest**. That selection
supplies both the setup scripts and board package, so an upload during imaging
cannot mix versions. First boot checks the package SHA-256 and embedded version
before extracting it. It installs the release selected when the image was made.

First boot can download these files even when the node's clock is wrong.
The MANET archive, yq, and optional MediaMTX have fixed SHA-256 hashes baked
into the image. First boot disables certificate checks only for those
individual downloads and verifies each hash before installing or extracting
anything. A failed download or hash mismatch stops provisioning.

APT continues to verify repository signatures and package hashes. Its date
checks are temporarily disabled during each provisioning phase and restored
before the phase completes. Operator setup scripts, later updates, and manual
installs use normal certificate and date checks. The optional HTTP Date clock
adjustment helps make logs readable; download verification does not rely on it.

To test the most recently published build, including prereleases:

```bash
./flash-a-radio.sh --development
```

From Windows Command Prompt:

```bat
"Flash-a-Radio.cmd" --development
```

The downloaded launcher is named `Flash-a-Radio.cmd`; its working copy and
the copy in a source checkout are named `Flash a Radio.cmd`. Use that filename
when running from either of those locations.

These options fetch the newest uploaded setup scripts too. To test unpublished
setup changes from a checkout, add `--local-scripts`; the board package still
comes from the selected stable or development release. Downloaded scripts never
overwrite the checkout. A deleted prerelease cannot provision an image that was
pinned to it; reflash using a retained build.

Normal node updates also use stable. Testing nodes can run
`sudo node-update.sh --development` explicitly. See
[release publishing and retention](../releases/README.md).

### Offline setup

A normal flash leaves first boot to download the MANET install package, the
Debian packages it installs, yq, and MediaMTX, so the radio needs Ethernet with
internet access the first time it starts. Offline setup puts all of that on the
card, and the radio then sets itself up with no network connection at all. It
is available for the Compute Module 4 and the Raspberry Pi 4B.

#### Flashing from a computer with internet

Add `--offline`:

```bash
./flash-a-radio.sh --offline
```

```bat
"Flash-a-Radio.cmd" --offline
```

In the Windows window the same choice is the **Offline setup** checkbox on the
confirmation page. The launcher option starts it ticked.

#### Flashing from a computer without internet

First fill a USB stick on any computer that has internet, Linux or Windows:

```bash
./flash-a-radio.sh --make-kit /media/usb/manet-kit
```

```bat
"Flash-a-Radio.cmd" --make-kit E:\manet-kit
```

The kit folder holds both launchers, the setup scripts, the Raspberry Pi OS
image, the install package, the offline bundle, and OpenTAKServer for one
release. Its
`tools` folder holds Raspberry Pi Imager for Linux and Windows, and rpiboot
for Windows. That comes to about 1.4 GB in all. Add `--development` to make a kit from the newest published
build. Running `--make-kit` again on the same folder checks what is already
there and downloads only what is missing or damaged.

On the computer without internet, run the launcher from the kit folder:
`bash flash-a-radio.sh` on Linux, or double-click `Flash-a-Radio.cmd` on
Windows. It finds `MANET-OFFLINE-KIT.txt` beside it, uses only the files in the
kit, and writes offline cards. Mesh profiles stay in the flashing computer’s
local profile directory.

Offline setup needs Raspberry Pi Imager 1.9 or later on that computer, and
`rpiboot` for a CM4. When the Linux flasher finds no imager that new, it
unpacks the kit's copy into `~/.cache/manet-flasher/imager` and uses it from
there, without installing anything. On Windows the flasher offers to run the
kit's installers for Raspberry Pi Imager and rpiboot. On Linux, install
`rpiboot` before the computer goes offline. Debian and Ubuntu package it as
`rpiboot`.

#### What goes on the card

Both ways put two files in the root of the card's boot partition:
`cm4-install.tar.gz` and `cm4-offline.tar`, about 230 MB together. A connected
flasher downloads them once from the selected release and keeps them in a
`packages` folder for later runs. Each is checked against the release's SHA-256
before it is used.

The flasher copies them after Raspberry Pi Imager has written the card, so the
imager must leave the card attached. Version 1.9 and later can do that. Older
versions always eject the card. Before writing any card, the flasher checks the
imager and will not do offline setup with one that ejects. The Linux flasher
then offers to download its own copy, or takes the kit's. The Windows window
shows **Update it** beside Raspberry Pi Imager on the prerequisites page. If a
card still cannot take the files, the flasher stops and says that the card is
not ready for offline setup. Flash it again.

First boot checks both files against the checksums written into the card's
setup script. When both match, it does not wait for internet, and every package
comes from the card. The files stay on the card until setup succeeds, so a
failed first boot retries with them. If they are missing or do not match, first
boot downloads as usual and needs internet.

### OS Images

**You do not need to download OS images manually.** The scripts handle this automatically:

- **Raspberry Pi (all models, including CM4):** `rpi-imager` downloads the correct Raspberry Pi OS Lite image directly from the Raspberry Pi Foundation's servers and caches it locally.

- **Rock 3A:** The script will offer to download the correct Armbian image automatically. If you already have an Armbian `.img` or `.img.xz` file locally, you can point the script to it instead. The expected image is Armbian Trixie (Debian 13) minimal for the Rock 3A. Do not use a generic ARM64 image. It must be the board-specific build.

---

## Radio hardware

Each node carries two radios: an **MT7916** dual-band card for the 2.4/5 GHz 802.11ax mesh links, and an **802.11ah (HaLow)** radio for the long-range backhaul.

On the CM4 reference platform the HaLow radio can be attached two ways, and the software stack supports both:

- **MM6108 over SPI** (Seeed Wio-WM6108 module on a WM1302 Pi HAT): covers the **NA 902–928 MHz** band only.
- **MM8108 over USB** (e.g. Lunpid USB MM8108 dongle): covers **both NA 902–928 MHz and EU 863–870 MHz**.

> **European deployments must use the USB MM8108.** The MM6108 / FGH100M-H module does not operate in the EU 863–870 MHz ISM band.

For the SPI path, provisioning handles the hardware setup automatically: it enables SPI, loads the `mm610x-spi` device-tree overlay, drives the Morse power/reset GPIOs (3, 7, 17) high at boot, and, for the PCIe-attached MT7916, adds the `pcie-32bit-dma` overlay. No manual `config.txt` editing is required.

The Raspberry Pi 5 and Rock 3A platforms use an MM8108 USB HaLow adapter (e.g. Gateworks GW16167 or Lunpid) instead of the SPI module.

---

## Flashing

### Linux: download one file

Download
**[flash-a-radio.sh](https://github.com/very-srs/MANET/releases/latest/download/flash-a-radio.sh)**,
put it in a folder of its own, and run it:

```bash
chmod +x flash-a-radio.sh
./flash-a-radio.sh
```

Run it as yourself. It asks for your password at the points where it needs to
write to the card, and running the whole script under `sudo` would leave your
saved settings owned by root.

On the first run a standalone copy creates a `manet-flasher` folder beside
itself and copies the launcher there. Run that copy next time. Settings and
additional setup scripts stay in this folder; each run fetches and verifies the
selected release's flasher bundle. Python 3, curl, and internet access are needed.
A run from an [offline kit](#offline-setup) needs only Python 3.

`rpi-imager` has to be version 1.8 or newer, and 1.9 or newer for offline
setup. Older builds cannot put the mesh
setup script onto the card, and they fail only after the card has been written,
leaving something that boots stock Raspberry Pi OS and never sets itself up.
Ubuntu 22.04 ships 1.7.2, which is too old. The script tests the one on this
machine instead of trusting its version number, since a package built for a
newer distribution can be new enough and still not run at all. If it is usable
you keep it. If your package manager offers a new enough version you are told
the command. Otherwise the script downloads Raspberry Pi Imager 2.0.12 from
Raspberry Pi's GitHub releases, checks it against the SHA-256 in
`flasher-tools.json`, and unpacks it into the `manet-flasher` folder. That
costs about 110 MB and needs no root. A run from an offline kit unpacks the
kit's copy into `~/.cache/manet-flasher/imager` instead, because a FAT32 USB
stick cannot hold the unpacked files. It never replaces an rpi-imager that
works.

Next it checks this computer for the tools it uses, naming what each one is
for. On Debian and Ubuntu it offers to install the missing ones with apt, and
on Fedora with dnf. For pacman, zypper, and apk it prints the exact command and
stops, and where a tool is not packaged at all, such as `rpi-imager` on Fedora,
it says where to get it. Only the tools your chosen board actually needs are
checked, so picking Rock 3A never asks for `rpiboot`.

Disk selection shows model, capacity, serial, removability, and mounted volumes.
Each selected target, including every card in a batch, requires typing `yes`.
Enter alone does not confirm. System-mounted disks and active mapped storage
are refused; ordinary desktop automounts are unmounted before writing, and
the desktop is kept from mounting the target again until the flasher exits.
If a file window is open on the card, the flasher waits up to 30 seconds,
then names the program holding it. The flasher rechecks disk identity
immediately before each erase/write operation.
Disk inspection requires `lsblk` with `MOUNTPOINTS` support (util-linux 2.37+).

From a checkout, run it in place:

```bash
cd MANET/provisioning
./flash-a-radio.sh
```

### Windows: step by step

Download
**[Flash-a-Radio.cmd](https://github.com/very-srs/MANET/releases/latest/download/Flash-a-Radio.cmd)**
and put it in a folder of its own. It is the only file you need.

Double-click it. Windows shows a security warning the first time, because the file came
from the internet: choose **Run**. Then answer **Yes** when Windows asks for
Administrator, which writing to a card requires.

On the first run it makes a `MANET Flasher` folder beside itself, moves in, and downloads
what it needs. From then on run it from that folder. Tool settings and your
own setup scripts stay there. Mesh profiles are stored on this computer as described
under [New and existing meshes](#new-and-existing-meshes).

#### 1. Choose the mesh

The settings page separates **SSH login** (editable username and password)
from **Web interface admin password**. The SSH username defaults to `radio`,
and the EUD connection type defaults to **Wired**. Choose **Show services and
addressing** to reveal the service options and **Network CIDR**. You can resize
the window or scroll the page. **Save settings as** stays in the footer.

Every node on one mesh needs the same **mesh name** and **mesh password** or they will not
see each other. **Generate** makes a strong one for you.

Choose **New mesh** to create a profile with a new CA. For each later card,
choose the profile and click **Select mesh**. If you edit a loaded profile,
**Next** offers to save the changes, use them for this flash only, or keep
editing. Invalid settings are marked beside their fields.

The **Network CIDR** field accepts notation such as `10.30.2.0/24`, not an address span such as `192.168.10.1-80`. It shows how many radios and EUDs fit as you type. What
each setting means is under [SETUP OPTIONS](#setup-options).

#### 2. Pick the board

![Choosing the board](../../docs/images/provisioning/flasher-1-board.png)

Choose **Compute Module 4** for the current reference build. The board type may differ
from node to node.

#### 3. Let it check this computer

![The prerequisites page with both tools found](../../docs/images/provisioning/flasher-2-prerequisites.png)

`rpi-imager` writes the card, and `rpiboot` makes a CM4's eMMC appear as a disk. Anything
missing has an **Install it** button that downloads and runs the official installer, so
there is nothing to go and find yourself. If a tool is already on this computer somewhere
unusual, **I have it...** lets you point at it once and the answer is remembered.

Nothing is downloaded until you ask for it, and **Next** stays greyed out until what is
needed is present.

#### 4. Review your own setup scripts

Anything in the `additional-scripts` folder is checked here before a card is touched, and
scripts are reported as **will run** or **BROKEN**, with the reason. Select
**Show ignored files and documentation** to include files marked **ignored**.
Scripts written in a Windows editor are corrected on the way in, and each
correction is named. Nothing is flashed while a file is broken.

Skip this page if the folder is empty, which is the normal case. See
[Additional setup scripts](additional-scripts/README.md).

#### 5. Choose the card

For a CM4, follow the three steps in order. The jumper goes on **before** power and USB,
not after. **Expose the eMMC** runs `rpiboot` in its own window so you can watch it, and
reports which disk appeared.

Disks are listed with their connection, device type, and contents. Fixed and
internal drives are hidden until you select **Show fixed / internal drives
(advanced)**, then listed in red. The disk you booted from is never shown.
Read the device type, size, and label before picking one. Use **Check again**
after connecting a card reader.

#### 6. Read the summary back

The summary includes the selected SSH username and its password as separate entries.

Everything that is about to be written, on one page. Nothing happens until you tick the
box naming the disk, which is the last point at which this can be stopped.

The card is then written by Raspberry Pi Imager in its own window, which takes a few
minutes and shows its own progress.

#### 7. Write down what it tells you

The finished page lists **SSH username**, **SSH password**, and **Web UI admin password** separately.

The generated passwords are shown here and **are not shown again**. Use **Save to a
file...** or **Copy** before closing the window.

**Flash another card** returns to the card list with the same settings, which is how to
build several nodes for one mesh in a row.

---

### Windows: the console script

`windows.ps1` starts the console engine from the selected release. The window
uses the same engine and produces the same image. Add `-Development` to test
the newest published build.

Windows blocks PowerShell scripts by default, which is what `Flash a Radio.cmd` exists to
get past, so running `windows.ps1` directly means dealing with that yourself.

#### 1. Open PowerShell as Administrator

Click Start, type `powershell`, then choose **Run as Administrator** from the panel on
the right. The window title must begin with **Administrator:**. If it does not, the
script refuses to run and tells you so.

![Choosing Run as Administrator from the Start menu](../../docs/images/provisioning/01-run-as-admin.png)

#### 2. Change to the folder you downloaded

```powershell
cd C:\Users\<your-username>\Downloads
```

![Changing to the download folder](../../docs/images/provisioning/02-open-folder.png)

#### 3. Allow the script to run

```powershell
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
Get-ChildItem -Recurse | Unblock-File
```

`Set-ExecutionPolicy` asks you to confirm and **the default answer is No**, so pressing
Enter leaves the script just as blocked. Answer **`A`** (Yes to All). It applies to this
window only and is forgotten when you close it.

![Allowing scripts to run in this window](../../docs/images/provisioning/03-allow-scripts.png)

#### 4. Start it

```powershell
.\windows.ps1
```

![Starting windows.ps1 and choosing the hardware platform](../../docs/images/provisioning/04-start-script.png)

Or, without changing any setting at all:

```powershell
powershell.exe -ExecutionPolicy Bypass -File .\windows.ps1
```

The exact errors you get if you skip any of this are listed under
[TROUBLESHOOTING](#troubleshooting).

#### 5. Answer the questions

For CM4 the script finds `rpiboot`, asks you to connect the module in USB-boot mode,
runs it for you, and reports which disk appeared so you can pick the right one:

![rpiboot running and the CM4 eMMC being detected](../../docs/images/provisioning/05-usb-boot-cm4.png)

#### 6. Confirm before anything is written

Nothing is written to the card until you type `yes` here. Check the device and size.
everything on that disk is erased.

![The final confirmation prompt](../../docs/images/provisioning/06-final-confirmation.png)

The script will:
1. Ask whether you are setting up a new mesh or provisioning a radio on an existing mesh
2. Ask you to select your hardware platform. Choose **CM4** for the current reference build.
3. Acquire the OS image (download automatically or use a local file)
4. Ask you to select the target device
5. Show a final confirmation before writing: **all data on the target will be erased**
6. Flash and configure the image

> **CM4 on Linux:** When you select CM4, the script prompts you to connect the module in
> USB-boot mode, then runs `rpiboot` automatically and detects the newly mounted eMMC
> device. CM4 is flashed through the Raspberry Pi (Pi 4) image path.

---

## Setup options

The script will ask the following questions. These can also be loaded from a saved config file.

### 1. EUD (End User Device) Connection Type

How EUDs connect to this mesh node:

- **Wired.** EUDs connect via Ethernet (or Ethernet-to-USB adapter). No Wi-Fi AP is broadcast. Both 2.4 and 5 GHz radios join the MANET mesh. Connecting the node to an internet-enabled network makes it a mesh gateway.
- **Wireless.** The node broadcasts a 5 GHz 802.11ax access point at low power (5 dBm) for EUDs to join. Connecting to an upstream network enables gateway mode. Wired EUDs also work.
- **Auto.** Behaves as Wireless until a wired EUD is detected, then stops broadcasting the AP. With Auto Channel Selection enabled, only a gateway broadcasts the AP. Without an internet uplink, the AP radio (normally 5 GHz) stays in the mesh.

The EUD AP SSID base is chosen here for Wireless or Auto mode and stays fixed
after flashing. Use the same base on every radio in a mesh. Each broadcast
name appends `-` and four node-specific hexadecimal digits. Node config shows
that full name read-only. The AP password can still be changed there. A
radio-setup rerun refuses a changed base name before touching radio files.
Wired-only flashing leaves the AP name empty and preserves that choice.

### 2. Install MediaMTX Server?

If yes, a MediaMTX streaming server will be elected to run somewhere on the mesh. Its reserved address ends in `.2` of your chosen network range (e.g. `10.30.1.2` on a `10.30.1.0/24` network).

### 3. Install Mumble Server?

If yes, a Mumble voice server will be available on the mesh at the address ending in `.3` (e.g. `10.30.1.3`). Note: Mumble integration is currently untested.

### 4. Enable mesh PTT voice?

Push-to-talk voice over the mesh, using a headset and PTT switch plugged into
the node itself, not a browser. Defaults to **yes** in both flashers, because
a node with an OpenVLM (C-Media CM108B) board fitted for the headset audio and
PTT switch is the normal build. Answer no for a node without one, which would
run the daemon to no purpose. A headset with a **dynamic**
microphone needs an external mic preamp between the element and the OpenVLM's
`MIC+`. The CM108B mic input is built for an electret and a dynamic element
sits at or below its own noise floor.

**Talk group is not asked here.** Every node is flashed on group 1, and the
operator changes it from the VOICE tab of the web UI. It is a per-radio
setting like the channel knob on a handheld, not a fleet-build decision, and
baking it into the image would mean reflashing to change channel.

This writes `voice=` and `voice_channel=1` to `/etc/mesh.conf`.
`mesh-voice.service` is enabled on every node regardless, but exits immediately
unless `voice=y`, so answering no here costs nothing, and turning voice on
later is a `mesh.conf` edit plus `systemctl start mesh-voice`.

### 5. Mesh SSID

The SSID all nodes use to form the MANET mesh.

### 6. Mesh SAE Key

The WPA3-SAE encryption key for the mesh. A key will be generated automatically if you leave this blank (recommended).

### 7. Network CIDR Block

The IPv4 network range for the mesh (e.g. `10.30.1.0/24`). Node addresses, EUD DHCP ranges, and service addresses are all allocated from this block.

### 8. Max EUDs per Node

The maximum number of end-user devices each node will serve. This controls DHCP pool sizing.

### 9. Regulatory Domain

Your country code for Wi-Fi regulatory compliance (e.g. `US`, `GB`, `AU`). A matching HaLow regulatory region is derived from this automatically. See **Radio hardware** above for the EU band caveat (EU nodes need the USB MM8108).

### 10. Auto Channel Selection

If enabled, nodes negotiate channel selection automatically. If disabled, a fixed channel is used. Wireless EUD mode always uses fixed channels. Auto EUD mode supports it: the AP runs only while the node is a gateway.

### 11. SSH login and web admin password

- **SSH username.** The Linux login account created on the radio. Defaults to
  `radio`, and can be changed in either flasher. Use 1–32 lowercase letters,
  digits, underscores, or hyphens, starting with a letter or underscore. `root`
  and `nobody` are reserved, and existing system accounts cannot be used.
- **SSH password.** Password for that username. The default remains `radio`.
  For example, if you choose username `operator`, connect with
  `ssh operator@<radio-address>` and enter your chosen SSH password.
- **Web interface admin password.** Gates the management UI at `http://<node>/manage`. Stored
  as `admin_password` in `/etc/mesh.conf`. The status page at `http://<node>/`
  needs no password. Everything that can change this node or the mesh does.

### 12. Additional setup scripts (not prompted)

Files placed in `additional-scripts/` are embedded in the image and run **once
as root on the node, after setup completes**. The flasher does not prompt for
this: it validates the contents of the directory and reports what will be
embedded before writing to the card.

The directory is intended for site-specific configuration outside the scope of
the mesh build: static routes, organization SSH keys, additional packages, or
a site daemon.

```
   10-site-routes.sh                    ok    bash -n clean
   20-org-ssh-keys.sh                   ok    bash -n clean
   README.md                            SKIP  no #! on line 1
```

Scripts may be written in any language a node provides (bash, dash, python3,
perl, lua, or awk), selected by the shebang. Other interpreters must be
installed by an earlier script. Scripts run in filename order, each with a
300 s limit. Failures are reported
on the login banner and never mark the node unprovisioned. The full rules,
including the handling of data files and the reason secrets must not be placed
here, are in
[additional-scripts/README.md](additional-scripts/README.md).

---

## First boot

Insert the storage media, connect Ethernet, and power on the node. What happens next depends on the hardware:

### Raspberry Pi (all models including CM4)

The `firstrun.sh` script runs on the very first boot (injected by `rpi-imager`). It:

1. Disables the default Raspberry Pi setup wizard
2. Creates the selected SSH user account (default `radio`)
3. Enables SSH
4. Creates and enables a `mesh-provision` systemd service for the next stage

After a reboot, `provision-mesh.sh` runs once network is available. It:

1. Waits for installation resources over HTTP/HTTPS (up to 5 minutes), unless the card carries everything for [offline setup](#offline-setup)
2. Downloads the kernel and mesh orchestration tools, or takes them from the card
3. Sets the Wi-Fi regulatory domain
4. Calculates a unique hostname from the node's MAC address
5. Installs required packages (`batctl`, `wpa_supplicant`, etc.)
6. Configures network interfaces, mesh settings, and DHCP
7. Disables itself and reboots into the final mesh configuration

The full process takes a few minutes (up to ten with slow internet) and involves two reboots.

The two onboard LEDs report the outcome once it is done, so you can tell a
finished node from a failed one without logging in:

| LEDs | Meaning |
|---|---|
| Green heartbeat, red off | Provisioned and ready |
| Red heartbeat, green solid | Provisioning did not complete |

Red means the same thing the login banner does. Reconnect Ethernet and reboot,
and the node retries on its own. The pattern is set on every boot from the
recorded result, so it stays put until the status actually changes.

The first network wait uses HTTP requests to Debian and the selected GitHub
downloads. It works on networks that block ping. While waiting, the power LED
blinks quickly. If the resources remain unreachable for five minutes, setup
records `bootstrap-network` as incomplete and shows red heartbeat/green solid
where those LEDs exist. The SSH banner lists the unreachable resources and
the log path, even before the MANET archive is installed. Restore access and
reboot to retry without reflashing, or run
`sudo systemctl restart mesh-provision.service`. Later radio-setup failures
retain their existing `sudo radio-setup.sh` retry instruction.

### Rock 3A

The provisioning script and all configuration are embedded directly into the Armbian image during flashing. No `rpi-imager` first-run injection is involved.

On first boot, a `mesh-provision` systemd service (triggered by the presence of a `/root/.mesh-not-provisioned` flag file) runs `provision-mesh.sh`. The selected SSH user account is pre-created during image preparation, so there is no interactive setup wizard to bypass.

The provisioning script:

1. Uses the same bounded HTTP/HTTPS installation-resource wait as Raspberry Pi
2. Installs required packages
3. Configures interfaces and mesh settings
4. Removes the trigger flag file and reboots

After the reboot, radio setup completes the remaining configuration. Keep
Ethernet and power connected through any interface-rename reboots until the
completion verdict appears.

---

## Final setup: `radio-setup.sh`

`radio-setup.sh` is the last provisioning stage and does most of the node-specific radio and service configuration. The earlier stages enable it to run once on the following boot (via `radio-setup-run-once.service`, after a short delay). By then the wireless drivers have loaded and the radio interfaces actually exist, which is what this stage depends on. It is the "final mesh configuration" the boot flow above reboots into, and runs on both the Raspberry Pi / CM4 and Rock 3A platforms.

It performs:

- **Interface detection and naming.** Waits for the wireless PHYs to appear, classifies each interface as 2.4 GHz mesh, 5 GHz mesh, HaLow, or non-mesh (EUD AP), and writes MAC-keyed `.link` files. Before networking starts on later boots, `manet-radio-names.service` resolves occupied-name collisions that udev cannot handle, preserving the assigned roles when driver enumeration changes. If an interface still needs renaming, setup keeps the same first-boot unit enabled and reboots once, so it retries against the final names. A process lock prevents concurrent setup runs from changing configuration or provisioning state.
- **Per-interface supplicant configs.** Writes `wpa_supplicant` mesh-point / SAE configs for the 2.4 and 5 GHz radios and `wpa_supplicant_s1g` (S1G) configs for the HaLow interface, along with the matching `systemd-networkd` link/network files.
- **HaLow / Morse setup.** Enables the mesh radio power request (30 dBm on every mesh radio), writes `/etc/modprobe.d/morse.conf` and the `cfg80211` regulatory domain (including EU handling), and ensures the SPI overlay, Morse power/reset GPIOs, and CM4 `pcie-32bit-dma` settings are present in `config.txt`.
- **Core services.** Enables and starts the mesh stack (`alfred`, BATMAN-adv (`batman-enslave`), `node-manager`, and `radvd`) plus support services for LED/button handling, SSH recovery, cloned-identity reset, the boot lobby channels, and time synchronization. `one-shot-time-sync.service` owns chrony: verified GPS/uplink sources keep it running, while mesh clients stop polling between brief refreshes about every six hours.
- **ATAK.** Installs, enables, and starts `manet-atak.service` on every node. Generated `mesh.conf` files document `atak=y`; an absent setting also means enabled. Set `atak=n` and restart the service to opt out. The positioning unit ships without being enabled. See [phone setup](../../README.md#atak-phones).
- **Optional services.** Brings up MediaMTX and Mumble when selected. `gpsd` and `gps-reader.service` support an optional GPS; the time service uses chrony `SHM 0` when a current fix is available. A USB receiver is picked up whenever it is plugged in. On a CM4, first boot also frees the primary UART (GPIO14/15, with pulse per second on GPIO18) by turning off Bluetooth and the serial console, and this stage hands that port to `gpsd` when a receiver is sending NMEA on it. A carrier board with a built-in receiver on those pins needs no extra setup.
- **Identity and web UI.** Derives the hostname from the node's MAC (`mesh-XXXX`) and starts the web server (`mesh-status.py`) on port 80: open status page at `/`, password-gated management UI at `/manage`. Also advertises the node as `manet.local` over mDNS on the EUD-facing interface only.
- **OS footprint.** On Raspberry Pi OS Trixie running the MANET kernel, removes the unused build tools, kernel headers, desktop GPS clients, camera utilities, desktop storage/modem/Bluetooth daemons, and stock swap machinery. GPS uses the command-line `gpsd-tools` package. Runtime libraries, radio firmware, kernel images, audio/video, diagnostics, user files, and logs are retained. The inactive stock `/var/swap` and downloaded APT package cache are removed after the package transaction succeeds.

When it finishes, and after any pending interface rename has settled, it disables its own run-once service, marks the node provisioned, and brings the mesh up by restarting `systemd-networkd`, the supplicants, `node-manager`, BATMAN-adv, and `alfred`. Output is logged to `/var/log/radio-setup.log`.

Finally, on a run that reaches this point with no recorded failures, it starts
`manet-user-scripts.service`, which runs the operator scripts embedded from
`additional-scripts/`. The unit is started with `--no-block` so that operator
code cannot delay the completion of provisioning, and its conditions restrict
it to a single run. Output is written to `/var/log/manet-user-scripts.log`.

The OS cleanup runs before operator scripts and records completion in
`/var/lib/manet-os-cleanup/complete`, so subsequent setup runs preserve software
added by the operator. Package selections and the removal plan are saved in that
directory. To preview an existing node, run
`sudo python3 /usr/local/bin/manet-os-cleanup.py`; add `--apply` to perform the
cleanup. An explicit `--force` reapplies a previously completed cleanup. Active
swap or a nonempty `dpkg --audit` stops cleanup without removing packages.
Tools updates carry this helper but do not automatically run it.

The current marker is profile **2**. An existing profile 1 marker allows one
upgrade on the next setup or explicit `--apply`; no `--force` is required.
Profile 2 removes PulseAudio/rtkit, stops their active units and the unused
per-user D-Bus units (including logged-in users), and masks their automatic
activation. It retains `dbus-user-session` because removing it would also remove
the GStreamer good plugins through their dependencies. ALSA voice, system D-Bus, normal login/user managers, polkit, and
credential-agent sockets remain available. It masks the global supplicant only,
retaining the per-radio instances, and disables unused maintenance/console units.
Cron is retained if local jobs need review; e2scrub is retained with LVM.
Both templates omit the removed audio packages and explicitly install ALSA.
The cleanup directory also records the enabled-unit inventory, per-unit reasons,
and an append-only action log for each attempt. Unknown enabled units are left
for review. The detailed audit is in `docs/node-tools-internals.md`.

---

## Default credentials

| Account | Username | Default Password |
|---------|----------|-----------------|
| SSH / radio user | `radio` | Set during provisioning |
| Armbian root (Rock 3A) | `root` | `1234` (Armbian default, change this) |

---

## Troubleshooting

### Windows: the script will not start

**Everything in this section is about running `windows.ps1` by hand.**
[`Flash a Radio.cmd`](#windows-step-by-step) exists to deal with all of it for you, so if
you have hit one of these, that is the shorter road.

**`... cannot be loaded because running scripts is disabled on this system`**

Windows' execution policy is blocking PowerShell scripts. In an **Administrator** PowerShell
window, in the `provisioning` folder:

```powershell
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
.\windows.ps1
```

`Set-ExecutionPolicy` asks you to confirm and **the default answer is No**, so pressing
Enter leaves the script just as blocked. Answer **`A`** (Yes to All). It applies to the
current window only and is forgotten when you close it.

**`... is not digitally signed. You cannot run this script on the current system.`**

Different cause, different fix. Windows tags files that came from the internet (most
often because the repository was downloaded as a `.zip`) and keeps blocking them even
once scripts are allowed. Clear the tag, in the `provisioning` folder:

```powershell
Get-ChildItem -Recurse | Unblock-File
.\windows.ps1
```

**`The script ... cannot be run because it contains a "#requires" statement for running as Administrator`**

The PowerShell window is not elevated. Close it and reopen with right-click on the Start
button, then *Terminal (Admin)* or *Windows PowerShell (Admin)*.

### Provisioning

**Provisioning logs (Raspberry Pi):**
- Phase 1 (firstrun): `/boot/firmware/firstrun.log`
- Phase 2 (mesh provisioning): `/boot/firmware/provision.log`
- Radio setup: `/var/log/radio-setup.log`
- Operator setup scripts: `/var/log/manet-user-scripts.log`

**Provisioning logs (Rock 3A):**
- `/var/log/mesh-provision.log`
- `/var/log/radio-setup.log`

These logs trace every command, but tracing is switched off wherever the mesh
key, hotspot key, or passwords are handled, so the logs are safe to share.
Logs from releases before 0.558 contain them.

**Radios misbehaving: check power first.** A HaLow card that stops answering, a Wi-Fi
interface that will not associate, or a board that resets with nothing in the log are all
symptoms of an inadequate supply, not a software fault. The node reports this
itself, on the SSH login banner and on the web status page:

![Under-voltage warning on the SSH login banner](../../docs/images/webui/login-banner-undervoltage.png)

`manet-power-status.sh` on the node prints the same thing on demand, and
`vcgencmd get_throttled` gives the raw value (`0x0` is clean, bit 0 set means it is
under-volting right now, and bits 16 and up mean it has happened since boot). Check the PSU
and the cable before suspecting the software.

**Node hasn't provisioned after 10 minutes:** Check that Ethernet is connected and has a working internet connection. The provisioning script waits up to 5 minutes for connectivity before timing out.
