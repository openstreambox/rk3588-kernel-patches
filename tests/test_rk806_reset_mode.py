"""Check that only the Rock 5B+ asks the RK806 to keep its rails up across a reset.

Needs a kernel tree with the series applied: ``--tree <dir>`` (scripts/apply.sh
passes it). Each board source is run through the C preprocessor with the
kernel's include paths, and every ``rockchip,reset-mode`` in the result is
listed with the node that holds it. This reads the source, not a DTB, and says
nothing about a PMIC.
"""

from pathlib import Path
import re
import subprocess
import sys
import unittest

TREE: Path | None = None
DTS = Path("arch/arm64/boot/dts/rockchip")
CORE = Path("drivers/mfd/rk8xx-core.c")
PROPERTY = "rockchip,reset-mode"
PMIC = ("&spi2", "pmic@0")
# Boards that share the PMIC node or its layout but have no measured result.
UNCHANGED = (
    "rk3588-rock-5b.dts",
    "rk3588-rock-5t.dts",
    "rk3588-orangepi-5-plus.dts",
)

TOKEN_RE = re.compile(r'"(?:\\.|[^"\\])*"|[{};]|[^{};"]+')


def assignments(source: str, prop: str) -> list[tuple[tuple[str, ...], str]]:
    """Return (node path, value) for each assignment of prop in preprocessed DTS."""
    found, path, text = [], [], ""
    for token in TOKEN_RE.findall(source):
        if token == "{":
            # "label: name" opens the node "name".
            path.append(text.strip().split(":")[-1].strip())
            text = ""
        elif token == "}":
            path.pop()
            text = ""
        elif token == ";":
            name, _, value = text.partition("=")
            if name.strip() == prop:
                found.append((tuple(path), " ".join(value.split())))
            text = ""
        else:
            text += token
    if path:
        raise ValueError(f"unbalanced braces, still inside {path}")
    return found


class AssignmentsTests(unittest.TestCase):
    def test_reports_the_node_and_the_value(self) -> None:
        source = '&spi2 { l: pmic@0 { a = "};{"; rockchip,reset-mode = <1>; x { }; }; };'
        self.assertEqual([(PMIC, "<1>")], assignments(source, PROPERTY))

    def test_ignores_other_properties(self) -> None:
        self.assertEqual([], assignments("&spi2 { pmic@0 { reg = <0>; }; };", PROPERTY))


class ResetModeTests(unittest.TestCase):
    def setUp(self) -> None:
        if TREE is None:
            self.skipTest("needs --tree <applied kernel tree>")

    def preprocess(self, board: str) -> str:
        assert TREE is not None
        return subprocess.run(
            ["gcc", "-E", "-P", "-nostdinc", "-undef", "-D__DTS__",
             "-x", "assembler-with-cpp", "-I", str(TREE / "include"),
             str(TREE / DTS / board)],
            check=True, capture_output=True, text=True,
        ).stdout

    def test_rock_5b_plus_resets_registers_only(self) -> None:
        source = self.preprocess("rk3588-rock-5b-plus.dts")
        self.assertEqual([(PMIC, "<1>")], assignments(source, PROPERTY))
        # The override must land on the RK806 itself, not create a second node.
        self.assertIn((PMIC, '"rockchip,rk806"'), assignments(source, "compatible"))

    def test_other_boards_keep_the_pmic_default(self) -> None:
        for board in UNCHANGED:
            with self.subTest(board=board):
                source = self.preprocess(board)
                self.assertIn((PMIC, '"rockchip,rk806"'), assignments(source, "compatible"))
                self.assertEqual([], assignments(source, PROPERTY))

    def test_driver_reads_the_property(self) -> None:
        assert TREE is not None
        core = (TREE / CORE).read_text()
        self.assertIn(f'device_property_read_u32(dev, "{PROPERTY}", &rst_fun)', core)
        self.assertIn("FIELD_PREP(RK806_RST_FUN_MSK, rst_fun)", core)


def main() -> None:
    global TREE
    args = sys.argv[1:]
    if len(args) >= 2 and args[0] == "--tree":
        TREE = Path(args[1]).resolve()
        args = args[2:]
    if TREE is None or not (TREE / DTS).is_dir():
        sys.exit("usage: test_rk806_reset_mode.py --tree <kernel tree with the series applied>")
    unittest.main(argv=[sys.argv[0], *args])


if __name__ == "__main__":
    main()
