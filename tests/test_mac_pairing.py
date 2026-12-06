"""macOS-only tests for the adapter between CoreBluetooth, the SDK and the Worker."""
import contextlib
import io
import json
import runpy
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

module = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts/pair-mac.py"))
Radio, CB = module["Radio"], module["CB"]


def phone(name):
    return SimpleNamespace(identifier=lambda: name, maximumUpdateValueLength=lambda: 185)


class MacPairingTest(unittest.TestCase):
    def setUp(self):
        self.radio = Radio.alloc().init()
        self.radio.configure("homelink-000001", "fixture-sdk")
        self.radio.rx = SimpleNamespace(UUID=lambda: "rx")
        self.radio.tx = SimpleNamespace(UUID=lambda: "tx")
        self.radio.verify_char = SimpleNamespace(UUID=lambda: "verify")
        self.status = []
        self.manager = SimpleNamespace(isAdvertising=lambda: True, respondToRequest_withResult_=lambda _, s: self.status.append(s))
        self.phone = phone("selected phone")
        self.other = phone("other phone")

    def subscribe(self, central):
        self.radio.peripheralManager_central_didSubscribeToCharacteristic_(self.manager, central, self.radio.tx)

    def disconnect(self, central):
        self.radio.peripheralManager_central_didUnsubscribeFromCharacteristic_(self.manager, central, self.radio.tx)

    def test_advertisement_leaves_room_for_the_full_discovery_name(self):
        advertisements = []
        manager = SimpleNamespace(startAdvertising_=advertisements.append)
        self.radio.peripheralManager_didAddService_error_(manager, object(), None)
        self.assertEqual(advertisements, [{CB.CBAdvertisementDataLocalNameKey: self.radio.name}])

    def test_direct_preserves_full_advertised_name_on_start_and_reconnect(self):
        self.radio.configure("homelink-000001", "fixture-sdk", direct=True)
        advertisements = []
        manager = SimpleNamespace(startAdvertising_=advertisements.append, isAdvertising=lambda: False)
        self.radio.peripheralManager_didAddService_error_(manager, object(), None)
        self.subscribe(self.phone)
        self.radio.peripheralManager_central_didUnsubscribeFromCharacteristic_(manager, self.phone, self.radio.tx)
        expected = {CB.CBAdvertisementDataLocalNameKey: self.radio.name}
        self.assertEqual(advertisements, [expected, expected])

    def write(self, peer, characteristic, value):
        request = SimpleNamespace(central=lambda: peer, characteristic=lambda: characteristic,
                                  offset=lambda: 0, value=lambda: value)
        self.radio.peripheralManager_didReceiveWriteRequests_(self.manager, [request])
        return self.status[-1]

    def displayed_code(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.radio.peripheralManagerDidStartAdvertising_error_(self.manager, None)
        return json.loads(output.getvalue())["proof"]

    def test_unverified_subscriber_never_reserves_the_gadget(self):
        self.subscribe(self.other)
        self.assertIsNone(self.radio.central)
        self.assertEqual(self.write(self.other, self.radio.rx, b'{}'), CB.CBATTErrorInsufficientAuthorization)
        self.disconnect(self.other)
        self.assertEqual(self.write(self.phone, self.radio.verify_char, bytes.fromhex(self.displayed_code())),
                         CB.CBATTErrorSuccess)
        self.subscribe(self.phone)
        self.assertEqual(self.radio.central, self.phone)

    def test_wrong_verification_does_not_claim_the_gadget(self):
        self.assertEqual(self.write(self.other, self.radio.verify_char, b"invalid"), CB.CBATTErrorInsufficientAuthorization)
        self.assertIsNone(self.radio.owner_id)
        self.assertEqual(self.write(self.phone, self.radio.verify_char, self.displayed_code().upper().encode()),
                         CB.CBATTErrorSuccess)
        self.assertEqual(self.radio.owner_id, self.phone.identifier())

    def test_only_verified_phone_can_reconnect_and_send_protocol_messages(self):
        code = bytes.fromhex(self.displayed_code())
        self.assertEqual(self.write(self.phone, self.radio.verify_char, code), CB.CBATTErrorSuccess)
        self.assertEqual(self.write(self.other, self.radio.verify_char, code), CB.CBATTErrorInsufficientAuthorization)
        self.subscribe(self.other)
        self.assertIsNone(self.radio.central)
        self.subscribe(self.phone)
        self.disconnect(self.phone)
        self.subscribe(self.other)
        self.assertIsNone(self.radio.central)
        self.subscribe(self.phone)
        received = []
        self.radio.controller = SimpleNamespace(handle_message=received.append)
        self.assertEqual(self.write(self.other, self.radio.rx, b'{}'), CB.CBATTErrorInsufficientAuthorization)
        self.assertEqual(self.write(self.phone, self.radio.rx, b'{"action":"get_device_info"}'), CB.CBATTErrorSuccess)
        self.assertEqual(received, [b'{"action":"get_device_info"}'])

    def test_proof_characteristic_requires_an_encrypted_write_with_response(self):
        services = []
        self.radio.peripheralManagerDidUpdateState_(SimpleNamespace(state=lambda: CB.CBManagerStatePoweredOn,
                                                                    addService_=services.append))
        characteristic, = [item for item in services[0].characteristics()
                           if item.UUID().UUIDString().lower() == module["VERIFY"]]
        self.assertEqual(characteristic.properties(), CB.CBCharacteristicPropertyWrite)
        self.assertEqual(characteristic.permissions(), CB.CBAttributePermissionsWriteEncryptionRequired)
        self.assertEqual(characteristic.descriptors()[0].value(), "MuseKnock verification")

    def test_direct_mode_requires_mac_approval_before_forwarding_hello(self):
        for decision in (0, 1):
            with self.subTest(decision=decision):
                self.radio.configure("homelink-000001", "fixture-sdk", direct=True)
                self.subscribe(self.phone)
                self.subscribe(self.other)
                received = []
                self.radio.controller = SimpleNamespace(handle_message=received.append)
                result = [None]
                dialog = SimpleNamespace(poll=lambda: result[0])
                hello = b'{"action":"pairing_client_hello"}'
                with patch.dict(module["Radio"].flush.__globals__, confirm_phone=lambda name: dialog):
                    self.write(self.phone, self.radio.rx, b'{"action":"get_device_info"}')
                    self.write(self.phone, self.radio.rx, hello)
                    self.write(self.phone, self.radio.rx, b'{"action":"pairing_encrypted"}')
                    self.assertEqual(self.write(self.other, self.radio.rx, hello), CB.CBATTErrorInsufficientAuthorization)
                    self.radio.flush()
                    self.assertEqual(received, [b'{"action":"get_device_info"}'])
                    result[0] = decision
                    self.radio.flush()
                self.assertEqual(hello in received, decision == 0)
                self.assertEqual(self.radio.owner_id, self.phone.identifier() if decision == 0 else None)

    def test_disconnect_invalidates_direct_approval(self):
        self.radio.configure("homelink-000001", "fixture-sdk", direct=True)
        self.subscribe(self.phone)
        terminated = []
        dialog = SimpleNamespace(poll=lambda: None, terminate=lambda: terminated.append(True), wait=lambda: 0)
        with patch.dict(module["Radio"].flush.__globals__, confirm_phone=lambda name: dialog):
            self.write(self.phone, self.radio.rx, b'{"action":"pairing_client_hello"}')
            self.disconnect(self.phone)
            self.subscribe(self.other)
            self.radio.flush()
        self.assertEqual(terminated, [True])
        self.assertIsNone(self.radio.owner_id)

    def test_network_probe_observes_recovery(self):
        network = module["Network"]()
        with patch.dict(module["Network"].is_online.__globals__, is_online=iter([False, True]).__next__):
            self.assertFalse(network.is_online())
            self.assertTrue(network.is_online())

    def test_notifications_are_spaced_like_the_upstream_linux_transport(self):
        sent = []
        now = [0.0]
        self.radio.central = self.phone
        self.radio.manager = SimpleNamespace(
            updateValue_forCharacteristic_onSubscribedCentrals_=
            lambda packet, characteristic, centrals: sent.append(packet) or True)
        self.radio.send_packets([b"first", b"second", b"third"])

        with patch.object(module["time"], "monotonic", side_effect=lambda: now[0]):
            for instant, expected in ((0.0, [b"first"]),
                                      (0.049, [b"first"]),
                                      (0.05, [b"first", b"second"]),
                                      (0.099, [b"first", b"second"]),
                                      (0.10, [b"first", b"second", b"third"])):
                now[0] = instant
                self.radio.flush()
                self.assertEqual(sent, expected)

    def test_failed_notification_retries_without_losing_or_reordering_packets(self):
        attempts = []
        outcomes = iter([False, True, True])
        now = [0.0]
        self.radio.central = self.phone

        def update(packet, characteristic, centrals):
            attempts.append(packet)
            return next(outcomes)

        self.radio.manager = SimpleNamespace(updateValue_forCharacteristic_onSubscribedCentrals_=update)
        self.radio.send_packets([b"first", b"second"])
        with patch.object(module["time"], "monotonic", side_effect=lambda: now[0]):
            self.radio.flush()
            self.radio.flush()
            now[0] = 0.05
            self.radio.flush()
        self.assertEqual(attempts, [b"first", b"first", b"second"])

    def test_device_info_response_reassembles_after_paced_notifications(self):
        sent = []
        now = [0.0]
        self.radio.central = self.phone
        self.radio.controller._network = SimpleNamespace(is_online=lambda: True)
        self.radio.manager = SimpleNamespace(
            updateValue_forCharacteristic_onSubscribedCentrals_=
            lambda packet, characteristic, centrals: sent.append(packet) or True)
        with contextlib.redirect_stdout(io.StringIO()), patch.object(
                module["time"], "monotonic", side_effect=lambda: now[0]):
            self.radio.inspect_discovery(b'{"action":"get_device_info"}')
            while self.radio.pending is not None or not self.radio.outbox.empty():
                self.radio.flush()
                now[0] += 0.05

        assembler = module["ChunkAssembler"]()
        responses = [response for packet in sent if (response := assembler.feed(packet)) is not None]
        self.assertGreater(len(sent), 1)
        self.assertEqual(len(responses), 1)
        info = json.loads(responses[0])
        self.assertEqual(info["type"], "device_info")
        self.assertEqual(info["node_id"], "homelink-000001")
        self.assertEqual(info["model"], "hatch_link")

    def test_provision_releases_only_device_refresh_and_requires_worker_ack(self):
        creds = SimpleNamespace(refresh_token="fixture-refresh", access_token="fixture-access", username="fixture-user")
        self.write(self.phone, self.radio.verify_char, bytes.fromhex(self.displayed_code()))
        self.subscribe(self.phone)
        for reply in ("saved\n", ""):
            out = io.StringIO()
            with contextlib.redirect_stdout(out), patch.object(sys, "stdin", io.StringIO(reply)):
                if reply:
                    self.radio.provision(creds, lambda save: save())
                else:
                    with self.assertRaises(module["ProvisionFailed"]):
                        self.radio.provision(creds, lambda save: save())
            self.assertEqual(json.loads(out.getvalue()), {"refreshToken": "fixture-refresh"})

    def test_disconnected_session_never_releases_credentials(self):
        self.radio.stopped = "disconnected"
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(module["ProvisionFailed"]):
            self.radio.provision(SimpleNamespace(refresh_token="fixture-refresh"), lambda save: save())
        self.assertEqual(out.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
