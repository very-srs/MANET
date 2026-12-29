/* A live peer whose steering record follows the selected receive chains. */
#include <stddef.h>
#define NL80211_IFTYPE_AP 3
#define container_of(p,t,m) ((t *)((char *)(p) - offsetof(t,m)))
#define dev_warn(...) assert(false)
struct mt7915_vif { struct mt7915_phy *phy; };
struct ieee80211_vif { int type; struct mt7915_vif drv_priv[1]; };
struct mt7915_sta {
 struct { bool sta, sta_disabled; } wcid;
 struct mt7915_vif *vif;
};
struct ieee80211_sta { struct mt7915_sta drv_priv[1]; };
static unsigned steer_updates;
static bool hotspot;
static void ieee80211_iterate_active_interfaces_atomic(void *hw, int flags,
 void (*visit)(void *, u8 *, struct ieee80211_vif *), void *data) {
 struct ieee80211_vif vif = { .type = mode };
 visit(data, NULL, &vif);
 if (hotspot) {
  struct ieee80211_vif ap = { .type = NL80211_IFTYPE_AP };
  visit(data, NULL, &ap);
 }
}
static int mt7915_mcu_update_steer(struct mt7915_dev *dev, struct ieee80211_vif *vif,
                                   struct ieee80211_sta *sta) {
 assert(sta->drv_priv->vif == vif->drv_priv && vif->drv_priv->phy->dev == dev);
 steer_updates++;
 return 0;
}
static void ieee80211_iterate_stations_mtx(void *hw,
 void (*visit)(void *, struct ieee80211_sta *), void *data) {
 struct ieee80211_vif vif = { .type = mode, .drv_priv[0].phy = data };
 struct ieee80211_sta sta = { .drv_priv[0] = { .wcid.sta = true, .vif = vif.drv_priv } };
 visit(data, &sta);
 if (hotspot) {
  struct ieee80211_vif ap = { .type = NL80211_IFTYPE_AP, .drv_priv[0].phy = data };
  struct ieee80211_sta client = { .drv_priv[0] = { .wcid.sta = true, .vif = ap.drv_priv } };
  visit(data, &client);
 }
}
