import unittest
from unittest.mock import patch

from companion.services.input_simulator import InputSimulator


class InputSimulatorKeyMapTests(unittest.TestCase):
    def test_activation_waits_until_all_modifiers_are_released(self):
        elapsed = [0.]
        def state(vk):
            return 0x8000 if vk == 0x12 and elapsed[0] < .4 else 0
        with patch("companion.services.input_simulator.user32.GetAsyncKeyState", side_effect=state), \
                patch("companion.services.input_simulator.time.monotonic", side_effect=lambda: elapsed[0]), \
                patch("companion.services.input_simulator.time.sleep", side_effect=lambda s: elapsed.__setitem__(0, elapsed[0]+s)), \
                patch.object(InputSimulator, "send_scancode_event") as send:
            self.assertTrue(InputSimulator.wait_for_hotkey_release("f24", timeout=1.))
        self.assertGreaterEqual(elapsed[0], .45)
        send.assert_not_called()

    def test_held_shift_times_out_without_releasing_the_users_keys(self):
        elapsed = [0.]
        with patch("companion.services.input_simulator.user32.GetAsyncKeyState", side_effect=lambda vk: 0x8000 if vk == 0x10 else 0), \
                patch("companion.services.input_simulator.time.monotonic", side_effect=lambda: elapsed[0]), \
                patch("companion.services.input_simulator.time.sleep", side_effect=lambda s: elapsed.__setitem__(0, elapsed[0]+s)), \
                patch.object(InputSimulator, "send_scancode_event") as send:
            self.assertFalse(InputSimulator.wait_for_hotkey_release("f24", timeout=.1))
        send.assert_not_called()

    def test_extended_function_keys_are_mapped(self):
        self.assertEqual(InputSimulator.vk_from_string("F13"), 0x7C)
        self.assertEqual(InputSimulator.vk_from_string("f23"), 0x86)
        self.assertEqual(InputSimulator.vk_from_string("F24"), 0x87)


if __name__ == "__main__":
    unittest.main()
