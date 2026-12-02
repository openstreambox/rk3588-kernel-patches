"""Run the real mt76 USB transmit error paths and count what happens to the frame.

Needs a kernel tree with the series applied: ``--tree <dir>`` (scripts/apply.sh
passes it). The functions are lifted from that tree and compiled against small
stand-ins, so this checks who frees a dropped frame. It is not a driver build and
says nothing about a radio.
"""

from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

TREE: Path | None = None
MT76 = Path("drivers/net/wireless/mediatek/mt76")

PRELUDE = r"""
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
typedef uint16_t u16;
typedef uint8_t u8;
#define __le32 unsigned int
#define unlikely(x) (x)
#define round_up(x, y) ((((x) - 1) | ((y) - 1)) + 1)
#define container_of(p, t, m) ((t *)((char *)(p) - __builtin_offsetof(t, m)))
#define EXPORT_SYMBOL_GPL(x)
enum { ENOSPC = 28, ENOMEM = 12, EINVAL = 22, ETH_HLEN = 14, HZ = 250 };
enum { MT_SDIO_TXD_SIZE = 32, MT_SDIO_HDR_SIZE = 4, MT7921_SDIO_DATA = 0 };
enum { IEEE80211_TX_CTL_REQ_TX_STATUS = 1, USB_DIR_OUT = 0 };
enum mt76_txq_id { MT_TXQ_BE };
struct sk_buff { int len, data_len, freed; struct sk_buff *prev, *next; };
struct ieee80211_key_conf { int unused; };
struct ieee80211_tx_info {
	unsigned flags; struct { struct ieee80211_key_conf *hw_key; } control;
};
struct ieee80211_sta { void *drv_priv; };
struct ieee80211_tx_status { struct ieee80211_sta *sta; struct sk_buff *skb; };
struct mt76_wcid { int pktid; };
struct mt76_tx_info { struct sk_buff *skb; };
struct urb { int unused; };
struct mt76_queue_entry { struct sk_buff *skb; struct urb *urb; u16 wcid; };
struct mt76_queue {
	int queued, ndesc, ep; u16 head; struct mt76_queue_entry entry[2];
};
struct mt76_dev;
struct mt76_driver_ops {
	int (*tx_prepare_skb)(struct mt76_dev *, void *, enum mt76_txq_id,
			      struct mt76_wcid *, struct ieee80211_sta *,
			      struct mt76_tx_info *);
};
struct mt76_dev {
	const struct mt76_driver_ops *drv; void *hw; int rx_lock;
	struct mt76_wcid global_wcid;
};
struct mt76_phy { struct mt76_dev *dev; };
struct mt792x_dev { struct mt76_dev mt76; };
struct mt792x_sta { struct { unsigned long last_txs; } deflink; };
static struct ieee80211_tx_info tx_cb;
#define IEEE80211_SKB_CB(skb) ((void)(skb), &tx_cb)
static unsigned long jiffies = 1000;
#define time_after(a, b) ((long)((b) - (a)) < 0)
#define skb_walk_frags(skb, iter) for (iter = NULL; iter; iter = iter->next)
static bool pad_fails, buffers_fail;
static int pending_ids;
static void put(struct sk_buff *skb) { skb->freed++; }
static int __skb_pad(struct sk_buff *skb, int pad, bool free_on_error)
{
	(void)pad;
	if (!pad_fails)
		return 0;
	if (free_on_error)
		put(skb);
	return -ENOMEM;
}
static int skb_pad(struct sk_buff *skb, int pad) { return __skb_pad(skb, pad, true); }
static void __skb_put(struct sk_buff *skb, int pad) { skb->len += pad; }
static int skb_cow_head(struct sk_buff *s, int n) { (void)s; (void)n; return 0; }
static bool mt76_is_usb(struct mt76_dev *d) { (void)d; return true; }
static bool mt76_is_sdio(struct mt76_dev *d) { (void)d; return false; }
static int mt76_tx_status_skb_add(struct mt76_dev *d, struct mt76_wcid *w,
				  struct sk_buff *s)
{ (void)d; (void)w; (void)s; pending_ids++; return 7; }
static void idr_remove(int *idr, int id) { (void)idr; assert(id == 7); pending_ids--; }
static void mt792x_skb_add_usb_sdio_hdr(struct mt792x_dev *d, struct sk_buff *s, int t)
{ (void)d; (void)t; s->len += 4; }
#define mt7921_usb_sdio_write_txwi(...) ((void)0)
#define mt7925_usb_sdio_write_txwi(...) ((void)0)
static int mt76u_tx_setup_buffers(struct mt76_dev *d, struct sk_buff *s, struct urb *u)
{ (void)d; (void)s; (void)u; return buffers_fail ? -ENOMEM : 1; }
static void mt76u_complete_tx(void) {}
#define mt76u_fill_bulk_urb(...) ((void)mt76u_complete_tx)
#define spin_lock_bh(l) assert((*(l))++ == 0)
#define spin_unlock_bh(l) assert(--(*(l)) == 0)
static void ieee80211_tx_status_ext(void *hw, struct ieee80211_tx_status *st)
{ (void)hw; put(st->skb); }
static void mt76_tx_complete_skb(struct mt76_dev *d, u16 wcid, struct sk_buff *s)
{ (void)d; assert(wcid == 0xffff); put(s); pending_ids--; }
int mt76_skb_adjust_pad(struct sk_buff *skb, int pad);
int PREPARE(struct mt76_dev *mdev, void *txwi_ptr, enum mt76_txq_id qid,
	    struct mt76_wcid *wcid, struct ieee80211_sta *sta,
	    struct mt76_tx_info *tx_info);
"""

MAIN = r"""
static int run(const char *name, int len, int queued, bool pad, bool buf,
	       int want, int want_freed)
{
	static const struct mt76_driver_ops ops = { .tx_prepare_skb = PREPARE };
	struct mt792x_dev dev = { .mt76 = { .drv = &ops } };
	struct mt76_phy phy = { .dev = &dev.mt76 };
	struct mt76_queue q = { .ndesc = 2, .queued = queued };
	struct mt76_wcid wcid = { 0 };
	struct sk_buff skb = { .len = len };
	int got;

	pad_fails = pad; buffers_fail = buf; pending_ids = 0;
	got = mt76u_tx_queue_skb(&phy, &q, MT_TXQ_BE, &skb, &wcid, NULL);
	printf("%s ret=%d freed=%d pending=%d queued=%d\n", name, got, skb.freed,
	       pending_ids, q.queued - queued);
	return got == want && skb.freed == want_freed &&
	       pending_ids == (want < 0 ? 0 : 1) &&
	       q.queued - queued == (want < 0 ? 0 : 1) ? 0 : 1;
}
int main(void)
{
	int bad = 0;
	bad += run("sent", 100, 0, false, false, 0, 0);
	bad += run("short-frame", 14, 0, false, false, -EINVAL, 1);
	bad += run("queue-full", 100, 2, false, false, -ENOSPC, 1);
	bad += run("pad-no-memory", 100, 0, true, false, -ENOMEM, 1);
	bad += run("buffers-no-memory", 100, 0, false, true, -ENOMEM, 1);
	return bad;
}
"""


def function(source: str, name: str) -> str:
    match = re.search(
        r"^(?:static )?int\s+" + name + r"\([^;{]*?\)\n\{.*?^\}", source, re.S | re.M
    )
    if match is None:
        raise AssertionError(f"Missing complete function: {name}")
    return match.group()


class Mt76UsbTx(unittest.TestCase):
    def run_driver(self, chip: str) -> None:
        if TREE is None:
            self.skipTest("needs --tree <applied kernel tree>")
        prepare = f"{chip}_usb_sdio_tx_prepare_skb"
        root = TREE / MT76
        code = "\n".join((
            PRELUDE.replace("PREPARE", prepare),
            function((root / "tx.c").read_text(), "mt76_skb_adjust_pad"),
            function((root / chip / "mac.c").read_text(), prepare),
            function((root / "usb.c").read_text(), "mt76u_tx_queue_skb"),
            MAIN.replace("PREPARE", prepare),
        ))
        with tempfile.TemporaryDirectory() as tmp:
            src, exe = Path(tmp, "t.c"), Path(tmp, "t")
            src.write_text(code)
            subprocess.run(
                ["cc", "-std=gnu11", "-Wall", "-Wno-unused", "-fsanitize=undefined",
                 "-o", exe, src], check=True)
            result = subprocess.run([exe], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_mt7921u_frees_each_dropped_frame_once(self) -> None:
        self.run_driver("mt7921")

    def test_mt7925u_frees_each_dropped_frame_once(self) -> None:
        self.run_driver("mt7925")


if __name__ == "__main__":
    if "--tree" in sys.argv:
        at = sys.argv.index("--tree")
        TREE = Path(sys.argv[at + 1]).resolve()
        del sys.argv[at:at + 2]
    unittest.main()
