# Shared AP following a DFS station

This opt-in feature pairs cfg80211 with hostapd 2.10. An explicitly requested,
non-MLO 20 MHz AP on `mt7915e` can follow an associated ordinary BSS station on
the same wiphy without local CAC or radar detection. The upstream master owns
that work. The regulatory database stays unchanged.

The kernel side is `0003-dfs-follow-ap.patch` in the
[release series](../manet-mt7916/README.md). `test_kernel.py` is its host check
and runs as part of that series' `test_apply.py`.

## Enablement and scope

Load cfg80211 with `dfs_follow_ap_v1=1`. The parameter defaults off and is
read-only after loading. Its readable sysfs value is the runtime capability
contract. The driver name restriction keeps the option away from HaLow and
unrelated adapters without changing mt76 or advertising the upstream P2P-only
DFS_CONCURRENT extension. The existing BSS-STA/same-channel-or-subchannel
predicate remains intact. P2P clients cannot support a follower.

Patched hostapd must also request `dfs_follow_station=1`. It verifies the
loaded kernel parameter and sends private bit 31 in
`NL80211_ATTR_AP_SETTINGS_FLAGS` (attribute 309). This is a private protocol
for the pinned builds, not an upstream UAPI assignment. Kernel admission
checks the association again under the wiphy mutex. Missing support,
unavailable/disabled channels, an absent station, MLO, wider AP operation or
an upstream CSA in progress reject the request. A normal START_AP uses the
original DFS checks even if a station is associated. No channel flags or
DFS availability states are manufactured.

Follower admission rejects an existing beaconing role on the PHY. Additional
AP starts while a follower runs are rejected. This limits detector ownership
to the supported single-AP topology. The
intended topology is one shared AP and one station on the 5 GHz PHY.
mac80211 sees zero DFS requirement for the follower, sets
`link->radar_required=false`, and does not impose its radar-required scan
restriction. An ordinary standalone DFS AP still uses CAC/radar detection.
The original GO feature and regulatory-flag gates are unchanged.

## Revocation and channel moves

The existing regulatory path is not GO-only: `reg_wdev_chan_valid()` checks
ordinary APs, and `cfg80211_leave()` calls `cfg80211_stop_ap()` for both AP
and GO. However, `reg_check_channels()` has a 60000 ms grace period and an
AVAILABLE channel can still be valid without the station. Neither is enough
for an AP which started without its own detector.

Private cfg80211 records track follower APs independently of DFS state.
BSS release, station channel checks and interface removal revalidate those
records and synchronously call `cfg80211_stop_ap(..., notify=true)` when
support disappears. A successful stop removes the record. The mt7915
mac80211 stop path clears beacons/probe responses, flushes stations and
releases the AP channel context. A reported driver stop failure retains the
record for another check and logs a warning. The supported mac80211 stop
path returns success when a beacon exists. Driver/firmware failures are not
an RF cessation guarantee.

At a station CSA-start notification, the kernel stops followers and blocks
follower starts during the countdown. At CSA completion it updates the BSS
and permits a start on the new channel. A disconnect also clears the CSA
block. A CSA that instead causes station loss uses the same reconnect path.
The controller restarts the shared AP after the station is associated on its
new live channel. Local follower CSA is rejected; the controller uses an AP
restart for moves involving DFS and retains CSA for non-DFS moves. This
interrupts downstream clients. The upstream master's radar-driven CSA uses
the same stop/move/restart sequence. A local radar event makes patched
hostapd disable a follower instead of independently choosing another channel.

Revocation begins when the kernel receives the station event. It does not
claim instantaneous detection of RF disappearance, a hard real-time bound,
or firmware behavior verified by the C harness.

## Hostapd

The companion series is in [hostapd/](hostapd/). Hostapd 2.10's
`hostapd_is_dfs_required()` consults its radar channel flags and `ieee80211h`.
Startup also calls `hostapd_handle_dfs()` separately. Setting
`ieee80211h=0` alone disables radar channels in `hostapd_get_hw_features()`.

The shared config therefore keeps `ieee80211h=1` and adds the explicit
follower option. That option bypasses both local DFS entry points and sends
frequency plus follower intent together in START_AP. It skips the earlier
SET_WIPHY channel preset, whose ordinary DFS check would reject a usable
DFS channel before START_AP. The kernel remains the final admission gate.
STATUS reports `dfs_follow_station=1` from the running process. The controller
uses that value, rather than assuming a rewritten config is already active.
All other AP configs omit the private option and retain normal DFS handling.

Build with a hostapd 2.10 source tree and the usual compiler, OpenSSL and
libnl development libraries:

```sh
kernel/patches/dfs-follow-ap/hostapd/build.sh /path/to/hostapd-2.10 /tmp/hostapd-follow
```

`CC`, `PKG_CONFIG`, `CFLAGS_EXTRA`, `LIBS_EXTRA` and `JOBS` support cross
builds. The result is separate from the installed hostapd.

The second patch, `0002-hostapd-announce-cleared-radar-channels.patch`,
serves the AP beside the mesh, which is not a follower. Stock hostapd
answers `CHAN_SWITCH` to a radar channel with its own channel selection and
CAC. The patch treats a 20 MHz radar channel as an ordinary announced move
when the driver reports it as cleared, and the kernel checks the clearance
again. A repeated request for a move that is announced or already done
returns OK, except when it forbids data and the announced one does not. A
request with the word `cleared` fails if the channel is not cleared, and never
starts a CAC. STATUS reports `csa_dfs_available=1`, which the controller
requires before it asks for such a move.

Releases carry both patches in a native rebuild of the Debian 13 `hostapd`
package, version `2.10-24+manet2`. See
[release userland inputs](../../../MANET/packaging/README.md).
