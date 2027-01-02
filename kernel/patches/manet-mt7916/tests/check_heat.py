#!/usr/bin/env python3
"""Exercise applied heat.c and EEPROM load with mocked WM 20240823172741."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile

driver = Path(sys.argv[1]) / 'drivers/net/wireless/mediatek/mt76/mt7915'
heat = (driver / 'heat.c').read_text()
mcu = (driver / 'mcu.c').read_text()
header = (driver / 'mcu.h').read_text()
load = mcu[mcu.index('int mt7915_mcu_set_eeprom('):mcu.index('int mt7915_mcu_get_eeprom(')]
wire = header[header.index('struct mt7915_mcu_eeprom {'):header.index('struct mt7915_mcu_phy_rx_info {')]

head = r'''
#include <assert.h>
#include <endian.h>
#include <errno.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
typedef uint8_t u8;
typedef uint16_t __le16;
typedef uint32_t u32, __le32;
#define __packed __attribute__((packed))
#define cpu_to_le32 htole32
#define le32_to_cpu le32toh
#define BIT(n) (1u << (n))
#define GENMASK(h,l) ((~0u << (l)) & (~0u >> (31-(h))))
#define BUILD_BUG_ON(x) _Static_assert(!(x), #x)
#define round_down(x,y) ((x) & ~((y)-1))
#define MCU_EXT_CMD(x) (0xed | (CMD_##x << 8))
#define MCU_EXT_QUERY(x) (MCU_EXT_CMD(x) | BIT(16))
#define CMD_EFUSE_BUFFER_MODE 0x21
#define CMD_EFUSE_ACCESS 0x01
#define dev_warn(...) ((void)warnings++)
enum { EE_MODE_EFUSE, EE_MODE_BUFFER, EE_FORMAT_WHOLE = 1 };
struct mt7915_dev { bool half_wm_compatible, flash_mode; struct { struct { u8 *data; } eeprom; } mt76; };
struct sk_buff { u8 *data; size_t len; };
static const void *memchr_inv(const u8 *p, int c, size_t n) {
    for (; n; n--, p++) if (*p != c) return p;
    return NULL;
}
'''

mock = r'''
_Static_assert(sizeof(struct mt7915_mcu_eeprom_info) == 24, "eFuse payload");
_Static_assert(offsetof(struct mt7915_mcu_eeprom_info, addr) == 0, "address");
_Static_assert(offsetof(struct mt7915_mcu_eeprom_info, valid) == 4, "valid");
_Static_assert(offsetof(struct mt7915_mcu_eeprom_info, data) == 8, "data");
static u8 ee[4096], wm[4096];
static struct mt7915_dev dev = { .half_wm_compatible = true, .mt76.eeprom.data = ee };
static int loads, calls, reads, warnings, load_error, fail_at;
static enum { TRANSPORT, INVALID, SHORT, WRONG_ADDR } fault;
static struct sk_buff packet;

static int reload(bool flash) {
    assert(flash == dev.flash_mode && !loads && !calls);
    loads++;
    memcpy(wm, ee, sizeof wm);
    return load_error;
}
#define mt7915_mcu_set_eeprom_flash(d) reload(true)
static int mt76_mcu_send_msg(void *d, int cmd, const void *p, int len, bool wait) {
    assert(cmd == 0x21ed && wait && len == 4);
    assert(!memcmp(p, (u8[]){0, 1, 0, 0}, 4));
    return reload(false);
}
static void dev_kfree_skb(struct sk_buff *s) {
    assert(s == &packet && s->data);
    s->data = NULL;
}

/* e00b11fc. The driver has pulled the 36-byte RX header. Only reads
 * return data. A bad acknowledgement can follow a successful RAM copy. */
static int mt76_mcu_send_and_get_msg(void *d, int cmd, const void *p, int len,
                                     bool wait, struct sk_buff **out) {
    static const u32 addr[] = {0x190, 0x9a0, 0x540, 0x550, 0x560, 0x540, 0x550, 0x560};
    static struct mt7915_mcu_eeprom_info res;
    const struct mt7915_mcu_eeprom_info *req = p;
    assert(loads == 1 && !load_error && !packet.data);
    assert(dev.half_wm_compatible);
    assert(cmd == 0x101ed && wait && len == 24 && out); /* QUERY, never SET */
    assert(reads + calls < 8 && le32_to_cpu(req->addr) == addr[reads + calls]);
    u32 off = addr[reads + calls++];
    bool store = reads + calls > 5, fail = calls == fail_at;
    assert(le32_to_cpu(req->valid) == (store ? 7 : 0));
    if (!store) assert(!memcmp(req->data, (u8[16]){0}, 16));
    if (fail && fault == TRANSPORT) return -EIO;

    res.addr = cpu_to_le32(fail && fault == WRONG_ADDR ? off + 0x10000 : off);
    res.valid = cpu_to_le32(!(fail && fault == INVALID));
    memset(res.data, 0xa5, 16);
    if (!store) memcpy(res.data, ee + off, 16);
    else if (res.valid) memcpy(wm + off, req->data, 16);
    packet.data = (u8 *)&res;
    packet.len = fail && fault == SHORT ? 23 : 24;
    *out = &packet;
    return 0;
}
'''
body = r'''
/* e00acb50 then e00ac894. Row 7's threshold is byte 9 even if byte 7
 * is invalid. Equality continues in the same direction on both scans. */
static int wm_row(const u8 *p, u8 raw) {
    int dir = raw < p[9] ? -1 : 1, row = 7;
    for (int i = 7 + dir; i >= 0 && i < 15; i += dir) {
        u8 b = p[i < 7 ? i : i + 2];
        if (b == 0x7f) continue;
        u8 threshold = b + p[9] - p[7];
        if (dir * (threshold - raw) > 0) return i - dir;
        row = i;
    }
    return row;
}

static void run(int expected) {
    if (expected) expected -= reads;
    loads = calls = warnings = 0;
    assert(mt7915_mcu_set_eeprom(&dev) == load_error);
    assert(loads == 1 && calls == expected && !packet.data);
    assert(warnings == !!fail_at);
    if (reads + calls <= 5) assert(!memcmp(ee, wm, sizeof ee));
    assert(!memcmp(ee, wm, 0x541));
    assert(!memcmp(ee + 0x563, wm + 0x563, sizeof ee - 0x563));
}

static int expected_row(int band, int raw, int start) {
    if (raw >= 125) return 14;
    int steps = raw <= start ? 0 : raw > start + 6 ? 6 : raw - start;
    return band * 7 + steps;
}

static void check_rows(int start, bool change_2g, bool change_5g) {
    run(change_2g || change_5g ? 8 : 5);
    for (int band = 0; band < 2; band++) {
        int off = band ? 0x552 : 0x541;
        const u8 *p = wm + off;
        if (!(band ? change_5g : change_2g)) {
            assert(!memcmp(p, ee + off, 17));
            continue;
        }
        assert(p[9] == (band ? 0 : 125));
        if (band) assert(!memcmp(p, ee + off, 9));
        else {
            assert(!memcmp(p + 6, ee + off + 6, 3));
            assert(!memcmp(p + 10, ee + off + 10, 7));
        }
        assert(!memchr(p, 0x7f, 17));
        for (int raw = 0; raw <= 255; raw++)
            assert(wm_row(p, raw) == expected_row(band, raw, start));
    }
}

static void sweep(int start) {
    check_rows(start, true, true);
    int offset = ee[0x9a8] & 128 ? ee[0x9a8] & 127 : 54;
    int b = ee[0x9a9], s = ee[0x9a7];
    u8 base = 28 + (b & 128 ? (b & 63) * (b & 64 ? -1 : 1) : 0);
    /* e005803e and e00b8380 convert Celsius setpoints. The periodic
     * reader e00aca6a takes the unclamped raw byte tested above. */
    const int nominal[] = {182, 189, 210};
    for (int i = 0; i < 3; i++) {
        int slope = nominal[i] + (s & 128 ? (s & 15) * (s & 16 ? -1 : 1) : 0);
        for (int t = -40; t <= 125; t++) {
            u8 raw = offset + (t - base) * 100 / slope;
            raw = raw < 9 ? 9 : raw > 118 ? 118 : raw;
            assert(wm_row(wm + 0x541, raw) == expected_row(0, raw, start));
            assert(wm_row(wm + 0x552, raw) == expected_row(1, raw, start));
        }
    }
}

/* In flash mode the driver's own image is the source: three copies, no read */
static void all(bool flash) {
    dev.flash_mode = flash;
    reads = flash ? 5 : 0;
    for (int i = 0; i < 4096; i++) ee[i] = (u8)(i * 23);
    memset(ee + 0x541, 0, 34);
    memset(ee + 0x9a7, 0, 3);
    ee[0x197] = 0;
    ee[0x54a] = 63;
    dev.half_wm_compatible = false;
    run(0);
    dev.half_wm_compatible = true;
    load_error = -EIO;
    run(0);
    load_error = 0;

    /* Stop at the first failure. Copies already acknowledged remain in RAM. */
    for (fault = TRANSPORT; fault <= WRONG_ADDR; fault++) {
        for (fail_at = 1; fail_at <= 8 - reads; fail_at++) {
            run(reads + fail_at);
            if (reads + fail_at > 5 && (fault == TRANSPORT || fault == INVALID)) {
                int off = 0x540 + (reads + fail_at - 6) * 16;
                assert(!memcmp(wm + off, ee + off, 0x570 - off));
            }
        }
    }
    fail_at = 0;
    sweep(78);
    for (int mode = 0; mode < 256; mode++) {
        ee[0x197] = mode;
        check_rows(78, !(mode & BIT(3)), !(mode & BIT(5)));
    }
    ee[0x197] = 0;
    for (int i = 0; i < 34; i++) {
        u8 *p = ee + 0x541 + i, save = *p;
        *p = 0x7f;
        check_rows(78, i >= 17 || i == 9, i < 17 || i == 26);
        *p = save;
    }
    ee[0x541] = ee[0x552] = 1;
    check_rows(78, false, false);
    ee[0x541] = ee[0x552] = 0;

    ee[0x9a7] = 0x8f;
    sweep(77);
    ee[0x9a7] = 0x9f;
    sweep(80);
    ee[0x9a7] = 0;
    ee[0x9a8] = 0xd0;
    sweep(104);
    ee[0x9a8] = 0;
    ee[0x9a9] = 0xdc;
    sweep(92);
    ee[0x9a9] = 0xdd; /* driver base -1, WM base 255 */
    check_rows(0, false, false);
    ee[0x9a9] = 0xb4; /* base 80 makes start equal to offset */
    for (int offset = 0; offset <= 127; offset++) {
        ee[0x9a8] = 128 + offset;
        if (offset > 0 && offset <= 118) sweep(offset);
        else check_rows(0, false, false);
    }
}

int main(void) {
    all(false);
    all(true);
    puts("PASS: heat queries, reply checks, preservation, calibration and WM rows");
}
'''
with tempfile.TemporaryDirectory(prefix='mt7915-heat-') as tmp:
    exe = Path(tmp) / 'heat'
    code = '\n'.join(line for line in heat.splitlines() if not line.startswith('#include'))
    source = '\n'.join((head, wire, mock, code, load, body))
    subprocess.run(['cc', '-Wall', '-Werror', '-fsanitize=address,undefined',
                    '-fno-sanitize-recover=all', '-no-pie', '-x', 'c', '-', '-o', exe],
                   input=source, text=True, check=True)
    subprocess.run([exe], check=True, env=dict(os.environ, ASAN_OPTIONS='detect_leaks=0'))
