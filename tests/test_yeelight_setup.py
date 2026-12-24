"""Run with:  python -m unittest discover -s tests -v"""

import getpass
import io
import os
import sys
import tempfile
import unittest
import warnings
from contextlib import contextmanager, redirect_stdout
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import yeelight_setup as ys  # noqa: E402
from fake_bulb import FakeBulb  # noqa: E402


@contextmanager
def temporary_cwd():
    previous = os.getcwd()
    with tempfile.TemporaryDirectory() as tmp:
        os.chdir(tmp)
        try:
            yield os.getcwd()
        finally:
            os.chdir(previous)


class ProtocolTests(unittest.TestCase):
    def test_hello_reveals_token(self):
        with FakeBulb() as bulb:
            device_id, ts, token = ys.hello("127.0.0.1", bulb.udp_port)
            self.assertEqual(token, bulb.token)
            self.assertEqual(int.from_bytes(device_id, "big"), bulb.device_id)
            self.assertTrue(ys.token_is_visible(token))

    def test_hidden_token(self):
        with FakeBulb(reveal_token=False) as bulb:
            _, _, token = ys.hello("127.0.0.1", bulb.udp_port)
            self.assertFalse(ys.token_is_visible(token))

    def test_commands(self):
        with FakeBulb() as bulb:
            dev = ys.MiioDevice("127.0.0.1", bulb.token, port=bulb.udp_port)
            self.assertEqual(dev.send("miIO.info")["model"], "yeelink.light.color2")
            self.assertEqual(dev.send("set_ps", ["cfg_lan_ctrl", "1"]), ["ok"])
            self.assertTrue(bulb.lan_control)
            dev.send("miIO.config_router", {"ssid": "MyNet", "passwd": "secret", "uid": 0})
            self.assertEqual(bulb.wifi, {"ssid": "MyNet", "passwd": "secret", "uid": 0})

    def test_device_error(self):
        with FakeBulb() as bulb:
            dev = ys.MiioDevice("127.0.0.1", bulb.token, port=bulb.udp_port)
            with self.assertRaises(ys.MiioError):
                dev.send("unknown_method")

    def test_wrong_token_times_out(self):
        with FakeBulb() as bulb:
            dev = ys.MiioDevice("127.0.0.1", b"\x01" * 16, port=bulb.udp_port, timeout=1)
            with self.assertRaises(ys.MiioTimeout):
                dev.send("miIO.info", retries=0)

    def test_lan_check(self):
        with FakeBulb() as bulb:
            self.assertEqual(ys.check_lan_control("127.0.0.1", bulb.tcp_port), "on")

    def test_malformed_packets_never_crash(self):
        """Random or truncated replies must raise MiioError, never another exception."""
        import random
        dev = ys.MiioDevice("127.0.0.1", bytes(range(16)))
        rng = random.Random(1234)
        samples = [b"", b"\x21\x31", b"\x21\x31\x00\x10" + b"\x00" * 28]
        samples += [b"\x21\x31" + bytes(rng.randrange(256) for _ in range(rng.randrange(0, 200)))
                    for _ in range(3000)]
        for data in samples:
            try:
                dev.parse_packet(data)
            except ys.MiioError:
                pass

    def test_valid_checksum_bad_payload(self):
        """A packet with a valid checksum but broken encryption is rejected cleanly."""
        token = bytes(range(16))
        dev = ys.MiioDevice("127.0.0.1", token)
        body = b"\x01" * 20  # not a multiple of the AES block size
        header = ys.struct.pack(">HHI4sI", 0x2131, 32 + len(body), 0, b"\x00" * 4, 1)
        packet = header + ys.md5(header + token + body) + body
        with self.assertRaises(ys.MiioError):
            dev.parse_packet(packet)

    def test_clean_removes_control_chars(self):
        self.assertEqual(ys.clean("model\x1b[2J\r\nx"), "model?[2J??x")
        self.assertTrue(ys.clean("a" * 500).endswith("..."))

    def test_valid_ip(self):
        self.assertEqual(ys.valid_ip(" 192.168.1.5 "), "192.168.1.5")
        self.assertIsNone(ys.valid_ip("example.com"))
        self.assertIsNone(ys.valid_ip("192.168.1.300"))

    @unittest.skipIf(os.name == "nt", "POSIX permissions only")
    def test_token_file_private(self):
        with tempfile.TemporaryDirectory() as tmp:
            cwd = os.getcwd()
            os.chdir(tmp)
            try:
                path = ys.save_token("yeelink.light.color2", b"\x00\x00\x00\x01", b"\x01" * 16, "x")
                self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
            finally:
                os.chdir(cwd)

    @unittest.skipIf(os.name == "nt", "POSIX permissions only")
    def test_token_file_does_not_inherit_old_permissions(self):
        with temporary_cwd() as tmp:
            path = os.path.join(tmp, "yeelight_token_00000001.txt")
            other = os.path.join(tmp, "other")
            with open(other, "w") as handle:
                handle.write("untouched")
            os.chmod(other, 0o644)
            os.link(other, path)
            self.assertEqual(ys.save_token("m", b"\x00\x00\x00\x01", b"\x01" * 16, "x"), path)
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
            with open(other) as handle:
                self.assertEqual(handle.read(), "untouched")
            self.assertEqual(sorted(os.listdir(tmp)), ["other", "yeelight_token_00000001.txt"])

    def test_failed_save_keeps_old_file_and_leaves_no_temp(self):
        with temporary_cwd() as tmp:
            path = ys.save_token("old", b"\x00\x00\x00\x01", b"\x01" * 16, "x")
            with mock.patch("os.replace", side_effect=PermissionError(13, "denied")):
                with self.assertRaises(OSError):
                    ys.save_token("new", b"\x00\x00\x00\x01", b"\x02" * 16, "x")
            self.assertEqual(os.listdir(tmp), [os.path.basename(path)])
            with open(path) as handle:
                self.assertIn("model=old", handle.read())

    def test_valid_wifi_password(self):
        for good in ("12345678", "with space ~", "x" * 63, "aF" * 32):
            self.assertTrue(ys.valid_wifi_password(good), good)
        for bad in ("", "\x16", "1234567", "x" * 64, "a" * 65, "palavra-pássé", "abcdefgh\x16", "abcdefg\xe0K"):
            self.assertFalse(ys.valid_wifi_password(bad), bad)

    def test_valid_ssid(self):
        for good in ("Net", "Casa IoT", "é" * 16):
            self.assertTrue(ys.valid_ssid(good), good)
        for bad in ("", "a" * 33, "é" * 17, "Net\x16"):
            self.assertFalse(ys.valid_ssid(bad), bad)

    def test_visible_password_is_refused(self):
        def fallback(_prompt):
            warnings.warn("Can not control echo", getpass.GetPassWarning)
            self.fail("the password would have been read visibly")
        with mock.patch("getpass.getpass", side_effect=fallback):
            with self.assertRaises(ys.PasswordNotHidden):
                ys.ask_password("pw: ")

    def test_ssid_special_chars(self):
        self.assertFalse(ys.ssid_has_special_chars("Home_IoT2"))
        self.assertTrue(ys.ssid_has_special_chars("FELD-IOT"))


class FlowTests(unittest.TestCase):
    def run_flow(self, bulb, answers, extra_args=(), passwords=("secret-pass",)):
        args = ["--lang", "en", "--ip", "127.0.0.1", "--port", str(bulb.udp_port),
                "--bulb-ip", "127.0.0.1", "--lan-port", str(bulb.tcp_port), "--no-pause",
                *extra_args]
        out = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp, mock.patch("builtins.input", side_effect=answers), \
                mock.patch("getpass.getpass", side_effect=passwords), redirect_stdout(out):
            cwd = os.getcwd()
            os.chdir(tmp)
            try:
                code = ys.main(args)
                token_files = [f for f in os.listdir(tmp) if f.startswith("yeelight_token_")]
            finally:
                os.chdir(cwd)
        return code, out.getvalue(), token_files

    def test_full_flow(self):
        with FakeBulb() as bulb:
            code, out, files = self.run_flow(bulb, ["", "MyNet", "", ""])
        self.assertEqual(code, 0, out)
        self.assertTrue(bulb.lan_control)
        self.assertEqual(bulb.wifi["ssid"], "MyNet")
        self.assertIn("LAN control is working", out)
        self.assertEqual(len(files), 1)

    def test_flow_when_bulb_drops_network(self):
        with FakeBulb(drop_wifi_reply=True) as bulb:
            code, out, _ = self.run_flow(bulb, ["", "MyNet", "", ""])
        self.assertEqual(code, 0, out)
        self.assertIn("closed its network", out)

    def test_token_never_shown_when_save_fails(self):
        for answer, expected in (("", 1), ("n", 1), ("y", 0)):
            answers = ["", answer] + (["MyNet", "", ""] if expected == 0 else [])
            with self.subTest(answer=answer), FakeBulb() as bulb, \
                    mock.patch.object(ys, "save_token", side_effect=PermissionError(13, "denied")):
                code, out, _ = self.run_flow(bulb, answers)
                self.assertEqual(code, expected, out)
                self.assertNotIn(bulb.token.hex(), out)
                self.assertEqual(bulb.lan_control, expected == 0)

    def test_end_of_input_stops_everywhere(self):
        """EOF at any question must stop the tool and never send the Wi-Fi settings."""
        full = ["", "MyNet", ""]  # start, SSID, confirmation
        for count in range(len(full)):
            with self.subTest(question=count), FakeBulb() as bulb:
                code, out, _ = self.run_flow(bulb, full[:count] + [EOFError()])
                self.assertEqual(code, 1, out)
                self.assertIsNone(bulb.wifi)
        with FakeBulb() as bulb:
            code, out, _ = self.run_flow(bulb, ["", "MyNet"], passwords=[EOFError()])
            self.assertEqual(code, 1, out)
            self.assertIsNone(bulb.wifi)

    def test_invalid_password_is_asked_again(self):
        with FakeBulb() as bulb:
            code, out, _ = self.run_flow(bulb, ["", "MyNet", "", ""],
                                         passwords=["", "\x16", "short", "good-password"])
        self.assertEqual(code, 0, out)
        self.assertEqual(bulb.wifi["passwd"], "good-password")
        self.assertEqual(out.count("Invalid password"), 2)

    def test_messages_have_the_same_keys(self):
        self.assertEqual(set(ys.MESSAGES["en"]), set(ys.MESSAGES["pt"]))

    def test_choose_candidate(self):
        candidates = [("10.0.0.2", (b"\x00\x00\x00\x02", 0, b"\x01" * 16)),
                      ("10.0.0.3", (b"\x00\x00\x00\x03", 0, b"\x02" * 16))]
        out = io.StringIO()
        with mock.patch("builtins.input", side_effect=["9", "x", "2"]), redirect_stdout(out):
            ip, _ = ys.choose_candidate(candidates)
        self.assertEqual(ip, "10.0.0.3")

    def test_flow_non_yeelight_device_is_not_sent_wifi(self):
        with FakeBulb(model="evil\x1b[2J.device") as bulb:
            code, out, files = self.run_flow(bulb, ["", ""])
        self.assertEqual(code, 1)
        self.assertIsNone(bulb.wifi)
        self.assertNotIn("\x1b", out)
        self.assertEqual(files, [])

    def test_flow_already_configured(self):
        with FakeBulb(reveal_token=False) as bulb:
            code, out, _ = self.run_flow(bulb, [""])
        self.assertEqual(code, 1)
        self.assertIn("already set up", out)


if __name__ == "__main__":
    unittest.main()
