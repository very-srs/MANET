#!/usr/bin/env python3
"""Execute FTM probe/status helpers extracted from the combined driver."""
import os
from pathlib import Path
import subprocess
import sys

driver = Path(sys.argv[1]) / 'drivers/net/wireless/mediatek/mt76/mt7915'
output = Path(sys.argv[2])
mac = (driver / 'mac.c').read_text()
start = mac.index('static void mt7915_mac_add_txs_skb(')
status = mac[start:mac.index('\nstatic void mt7915_mac_add_txs(', start)]
flags = '\n'.join(line for line in mac.splitlines() if line.startswith('#define MT7915_TX_CB_'))
header = (driver / 'mt7915.h').read_text()
start = header.index('enum mt7915_reach_how {')
reach = header[start:header.index('};', start) + 2]
start = mac.index('static bool mt7915_tmr_selected(')
# Stop at the probe helper, before the unrelated packet-number helper.
txwi_start = mac.index('static void mt7915_tmr_probe_txwi(', start)
txwi = mac[start:mac.index('\n}', txwi_start) + 2]
probe = (driver / 'tmr.c').read_text()
start = probe.index('#define MT7915_TMR_PROBE_SKIPPED ')
helpers = probe[start:probe.index('\nstruct mt7915_tmr_lookup', start)]
start = probe.index('static ssize_t mt7915_tmr_probe_write(')
io = probe[start:probe.index('\nconst struct file_operations', start)]
template = Path(__file__).resolve().parents[2] / 'mt76-ftm/timing_test.c'
# Only the ordinary rate fill is expected for non-FTM frames in this test.
callbacks = r'''
#define GENMASK(h,l) ((~0u<<(l))&(~0u>>(31-(h))))
#define FIELD_GET(mask,v) le32_get_bits(v,mask)
#define MT_TXS0_QUEUE_TIMEOUT BIT(18)
#define mt7915_fill_txs mt76_connac2_mac_fill_txs
struct mt7915_vif { struct mt7915_phy *phy; };
struct mt7915_sta { struct mt76_wcid wcid; struct mt7915_vif *vif; };
static bool mt7915_align_ready(struct mt7915_phy *phy) { assert(false); }
static void mt7915_test_status(struct mt7915_dev *dev, struct mt7915_sta *sta,
                               u32 generation, bool ack) { assert(false); }
static void mt7915_reach_status(struct mt7915_dev *dev, struct mt7915_sta *sta, u8 how,
                                bool ack, u32 generation) { assert(false); }
static void mt7915_streams_status(struct mt7915_dev *dev, struct mt7915_sta *sta, u32 status,
                                  u32 generation) { assert(false); }
struct ieee80211_sta;
#define container_of(ptr, type, member) ((type *)(void *)(ptr))
static void mt7915_power_tx_status(struct mt7915_dev *dev, struct ieee80211_sta *sta,
				   struct sk_buff *skb, __le32 *txs) {}
'''
harness = template.read_text().replace('struct mt76_wcid { int unused; };', '''
typedef uint32_t u32;
struct mt76_wcid { bool sta; };
struct mt76_tx_cb { u8 flags; u32 rate_generation; };
''').replace('struct { u8 flags; } cb;', 'struct mt76_tx_cb cb;')
harness = harness.replace('/* DRIVER_HELPERS */', '\n'.join((flags, reach, callbacks, status)))
harness = harness.replace('/* PROBE_HELPERS */', txwi + '\n' + helpers + io)
source, exe = output / 'timing_test.c', output / 'timing_test'
source.write_text(harness)
subprocess.run(['cc', '-std=gnu11', '-Wall', '-Werror', '-Wno-unused-parameter',
                '-fsanitize=address,undefined', '-fno-pie', '-no-pie',
                '-o', str(exe), str(source)], check=True)
# As in the other host harnesses, allow execution under a tracer.
env = os.environ.copy()
env.setdefault('ASAN_OPTIONS', 'detect_leaks=0')
subprocess.run([str(exe)], check=True, env=env)
