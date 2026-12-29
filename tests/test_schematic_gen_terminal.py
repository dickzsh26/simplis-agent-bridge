import unittest

from src.schematic_gen import _emit_term_at


class TerminalTextPlacementTest(unittest.TestCase):
    def test_emit_term_leaves_value_text_placement_at_simetrix_default(self) -> None:
        expected_orientation = {"left": 4, "right": 0, "up": 0, "down": 0}
        for direction, orientation in expected_orientation.items():
            with self.subTest(direction=direction):
                lines: list[str] = []
                _emit_term_at(lines, 1200, 2400, "NET_A", direction)
                self.assertEqual(
                    lines,
                    [
                        "Unselect",
                        f"Inst /noerr /select /loc 1200 2400 {orientation} term",
                        'Prop /noerr VALUE "NET_A"',
                    ],
                )
                self.assertFalse(any("/flags" in line for line in lines))


if __name__ == "__main__":
    unittest.main()
