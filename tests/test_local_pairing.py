import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace

scripts = Path(__file__).resolve().parents[1] / "scripts"
with patch.object(sys, "path", [str(scripts), *sys.path]):
    from local_pairing import LocalSetupController
    from press_pairing import PressPairingSession
from musegadget.identity import Identity
from musegadget.pairing import PairingState


class LocalPairingTest(unittest.TestCase):
    def setUp(self):
        identity = Identity("02:00:00:00:00:01")
        self.session = PressPairingSession(node_id=identity.setup_node_id, device_id=identity.device_id,
                                           firmware_version="1.0.0", mac=identity.mac)
        self.saved = []
        self.status = []
        self.completed = []
        self.controller = LocalSetupController(
            identity=identity, pairing=self.session, transport=SimpleNamespace(), version="1.0.0",
            network=None, provision=None, request_press=None, on_complete=lambda: self.completed.append(True),
            save_local=lambda node, data: self.saved.append((node, data)))
        self.controller.send_status = lambda status, *args: self.status.append(status)
        self.credentials = {"action": "provision_v2", "access_token": "test-access",
                            "refresh_token": "test-refresh", "token_type": "device"}

    def provision(self):
        self.controller.handle_message(json.dumps(self.credentials).encode(), decrypted=True)

    def approve(self):
        self.session._state = PairingState.READY
        self.session._deadline = self.session._clock() + 60

    def test_local_setup_commits_once_before_success(self):
        self.assertEqual(self.controller.device_info()["wifi"], "none")
        self.provision()
        self.assertFalse(self.saved)
        self.approve()
        self.provision()
        self.assertEqual(self.completed, [True])
        self.assertEqual(self.status[-1], "auth_ok")
        node, data = self.saved[0]
        self.assertEqual(node, "homelink-000001")
        self.assertEqual(data["refresh_token"], "test-refresh")
        self.assertEqual(len(bytes.fromhex(data["proof_key"])), 32)
        self.provision()
        self.assertEqual(len(self.saved), 1)

    def test_storage_failure_never_acknowledges_success(self):
        self.approve()
        self.controller.save_local = lambda *_: (_ for _ in ()).throw(OSError())
        self.provision()
        self.assertEqual(self.status, ["error_storage"])
        self.assertFalse(self.completed)

    def test_wifi_payload_is_refused(self):
        self.approve()
        self.credentials["ssid"] = "unexpected"
        self.provision()
        self.assertEqual(self.status, ["error_wifi_unsupported"])
        self.assertFalse(self.saved)
