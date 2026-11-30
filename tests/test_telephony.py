import configparser
import json
import os
import re
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from voxdesk.pbx import prepare


CONFIG = Path(__file__).resolve().parents[1] / "telephony" / "asterisk"


class RouteTests(unittest.TestCase):
    def test_only_two_authenticated_local_endpoints_share_the_loopback_transport(self):
        sip = (CONFIG / "pjsip.conf").read_text(encoding="utf-8")
        self.assertEqual(re.findall(r"^bind=(.+)$", sip, re.M), ["127.0.0.1:5060"])
        self.assertIn("protocol=udp", sip)
        self.assertIn("context=voxdesk-local", sip)
        self.assertIn("direct_media=no", sip)
        self.assertIn("media_address=127.0.0.1\nbind_rtp_to_media_address=yes", sip)
        self.assertIn("disallow=all\nallow=ulaw", sip)
        self.assertEqual(re.findall(r"^\[(\d+)\]\(local-phone\)", sip, re.M), ["1001", "1002"])
        for number in ("1001", "1002"):
            self.assertIn(f"[{number}](local-phone)\nauth=auth-{number}\naors={number}", sip)
            self.assertIn(f"[{number}](single-contact)", sip)
        self.assertIn('#include "sip-auth.conf"', sip)
        self.assertNotIn("password=", sip)

    def test_routes_are_explicit_and_echo_is_independent_of_stasis(self):
        dialplan = (CONFIG / "extensions.conf").read_text(encoding="utf-8")
        self.assertIn("[voxdesk-local]", dialplan)
        self.assertEqual(re.findall(r"^exten => ([^,]+),", dialplan, re.M), ["1001", "1002", "6000", "6001", "6002"])
        for number in ("1001", "1002"):
            self.assertIn(f"{number},1,Dial(PJSIP/{number},25)", dialplan)
        self.assertIn("6000,1,Stasis(voxdesk-ai,receptionist)\n same => n,Hangup()", dialplan)
        self.assertIn("6001,1,Stasis(voxdesk-probe,part2)\n same => n,Hangup()", dialplan)
        self.assertIn("6002,1,Answer()\n same => n,Echo()\n same => n,Hangup()", dialplan)

    def test_rtp_range_is_narrow_and_does_not_overlap_client_ports(self):
        config = configparser.ConfigParser()
        config.read(CONFIG / "rtp.conf")
        self.assertEqual((config.getint("general", "rtpstart"), config.getint("general", "rtpend")), (10000, 10019))
        self.assertTrue(config.getboolean("general", "strictrtp"))
        self.assertFalse(config.getboolean("general", "icesupport"))


class ProfileTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "local pbx"

    def test_clients_and_pbx_use_matching_private_credentials_and_distinct_ports(self):
        prepare(self.path, {})
        passwords = json.loads((self.path / "credentials.json").read_text())
        self.assertEqual(len(set(passwords.values())), 3)
        self.assertTrue(all(len(password) >= 32 for password in passwords.values()))
        auth = configparser.ConfigParser()
        auth.read(self.path / "etc" / "sip-auth.conf")
        for number, sip_port, rtp_port in (("1001", 5062, 12000), ("1002", 5064, 12004)):
            phone = configparser.ConfigParser()
            phone.read(self.path / "phones" / number / "linphonerc")
            self.assertEqual(phone["proxy_0"]["reg_identity"], f"sip:{number}@127.0.0.1")
            self.assertEqual(phone["proxy_0"]["reg_proxy"], "sip:127.0.0.1:5060;transport=udp")
            self.assertEqual(phone["auth_info_0"]["passwd"], auth[f"auth-{number}"]["password"])
            self.assertEqual(phone.getint("sip", "sip_port"), sip_port)
            self.assertEqual(phone.getint("rtp", "audio_rtp_port"), rtp_port)
            self.assertEqual(phone["rtp"]["bind_address"], "127.0.0.1")
        auth.read(self.path / "etc" / "ari-user.conf")
        self.assertEqual(auth["voxdesk"]["password"], passwords["ari"])
        self.assertFalse(auth.getboolean("voxdesk", "read_only"))
        if os.name == "posix":
            for path in (self.path, *self.path.rglob("*")):
                self.assertEqual(path.stat().st_mode & 0o077, 0, path)

    def test_startup_is_private_and_never_uses_sample_system_configs(self):
        prepare(self.path, {})
        private_config = self.path / "etc"
        master = (private_config / "asterisk.conf").read_text(encoding="utf-8")
        self.assertIn(f"astetcdir => {self.path.resolve().as_posix()}/etc", master)
        self.assertNotIn("@PBX@", master)
        settings = configparser.ConfigParser()
        settings.read(private_config / "http.conf")
        self.assertEqual(settings["general"]["bindaddr"], "127.0.0.1")
        self.assertEqual(settings.getint("general", "bindport"), 8088)
        self.assertIn('enabled=yes', (private_config / "ari.conf").read_text())
        self.assertIn('#include "ari-user.conf"', (private_config / "ari.conf").read_text())
        self.assertIn("autoload=no", (private_config / "modules.conf").read_text())
        self.assertIn("enabled=no", (private_config / "manager.conf").read_text())

    def test_rejects_bad_environment_values_and_never_overwrites_a_profile(self):
        for value in ("short", "A" * 32 + "\n[invalid]"):
            with self.assertRaisesRegex(ValueError, "URL-safe"):
                prepare(self.path, {"VOXDESK_ARI_PASSWORD": value})
        override = "unit-test-override-only-00000001"
        with self.assertRaisesRegex(ValueError, "different password"):
            prepare(self.path, {"VOXDESK_SIP_1001_PASSWORD": override, "VOXDESK_SIP_1002_PASSWORD": override})
        self.assertFalse(self.path.exists())
        prepare(self.path, {"VOXDESK_ARI_PASSWORD": override})
        with self.assertRaisesRegex(ValueError, "Nothing overwritten"):
            prepare(self.path, {})
        self.assertEqual(json.loads((self.path / "credentials.json").read_text())["ari"], override)