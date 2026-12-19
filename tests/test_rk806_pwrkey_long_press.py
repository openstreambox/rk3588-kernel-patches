"""Check that the RK806 power key reports its long-press interrupt, and nothing else changes.

Needs a kernel tree with the series applied: ``--tree <dir>`` (scripts/apply.sh
passes it). The probe and the interrupt handlers are lifted from that tree's
rk805-pwrkey.c and compiled against small stand-ins that record what the probe
requests and what the handlers report. The resource tables are read from
rk8xx-core.c. This is not a driver build and says nothing about a PMIC.
"""

from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

TREE: Path | None = None
PWRKEY = Path("drivers/input/misc/rk805-pwrkey.c")
CORE = Path("drivers/mfd/rk8xx-core.c")

PRELUDE = r"""
#include <stdbool.h>
#include <stdio.h>
#include <string.h>
#include <stdlib.h>
enum { ENOMEM = 12, ENXIO = 6, EINVAL = 22, EPROBE_DEFER = 517, EV_SYN = 0, EV_KEY = 1,
       IRQC_IS_HARDIRQ = 0, IRQC_IS_NESTED = 1,
       KEY_POWER = 116, KEY_VENDOR = 360, BUS_HOST = 0x19,
       IRQF_TRIGGER_RISING = 1, IRQF_TRIGGER_FALLING = 2, IRQF_ONESHOT = 0x2000 };
typedef int irqreturn_t;
#define IRQ_HANDLED 1
struct device { int unused; };
struct input_id { int bustype; };
struct input_dev {
	const char *name, *phys; struct input_id id; struct device dev;
	int caps[512]; int registered;
};
struct platform_device { struct device dev; int nirq; int irqs[4]; int optional_error; };
static char log_buf[4096];
static void trace(const char *fmt, ...) __attribute__((format(printf, 1, 2)));
#include <stdarg.h>
static void trace(const char *fmt, ...)
{
	va_list ap; size_t n = strlen(log_buf);
	va_start(ap, fmt); vsnprintf(log_buf + n, sizeof(log_buf) - n, fmt, ap); va_end(ap);
}
static struct input_dev the_input;
static int alloc_fails;
static struct input_dev *devm_input_allocate_device(struct device *d)
{ (void)d; return alloc_fails ? NULL : &the_input; }
static void input_set_capability(struct input_dev *i, int type, int code)
{ if (type == EV_KEY) i->caps[code] = 1; trace("cap %d %d;", type, code); }
static void input_report_key(struct input_dev *i, int code, int value)
{ (void)i; trace("key %d %d;", code, value); }
static void input_sync(struct input_dev *i) { (void)i; trace("sync;"); }
/* Lists the EV_KEY bits the device carries when it is registered. */
static int input_register_device(struct input_dev *i)
{
	i->registered = 1;
	trace("register keys");
	for (int code = 0; code < 512; code++)
		if (i->caps[code])
			trace(" %d", code);
	trace(";");
	return 0;
}
static int platform_get_irq(struct platform_device *p, unsigned n)
{ return n < (unsigned)p->nirq ? p->irqs[n] : -ENXIO; }
static int platform_get_irq_optional(struct platform_device *p, unsigned n)
{
	if (n < (unsigned)p->nirq) return p->irqs[n];
	return p->optional_error ? p->optional_error : -ENXIO;
}
typedef irqreturn_t (*irq_handler_t)(int, void *);
static irq_handler_t handlers[64];
static void *handler_data[64];
static int fail_irq;
/* Like the kernel's: a nested (threaded parent) interrupt succeeds with a
 * positive IRQC_IS_NESTED, so only a negative value is an error. */
static int devm_request_any_context_irq(struct device *d, int irq, irq_handler_t h,
					unsigned long flags, const char *name, void *data)
{
	(void)d;
	trace("irq %d %s %lu;", irq, name, flags);
	if (irq == fail_irq)
		return -EINVAL;
	handlers[irq] = h;
	handler_data[irq] = data;
	return IRQC_IS_NESTED;
}
static void platform_set_drvdata(struct platform_device *p, void *v) { (void)p; (void)v; }
static void device_init_wakeup(struct device *d, int on) { (void)d; (void)on; }
#define dev_err(dev, ...) trace("err;")
"""

MAIN = r"""
static void reset(void) { memset(log_buf, 0, sizeof(log_buf)); memset(&the_input, 0, sizeof(the_input));
			  memset(handlers, 0, sizeof(handlers)); memset(handler_data, 0, sizeof(handler_data)); }
int main(int argc, char **argv)
{
	struct platform_device p = { 0 };
	int err;
	const char *mode = argc > 1 ? argv[1] : "";

	reset();
	if (!strcmp(mode, "two")) {
		p.nirq = 2; p.irqs[0] = 10; p.irqs[1] = 11;
	} else if (!strcmp(mode, "three")) {
		p.nirq = 3; p.irqs[0] = 10; p.irqs[1] = 11; p.irqs[2] = 12;
	} else if (!strcmp(mode, "defer")) {
		p.nirq = 2; p.irqs[0] = 10; p.irqs[1] = 11; p.optional_error = -EPROBE_DEFER;
	} else if (!strcmp(mode, "longfail")) {
		p.nirq = 3; p.irqs[0] = 10; p.irqs[1] = 11; p.irqs[2] = 12; fail_irq = 12;
	}
	err = rk805_pwrkey_probe(&p);
	printf("probe %d|%s\n", err, log_buf);
	if (err)
		return 0;
	for (int irq = 10; irq <= 12; irq++) {
		if (!handlers[irq])
			continue;
		memset(log_buf, 0, sizeof(log_buf));
		handlers[irq](irq, handler_data[irq]);
		printf("fire %d|%s\n", irq, log_buf);
	}
	return 0;
}
"""


def lift(source: str, signature: str) -> str:
    """One top-level function from ``signature`` to its closing brace at column 0."""
    start = source.index(signature)
    end = source.index("\n}\n", start) + 3
    return source[start:end]


def resources(core: str, name: str) -> list[str]:
    match = re.search(r"struct resource " + re.escape(name) + r"\[\] = \{(.*?)\};", core, re.S)
    assert match, name
    return re.findall(r"DEFINE_RES_IRQ\((\w+)\)", match.group(1))


class LongPress(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if TREE is None:
            raise unittest.SkipTest("needs --tree <applied kernel tree>")
        cls.core = (TREE / CORE).read_text()
        source = (TREE / PWRKEY).read_text()
        # A tree without the change has no long-press handler; the probe then
        # still compiles and the tests below say what is missing.
        body = "".join(
            lift(source, sig)
            for sig in (
                "static irqreturn_t pwrkey_fall_irq(",
                "static irqreturn_t pwrkey_rise_irq(",
                "static irqreturn_t pwrkey_long_press_irq(",
                "static int rk805_pwrkey_probe(",
            )
            if sig in source
        )
        cls.tmp = tempfile.TemporaryDirectory()
        c = Path(cls.tmp.name) / "pwrkey.c"
        c.write_text(PRELUDE + body + MAIN)
        cls.exe = Path(cls.tmp.name) / "pwrkey"
        subprocess.run(
            ["cc", "-std=gnu11", "-Wall", "-Werror", "-Wno-unused-function", "-o", str(cls.exe), str(c)],
            check=True,
        )

    @classmethod
    def tearDownClass(cls) -> None:
        if hasattr(cls, "tmp"):
            cls.tmp.cleanup()

    def run_probe(self, mode: str) -> list[str]:
        out = subprocess.run([str(self.exe), mode], check=True, capture_output=True, text=True).stdout
        return out.splitlines()

    def test_rk806_cell_passes_the_long_press_interrupt_third(self) -> None:
        self.assertEqual(
            resources(self.core, "rk806_pwrkey_resources"),
            ["RK806_IRQ_PWRON_FALL", "RK806_IRQ_PWRON_RISE", "RK806_IRQ_PWRON_LP"],
        )

    def test_other_pmic_cells_are_unchanged(self) -> None:
        self.assertEqual(
            resources(self.core, "rk805_key_resources"), ["RK805_IRQ_PWRON_RISE", "RK805_IRQ_PWRON_FALL"]
        )
        self.assertEqual(
            resources(self.core, "rk817_pwrkey_resources"), ["RK817_IRQ_PWRON_FALL", "RK817_IRQ_PWRON_RISE"]
        )

    def assert_edges(self, probe: str) -> None:
        # The power-button service counts these two names in /proc/interrupts.
        self.assertIn("irq 10 rk805_pwrkey_fall 8194;", probe)
        self.assertIn("irq 11 rk805_pwrkey_rise 8193;", probe)

    def test_two_interrupts_probe_as_before(self) -> None:
        probe, *fires = self.run_probe("two")
        self.assertTrue(probe.startswith("probe 0|"), probe)
        self.assert_edges(probe)
        self.assertNotIn("cap 1 360", probe)
        self.assertNotIn("rk805_pwrkey_long", probe)
        self.assertIn("register keys 116;", probe)
        self.assertEqual(
            fires, ["fire 10|key 116 1;sync;", "fire 11|key 116 0;sync;"],
        )

    def test_long_press_is_its_own_key_down_and_up(self) -> None:
        probe, *fires = self.run_probe("three")
        self.assertTrue(probe.startswith("probe 0|"), probe)
        self.assert_edges(probe)
        self.assertIn("irq 12 rk805_pwrkey_long 8192;", probe)
        # Both keys are EV_KEY capabilities when the device is registered.
        self.assertIn("register keys 116 360;", probe)
        self.assertEqual(
            fires,
            [
                "fire 10|key 116 1;sync;",
                "fire 11|key 116 0;sync;",
                "fire 12|key 360 1;sync;key 360 0;sync;",
            ],
        )

    def test_optional_interrupt_errors_other_than_absent_fail_the_probe(self) -> None:
        (probe,) = self.run_probe("defer")
        self.assertTrue(probe.startswith("probe -517|"), probe)
        self.assertNotIn("register", probe)

    def test_a_failed_long_press_request_fails_the_probe(self) -> None:
        (probe,) = self.run_probe("longfail")
        self.assertTrue(probe.startswith("probe -22|"), probe)
        self.assertIn("irq 12 rk805_pwrkey_long 8192;err;", probe)
        self.assertNotIn("register", probe)


def main() -> None:
    global TREE
    args = sys.argv[1:]
    if len(args) >= 2 and args[0] == "--tree":
        TREE = Path(args[1]).resolve()
        args = args[2:]
    if TREE is None or not (TREE / PWRKEY).is_file():
        sys.exit("usage: test_rk806_pwrkey_long_press.py --tree <kernel tree with the series applied>")
    unittest.main(argv=[sys.argv[0], *args])


if __name__ == "__main__":
    main()
