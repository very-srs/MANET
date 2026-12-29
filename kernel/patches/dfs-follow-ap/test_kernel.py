#!/usr/bin/env python3
"""Run actual patched admission/revocation C with mocked driver operations.

Argument: a patched kernel tree (or the isolated source reproduction).
This is not a kernel locking, firmware, or RF test.
"""
import os
from pathlib import Path
import subprocess
import sys
import tempfile

source = (Path(sys.argv[1]) / 'net/wireless/chan.c').read_text()
head = r'''
#include <assert.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <errno.h>
#define BIT(n) (1U << (n))
#define IEEE80211_CHAN_RADAR BIT(0)
#define IEEE80211_CHAN_DISABLED BIT(1)
#define IEEE80211_CHAN_DFS_CONCURRENT BIT(2)
#define NL80211_DFS_UNAVAILABLE 2
#define NL80211_CHAN_WIDTH_20 0
#define NL80211_CHAN_WIDTH_20_NOHT 1
#define NL80211_EXT_FEATURE_DFS_CONCURRENT 1
#define GFP_KERNEL 0
#define lockdep_assert_wiphy(x) ((void)0)
#define lockdep_assert_held(x) ((void)0)
#define module_param(a,b,c)
#define MODULE_PARM_DESC(a,b)
#define wiphy_warn(...) ((void)0)
#define container_of(p,t,m) ((t *)((char *)(p)-offsetof(t,m)))
struct list_head { struct list_head *next, *prev; };
#define INIT_LIST_HEAD(p) ((p)->next=(p), (p)->prev=(p))
#define list_empty(p) ((p)->next==(p))
#define list_entry(p,t,m) container_of(p,t,m)
#define list_for_each_entry(p,h,m) \
 for (p=list_entry((h)->next,__typeof__(*p),m); &p->m!=(h); p=list_entry(p->m.next,__typeof__(*p),m))
#define list_for_each_entry_safe(p,n,h,m) \
 for (p=list_entry((h)->next,__typeof__(*p),m),n=list_entry(p->m.next,__typeof__(*p),m); \
 &p->m!=(h); p=n,n=list_entry(n->m.next,__typeof__(*n),m))
static void list_add_tail(struct list_head *p, struct list_head *h) {
 p->prev=h->prev;p->next=h;h->prev->next=p;h->prev=p;
}
static void list_del(struct list_head *p) {p->prev->next=p->next;p->next->prev=p->prev;}
static bool alloc_fails;
#define kzalloc(n,g) (alloc_fails ? NULL : calloc(1,n))
#define kfree free
enum nl80211_iftype { NL80211_IFTYPE_AP, NL80211_IFTYPE_STATION,
 NL80211_IFTYPE_P2P_GO, NL80211_IFTYPE_P2P_CLIENT, NL80211_IFTYPE_MESH_POINT };
struct ieee80211_channel { int center_freq; unsigned flags; int dfs_state; };
struct cfg80211_chan_def {struct ieee80211_channel *chan; int width; int center_freq1;};
struct bss {struct {struct ieee80211_channel *channel;} pub;};
struct wiphy {struct list_head wdev_list; const char *driver; bool ext; int mtx;};
struct wireless_dev {
 struct wiphy *wiphy; enum nl80211_iftype iftype; unsigned valid_links;
 struct wireless_dev *netdev; struct list_head list;
 struct { struct {struct bss *current_bss;} client;
          struct {struct cfg80211_chan_def chandef; int beacon_interval;} ap;} links[1];
 struct cfg80211_chan_def actual;
};
struct cfg80211_registered_device {struct wiphy wiphy; struct list_head dfs_follow_aps;
 int dfs_follow_start; bool dfs_follow_csa;};
#define wiphy_to_rdev(p) container_of(p,struct cfg80211_registered_device,wiphy)
#define wiphy_dev(p) (p)
#define dev_driver_string(p) ((p)->driver)
#define wiphy_ext_feature_isset(p,f) ((p)->ext)
#define for_each_valid_link(w,l) for (l=0;l<1;l++)
static int rdev_get_channel(struct cfg80211_registered_device *r, struct wireless_dev *w,
 unsigned l, struct cfg80211_chan_def *c) {*c=w->actual;return !c->chan;}
static bool cfg80211_is_sub_chan(struct cfg80211_chan_def *c,struct ieee80211_channel *ch,bool p) {
 return ch->center_freq >= c->center_freq1-c->width/2 &&
        ch->center_freq < c->center_freq1+c->width/2;
}
static bool cfg80211_beaconing_iface_active(struct wireless_dev *w) {
 return w->links[0].ap.beacon_interval != 0;
}
static int cfg80211_stop_ap(struct cfg80211_registered_device *,struct wireless_dev *,int,bool);
'''
# Reuse the whole actual helper bodies, including the existing BSS-only predicate.
start = source.index('static bool dfs_follow_ap_v1;')
end = source.index('static bool cfg80211_valid_60g_freq')
actual = source[start:end]
start = source.index('static bool\ncfg80211_dfs_permissive_check_wdev')
end = source.index('static int cfg80211_get_chans_dfs_required')
actual += source[start:end]
body = r'''
static int stops;
static bool stop_fails;
static int cfg80211_stop_ap(struct cfg80211_registered_device *r,struct wireless_dev *w,int l,bool n) {
 if (stop_fails) return -EIO;
 stops++;w->links[l].ap.beacon_interval=0;cfg80211_dfs_follow_del(w,l);return 0;
}
int main(void) {
 struct cfg80211_registered_device r={.wiphy.driver="mt7915e"};
 struct ieee80211_channel ch={5260,IEEE80211_CHAN_RADAR,0},other={5280,IEEE80211_CHAN_RADAR,0};
 struct cfg80211_chan_def cd={&ch,NL80211_CHAN_WIDTH_20,5260};
 struct bss b={.pub.channel=&ch};
 struct wireless_dev sta={.wiphy=&r.wiphy,.iftype=NL80211_IFTYPE_STATION};
 struct wireless_dev ap={.wiphy=&r.wiphy,.iftype=NL80211_IFTYPE_AP};
 ap.netdev=&ap;
 INIT_LIST_HEAD(&r.wiphy.wdev_list);INIT_LIST_HEAD(&r.dfs_follow_aps);
 list_add_tail(&sta.list,&r.wiphy.wdev_list);list_add_tail(&ap.list,&r.wiphy.wdev_list);
 r.dfs_follow_start=1;
 assert(!cfg80211_dfs_follow_chandef(&ap,&cd)); /* off by default */
 dfs_follow_ap_v1=true;
 assert(!cfg80211_dfs_follow_chandef(&ap,&cd)); /* no association */
 sta.links[0].client.current_bss=&b;
 assert(cfg80211_dfs_follow_chandef(&ap,&cd)); /* no regdb concurrent bit */
 r.wiphy.driver="other";assert(!cfg80211_dfs_follow_chandef(&ap,&cd));r.wiphy.driver="mt7915e";
 sta.iftype=NL80211_IFTYPE_P2P_CLIENT;assert(!cfg80211_dfs_follow_chandef(&ap,&cd));
 sta.iftype=NL80211_IFTYPE_STATION;
 b.pub.channel=&other;assert(!cfg80211_dfs_follow_chandef(&ap,&cd));
 sta.actual=(struct cfg80211_chan_def){&other,80,5290};
 assert(cfg80211_dfs_follow_chandef(&ap,&cd)); /* same-BSS subchannel */
 b.pub.channel=&ch;
 ch.dfs_state=NL80211_DFS_UNAVAILABLE;assert(!cfg80211_dfs_follow_chandef(&ap,&cd));ch.dfs_state=0;
 ch.flags|=IEEE80211_CHAN_DISABLED;assert(!cfg80211_dfs_follow_chandef(&ap,&cd));ch.flags=IEEE80211_CHAN_RADAR;
 r.dfs_follow_csa=true;assert(!cfg80211_dfs_follow_chandef(&ap,&cd));r.dfs_follow_csa=false;
 r.dfs_follow_start=-1;assert(!cfg80211_dfs_follow_chandef(&ap,&cd));r.dfs_follow_start=1;
 cd.width=80;assert(!cfg80211_dfs_follow_chandef(&ap,&cd));cd.width=NL80211_CHAN_WIDTH_20;
 ap.valid_links=1;assert(!cfg80211_dfs_follow_chandef(&ap,&cd));ap.valid_links=0;
 alloc_fails=true;assert(cfg80211_dfs_follow_add(&ap,0)==-ENOMEM);assert(list_empty(&r.dfs_follow_aps));alloc_fails=false;
 assert(!cfg80211_dfs_follow_add(&ap,0));ap.links[0].ap.chandef=cd;ap.links[0].ap.beacon_interval=100;
 r.dfs_follow_start=0;cfg80211_dfs_follow_check(&r.wiphy,false);assert(!stops);
 assert(cfg80211_dfs_follow_add(&ap,0)==-EBUSY);
 /* DFS_AVAILABLE must not keep a detector-less AP running after loss. */
 ch.dfs_state=1;sta.links[0].client.current_bss=NULL;
 cfg80211_dfs_follow_check(&r.wiphy,false);assert(stops==1 && list_empty(&r.dfs_follow_aps));
 sta.links[0].client.current_bss=&b;r.dfs_follow_start=1;
 assert(cfg80211_dfs_follow_chandef(&ap,&cd));assert(!cfg80211_dfs_follow_add(&ap,0));r.dfs_follow_start=0;
 /* CSA start forces stop before the upstream moves, even while BSS is old. */
 cfg80211_dfs_follow_check(&r.wiphy,true);assert(stops==2);
 assert(!cfg80211_dfs_follow_add(&ap,0));
 stop_fails=true;cfg80211_dfs_follow_check(&r.wiphy,true);assert(!list_empty(&r.dfs_follow_aps));
 stop_fails=false;cfg80211_dfs_follow_check(&r.wiphy,true);assert(stops==3);
 assert(!cfg80211_dfs_permissive_chan(&r.wiphy,NL80211_IFTYPE_AP,&ch));
 /* Original GO path still needs both gates and a BSS STA. */
 assert(!cfg80211_dfs_permissive_chan(&r.wiphy,NL80211_IFTYPE_P2P_GO,&ch));
 r.wiphy.ext=true;assert(!cfg80211_dfs_permissive_chan(&r.wiphy,NL80211_IFTYPE_P2P_GO,&ch));
 ch.flags|=IEEE80211_CHAN_DFS_CONCURRENT;
 assert(cfg80211_dfs_permissive_chan(&r.wiphy,NL80211_IFTYPE_P2P_GO,&ch));
 puts("Admission, BSS/subchannel gates, unavailable channels, ordinary AP, allocation failure, loss on AVAILABLE, CSA, stop retry and GO gates passed");
}
'''
with tempfile.TemporaryDirectory(prefix='dfs-follow-c-') as tmp:
    c = Path(tmp) / 'test.c'
    exe = Path(tmp) / 'test'
    c.write_text(head + actual + body)
    subprocess.run(['cc', '-g', '-Wall', '-Werror', '-Wno-unused-function',
                    '-fsanitize=address,undefined', '-fno-pie', '-no-pie',
                    str(c), '-o', str(exe)], check=True)
    subprocess.run([str(exe)], check=True,
                   env=dict(os.environ, ASAN_OPTIONS='detect_leaks=0'))
