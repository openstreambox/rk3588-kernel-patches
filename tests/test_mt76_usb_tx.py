"""Run the real mt76 USB transmit error paths and count what happens to the frame.

Needs a kernel tree with the series applied: ``--tree <dir>`` (scripts/apply.sh
passes it). The functions are lifted from that tree and compiled against small
stand-ins, so this checks who frees a dropped frame. It is not a driver build and
says nothing about a radio.

The completion, TX status and timeout code is the driver's own too: a frame that
asked for a TX status stays allocated after it completes, until the status comes
in, the timeout passes or the device is flushed.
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
enum { IEEE80211_TX_CTL_REQ_TX_STATUS = 1, IEEE80211_TX_CTL_NO_ACK = 2,
       IEEE80211_TX_CTL_RATE_CTRL_PROBE = 4, IEEE80211_TX_STAT_ACK = 8,
       IEEE80211_TX_CTL_HW_80211_ENCAP = 16, USB_DIR_OUT = 0 };
enum { MT_TX_CB_DMA_DONE = 1, MT_TX_CB_TXS_DONE = 2, MT_TX_CB_TXS_FAILED = 4 };
enum { MT_PACKET_ID_NO_ACK = 0, MT_PACKET_ID_NO_SKB = 1, MT_PACKET_ID_WED = 2,
       MT_PACKET_ID_FIRST = 3, MT_PACKET_ID_MASK = 127,
       MT_TX_STATUS_SKB_TIMEOUT = HZ / 4, MT_DRV_IGNORE_TXS_FAILED = 1,
       GFP_ATOMIC = 0 };
enum mt76_txq_id { MT_TXQ_BE };
struct list_head { int unused; };
struct ieee80211_hw { int unused; };
struct ieee80211_hdr { int frame_control; };
struct rate_info { int flags, legacy; };
struct ieee80211_rate_status { struct rate_info rate_idx; };
struct mt76_tx_cb { unsigned long jiffies; u16 wcid; u8 pktid, flags; };
struct ieee80211_key_conf { int unused; };
struct ieee80211_tx_info {
	unsigned flags; struct { struct ieee80211_key_conf *hw_key; } control;
	struct { struct { int count, idx; } rates[1]; } status;
};
struct sk_buff {
	int len, data_len, freed; struct sk_buff *prev, *next; void *data;
	struct ieee80211_tx_info info; struct mt76_tx_cb cb;
};
struct sk_buff_head { struct sk_buff *skb[4]; int n; };
struct ieee80211_sta { void *drv_priv; };
struct ieee80211_tx_status {
	struct ieee80211_sta *sta; struct sk_buff *skb;
	struct ieee80211_tx_info *info; struct list_head *free_list;
	struct ieee80211_rate_status *rates; int n_rates;
};
struct idr { struct sk_buff *slot[8]; };
struct mt76_wcid {
	struct idr pktid; int idx; struct list_head list;
	struct rate_info rate;
};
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
	int drv_flags;
};
struct mt76_dev {
	const struct mt76_driver_ops *drv; void *hw; int rx_lock, status_lock;
	struct mt76_wcid global_wcid, *wcid[1]; struct list_head wcid_list;
	struct { int wed; } mmio;
};
struct mt76_phy { struct mt76_dev *dev; };
struct mt792x_dev { struct mt76_dev mt76; };
struct mt792x_sta { struct { unsigned long last_txs; } deflink; };
#define IEEE80211_SKB_CB(skb) (&(skb)->info)
#define mt76_tx_skb_cb(skb) (&(skb)->cb)
static unsigned long jiffies = 1000;
#define time_after(a, b) ((long)((b) - (a)) < 0)
#define time_is_after_jiffies(a) time_after(a, jiffies)
#define skb_walk_frags(skb, iter) for (iter = NULL; iter; iter = iter->next)
static bool pad_fails, buffers_fail;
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
static int idr_alloc(struct idr *idr, struct sk_buff *skb, int start, int end, int gfp)
{
	(void)end; (void)gfp;
	for (int i = start; i < 8; i++)
		if (!idr->slot[i]) { idr->slot[i] = skb; return i; }
	return -ENOSPC;
}
static struct sk_buff *idr_remove(struct idr *idr, int id)
{
	struct sk_buff *skb = NULL;

	if (id >= 0 && id < 8) { skb = idr->slot[id]; idr->slot[id] = NULL; }
	return skb;
}
static struct sk_buff *idr_next(struct idr *idr, int *id)
{
	while (*id < 8 && !idr->slot[*id])
		(*id)++;
	return *id < 8 ? idr->slot[*id] : NULL;
}
static int idr_count(struct idr *idr)
{
	int n = 0;

	for (int i = 0; i < 8; i++)
		n += !!idr->slot[i];
	return n;
}
#define idr_is_empty(idr) (idr_count(idr) == 0)
#define idr_for_each_entry(idr, skb, id) \
	for (id = 0; (skb = idr_next(idr, &id)); id++)
#define rcu_access_pointer(p) (p)
#define rcu_read_lock() ((void)0)
#define rcu_read_unlock() ((void)0)
#define lockdep_assert_held(l) assert(*(l) == 1)
#define __acquires(l)
#define __releases(l)
#define list_empty(l) ((void)(l), true)
#define list_add_tail(a, b) ((void)(a), (void)(b))
#define list_del_init(l) ((void)(l))
/* One station, so one walk step. */
#define list_for_each_entry_safe(w, t, head, member) \
	for (w = dev->wcid[0], t = NULL; w != t; w = t)
#define mtk_wed_device_active(w) ((void)(w), false)
#define ieee80211_is_data(fc) ((void)(fc), true)
#define __skb_queue_head_init(l) ((l)->n = 0)
static void __skb_queue_tail(struct sk_buff_head *l, struct sk_buff *s)
{ assert(l->n < 4); l->skb[l->n++] = s; }
static struct sk_buff *__skb_dequeue(struct sk_buff_head *l)
{ return l->n ? l->skb[--l->n] : NULL; }
static struct mt76_wcid *__mt76_wcid_ptr(struct mt76_dev *d, u16 idx)
{ return idx ? NULL : d->wcid[0]; }
static struct ieee80211_sta *wcid_to_sta(struct mt76_wcid *w) { (void)w; return NULL; }
static struct ieee80211_hw *mt76_tx_status_get_hw(struct mt76_dev *d, struct sk_buff *s)
{ (void)s; return d->hw; }
#define mt76_tx_check_non_aql(d, w, s) ((void)(d), (void)(w), (void)(s))
#define mt76_tx_complete_skb(d, w, s) __mt76_tx_complete_skb(d, w, s, NULL)
void __mt76_tx_complete_skb(struct mt76_dev *, u16, struct sk_buff *,
			    struct list_head *);
int mt76_tx_status_skb_add(struct mt76_dev *, struct mt76_wcid *, struct sk_buff *);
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
int mt76_skb_adjust_pad(struct sk_buff *skb, int pad);
int PREPARE(struct mt76_dev *mdev, void *txwi_ptr, enum mt76_txq_id qid,
	    struct mt76_wcid *wcid, struct ieee80211_sta *sta,
	    struct mt76_tx_info *tx_info);
"""

MAIN = r"""
/* What ends the wait for a TX status. */
enum end { STATUS, TIMEOUT, FLUSH };
static int run(const char *name, int len, int queued, bool pad, bool buf,
	       bool ask, enum end end, int want, int held)
{
	static const struct mt76_driver_ops ops = { .tx_prepare_skb = PREPARE };
	struct mt792x_dev dev = { .mt76 = { .drv = &ops } };
	struct mt76_dev *mdev = &dev.mt76;
	struct mt76_phy phy = { .dev = mdev };
	struct urb urb = { 0 };
	struct mt76_queue q = { .ndesc = 2, .queued = queued,
				.entry = { { .urb = &urb } } };
	struct mt76_wcid wcid = { 0 };
	struct ieee80211_hdr hdr = { 0 };
	struct sk_buff skb = { .len = len, .data = &hdr };
	struct sk_buff_head list;
	int got, at_once, early, waiting, end_freed;

	mdev->wcid[0] = &wcid;
	skb.info.flags = ask ? IEEE80211_TX_CTL_REQ_TX_STATUS : 0;
	pad_fails = pad; buffers_fail = buf;
	got = mt76u_tx_queue_skb(&phy, &q, MT_TXQ_BE, &skb, &wcid, NULL);
	if (got >= 0)
		mt76_tx_complete_skb(mdev, 0xffff, &skb);
	at_once = skb.freed;
	waiting = idr_count(&wcid.pktid);

	/* A check before the timeout must not free a waiting frame. */
	mt76_tx_status_check(mdev, false);
	early = skb.freed;
	switch (end) {
	case STATUS:
		mt76_tx_status_lock(mdev, &list);
		if (waiting) {
			struct sk_buff *s = mt76_tx_status_skb_get(
				mdev, &wcid, skb.cb.pktid, &list);
			if (s)
				mt76_tx_status_skb_done(mdev, s, &list);
		}
		mt76_tx_status_unlock(mdev, &list);
		break;
	case TIMEOUT:
		jiffies += MT_TX_STATUS_SKB_TIMEOUT + 1;
		mt76_tx_status_check(mdev, false);
		break;
	case FLUSH:
		break;
	}
	end_freed = skb.freed;
	/* Device removal: whatever still has a packet id is freed here. */
	mt76_tx_status_check(mdev, true);
	printf("%s ret=%d at-once=%d early=%d ended=%d total=%d waiting=%d left=%d queued=%d\n",
	       name, got, at_once, early, end_freed, skb.freed, waiting,
	       idr_count(&wcid.pktid), q.queued - queued);
	return got == want && at_once == !held && early == !held &&
	       waiting == held && end_freed == (held && end == FLUSH ? 0 : 1) &&
	       skb.freed == 1 && idr_is_empty(&wcid.pktid) &&
	       q.queued - queued == (want < 0 ? 0 : 1) ? 0 : 1;
}
int main(void)
{
	int bad = 0;

	for (enum end end = STATUS; end <= FLUSH; end++) {
		/* The frame asked for a TX status. */
		bad += run("sent", 100, 0, false, false, true, end, 0, 1);
		bad += run("short-frame", 14, 0, false, false, true, end, -EINVAL, 0);
		bad += run("queue-full", 100, 2, false, false, true, end, -ENOSPC, 0);
		bad += run("pad-no-memory", 100, 0, true, false, true, end, -ENOMEM, 0);
		bad += run("buffers-no-memory", 100, 0, false, true, true, end, -ENOMEM, 1);
		/* It did not, so nothing waits. */
		bad += run("sent-no-status", 100, 0, false, false, false, end, 0, 0);
		bad += run("pad-no-memory-no-status", 100, 0, true, false, false, end,
			   -ENOMEM, 0);
		bad += run("buffers-no-memory-no-status", 100, 0, false, true, false, end,
			   -ENOMEM, 0);
	}
	return bad;
}
"""

# The mt76x02u MCU message path, the other caller 0058 changed.
MCU = r"""
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
typedef uint32_t u32;
typedef uint8_t u8;
#define unlikely(x) (x)
#define round_up(x, y) ((((x) - 1) | ((y) - 1)) + 1)
#define FIELD_PREP(mask, value) ((u32)(value))
#define EXPORT_SYMBOL_GPL(x)
enum { ENOMEM = 12, EIO = 5, MT76_REMOVED = 0, CPU_TX_PORT = 2 };
enum { MT_MCU_MSG_TYPE_CMD = 0, MT_EP_OUT_INBAND_CMD = 0 };
struct sk_buff { int len, data_len, freed; struct sk_buff *next; void *data; u32 info; };
struct mt76_dev {
	struct { unsigned long state; } phy; struct { u32 msg_seq; } mcu;
};
#define test_bit(bit, state) (*(state) & (1ul << (bit)))
#define skb_walk_frags(skb, iter) for (iter = NULL; iter; iter = iter->next)
#define put_unaligned_le32(v, p) (*(p) = (v))
static bool pad_fails, bulk_fails, resp_fails;
static void put(struct sk_buff *skb) { skb->freed++; }
#define consume_skb(skb) put(skb)
static u32 *skb_push(struct sk_buff *skb, int n) { skb->len += n; return &skb->info; }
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
static int bulk(void) { return bulk_fails ? -EIO : 0; }
#define mt76u_bulk_msg(...) bulk()
static int mt76x02u_mcu_wait_resp(struct mt76_dev *d, u8 seq)
{ (void)d; (void)seq; return resp_fails ? -EIO : 0; }
"""

MCU_MAIN = r"""
static int run(const char *name, bool removed, bool pad, bool bulk_err, bool resp, int want)
{
	struct mt76_dev dev = { .phy = { .state = removed } };
	struct sk_buff skb = { .len = 100 };
	int got;

	pad_fails = pad; bulk_fails = bulk_err; resp_fails = resp;
	got = __mt76x02u_mcu_send_msg(&dev, &skb, 1, true);
	printf("%s ret=%d freed=%d\n", name, got, skb.freed);
	return got == want && skb.freed == 1 ? 0 : 1;
}
int main(void)
{
	int bad = 0;

	bad += run("sent", false, false, false, false, 0);
	bad += run("removed", true, false, false, false, 0);
	bad += run("pad-no-memory", false, true, false, false, -ENOMEM);
	bad += run("bulk-error", false, false, true, false, -EIO);
	bad += run("no-response", false, false, false, true, -EIO);
	return bad;
}
"""


def function(source: str, name: str) -> str:
    match = re.search(
        r"^(?:static )?(?:int|void|struct sk_buff \*)\s*\b" + name
        + r"\([^;{]*?\)[^;{]*?\n\{.*?^\}",
        source, re.S | re.M,
    )
    if match is None:
        raise AssertionError(f"Missing complete function: {name}")
    return match.group()


TX_FUNCTIONS = (
    "mt76_tx_status_lock", "mt76_tx_status_unlock", "__mt76_tx_status_skb_done",
    "mt76_tx_status_skb_done", "mt76_tx_status_skb_add", "mt76_tx_status_skb_get",
    "mt76_tx_status_check", "__mt76_tx_complete_skb", "mt76_skb_adjust_pad",
)


class Mt76UsbTx(unittest.TestCase):
    def run_driver(self, chip: str) -> None:
        if TREE is None:
            self.skipTest("needs --tree <applied kernel tree>")
        prepare = f"{chip}_usb_sdio_tx_prepare_skb"
        root = TREE / MT76
        code = "\n".join((
            PRELUDE.replace("PREPARE", prepare),
            *(function((root / "tx.c").read_text(), name) for name in TX_FUNCTIONS),
            function((root / chip / "mac.c").read_text(), prepare),
            function((root / "usb.c").read_text(), "mt76u_tx_queue_skb"),
            MAIN.replace("PREPARE", prepare),
        ))
        self.build_and_run(code)

    def build_and_run(self, code: str) -> None:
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

    def test_mt76x02u_frees_each_mcu_message_once(self) -> None:
        if TREE is None:
            self.skipTest("needs --tree <applied kernel tree>")
        root = TREE / MT76
        self.build_and_run("\n".join((
            MCU,
            function((root / "tx.c").read_text(), "mt76_skb_adjust_pad"),
            function((root / "mt76x02_usb_core.c").read_text(),
                     "mt76x02u_skb_dma_info"),
            function((root / "mt76x02_usb_mcu.c").read_text(),
                     "__mt76x02u_mcu_send_msg"),
            MCU_MAIN,
        )))


if __name__ == "__main__":
    if "--tree" in sys.argv:
        at = sys.argv.index("--tree")
        TREE = Path(sys.argv[at + 1]).resolve()
        del sys.argv[at:at + 2]
    unittest.main()
