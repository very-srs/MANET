#!/usr/bin/env python3
"""Execute hostapd's actual DFS entry points with synthetic channel state."""
from pathlib import Path
import subprocess
import sys
import tempfile

src = (Path(sys.argv[1]) / 'src/ap/dfs.c').read_text()
def function(name):
    start = src.index('int ' + name + '(')
    end = src.index('\n}\n', start) + 3
    return src[start:end]
head = r'''
#include <assert.h>
#include <stdbool.h>
#include <stdio.h>
typedef unsigned char u8;
#define WPA_DRIVER_FLAGS_DFS_OFFLOAD 1
#define HOSTAPD_MODE_IEEE80211A 1
#define MSG_DEBUG 0
#define MSG_ERROR 0
#define MSG_INFO 0
#define HAPD_IFACE_DFS 1
#define DFS_EVENT_CAC_START "CAC"
#define wpa_printf(...) ((void)0)
#define wpa_msg(...) ((void)0)
#define is_6ghz_freq(f) ((f)>5900)
struct config {int dfs_follow_station,ieee80211h,channel,secondary_channel,hw_mode;
 int ieee80211n,ieee80211ac,ieee80211ax;};
struct mode {int mode;};
struct hostapd_channel_data {int freq,chan;};
struct hostapd_iface {struct config *conf;struct mode *current_mode;
 int freq,cac_started,dfs_cac_ms,drv_flags;};
static int radar=1,available,cacs;
static int dfs_get_start_chan_idx(struct hostapd_iface *i,int *b){*b=-1;return 0;}
static int dfs_get_used_n_chans(struct hostapd_iface *i,int *b){*b=0;return 1;}
static int dfs_get_cac_time(struct hostapd_iface *i,int a,int n){return 60000;}
static int dfs_check_chans_radar(struct hostapd_iface *i,int a,int n){return radar;}
static int dfs_check_chans_available(struct hostapd_iface *i,int a,int n){return available;}
static int dfs_check_chans_unavailable(struct hostapd_iface *i,int a,int n){return 0;}
static struct hostapd_channel_data *dfs_get_valid_channel(struct hostapd_iface *i,int *s,u8 *a,u8 *b,int r){return NULL;}
#define hostapd_set_state(i,s) ((void)0)
#define hostapd_set_oper_centr_freq_seg0_idx(c,v) ((void)0)
#define hostapd_set_oper_centr_freq_seg1_idx(c,v) ((void)0)
#define hostapd_get_oper_chwidth(c) 0
#define hostapd_get_oper_centr_freq_seg0_idx(c) 0
#define hostapd_get_oper_centr_freq_seg1_idx(c) 0
#define hostapd_start_dfs_cac(...) (++cacs,0)
'''
body = r'''
int main(void){
 struct config c={.ieee80211h=1};struct mode m={HOSTAPD_MODE_IEEE80211A};
 struct hostapd_iface i={.conf=&c,.current_mode=&m,.freq=5260};
 assert(hostapd_is_dfs_required(&i)==1);
 assert(hostapd_handle_dfs(&i)==0 && cacs==1);
 c.dfs_follow_station=1;
 assert(hostapd_is_dfs_required(&i)==0);
 assert(hostapd_handle_dfs(&i)==1 && cacs==1);
 c.dfs_follow_station=0;
 assert(hostapd_handle_dfs(&i)==0 && cacs==2);
 available=1;assert(hostapd_handle_dfs(&i)==1 && cacs==2);
 available=0;radar=0;
 assert(hostapd_is_dfs_required(&i)==0);
 assert(hostapd_handle_dfs(&i)==1 && cacs==2);
 puts("Follower skips CAC; ordinary DFS still starts CAC; available and non-DFS paths preserved");
}
'''
with tempfile.TemporaryDirectory(prefix='hostapd-dfs-test-') as tmp:
    c, exe = Path(tmp) / 'test.c', Path(tmp) / 'test'
    c.write_text(head + function('hostapd_handle_dfs') +
                 function('hostapd_is_dfs_required') + body)
    subprocess.run(['cc', '-Wall', '-Werror', '-fsanitize=undefined', str(c), '-o', str(exe)], check=True)
    subprocess.run([str(exe)], check=True)
