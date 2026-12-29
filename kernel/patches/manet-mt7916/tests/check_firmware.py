#!/usr/bin/env python3
"""Exercise the actual mt7915 MCU filename macros for both PCI chips."""
from pathlib import Path
import subprocess
import sys
import tempfile

driver = Path(sys.argv[1]) / 'drivers/net/wireless/mediatek/mt76/mt7915'
header = (driver / 'mt7915.h').read_text()
source = (driver / 'mcu.c').read_text()
names = header[header.index('#define MT7915_FIRMWARE_WA'):header.index('#define MT7915_EEPROM_DEFAULT')]
selector = source[source.index('#define fw_name('):source.index('#define MCU_PATCH_ADDRESS')]
program = r'''
#include <assert.h>
#include <stdbool.h>
#include <string.h>
struct device { unsigned mt76; bool adie; };
#define mt76_chip(p) (*(p))
#define mt7915_check_adie(d, unused) ((d)->adie)
''' + names + selector + r'''
#define CHECK(chip) do { \
    assert(!strcmp(fw_name_var(dev, ROM_PATCH), "mediatek/mt" #chip "_rom_patch.bin")); \
    assert(!strcmp(fw_name_var(dev, FIRMWARE_WM), "mediatek/mt" #chip "_wm.bin")); \
    assert(!strcmp(fw_name(dev, FIRMWARE_WA), "mediatek/mt" #chip "_wa.bin")); \
} while (0)

int main(void)
{
    struct device radio, *dev = &radio;
    for (int i = 0; i < 2; i++) {
        dev->adie = i;
        dev->mt76 = 0x7915;
        CHECK(7915);
        dev->mt76 = 0x7906;
        CHECK(7916);
    }
}
'''
with tempfile.TemporaryDirectory() as temp:
    binary = Path(temp) / 'firmware'
    subprocess.run(['cc', '-std=gnu11', '-Wall', '-Werror', '-x', 'c', '-', '-o', binary],
                   input=program, text=True, check=True)
    subprocess.run([binary], check=True)
