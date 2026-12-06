"""One-shot BLE validation. The Mac stores a newly paired test gadget in Keychain."""
import json
import re
import subprocess

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from press_pairing import PressSetupController


def ask_sdk_token():
    dialog = '''text returned of (display dialog "Gadget SDK トークンを入力してください。Mac と iPhone で直接ペアリングし、発行された検証端末の認証情報をこの Mac のキーチェーンに保存します。" with title "MuseKnock ローカル検証" default answer "" with hidden answer buttons {"キャンセル", "開始"} default button "開始" cancel button "キャンセル")'''
    result = subprocess.run(["/usr/bin/osascript", "-e", dialog], stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, text=True)
    if result.returncode:
        raise RuntimeError("ローカル検証のトークン入力がキャンセルされました。")
    token = result.stdout.strip()
    if not re.fullmatch(r"mgst_[A-Za-z0-9_-]{42}[AEIMQUYcgkosw048]", token):
        raise RuntimeError("Gadget SDK トークンの形式を確認してください。")
    return token


def save_to_keychain(node, credentials):
    import Security as sec
    from Foundation import NSData

    payload = json.dumps(credentials, separators=(",", ":")).encode()
    item = {
        sec.kSecClass: sec.kSecClassGenericPassword,
        sec.kSecAttrService: "MuseKnock Local Pairing",
        sec.kSecAttrAccount: node,
        sec.kSecAttrAccessible: sec.kSecAttrAccessibleWhenUnlockedThisDeviceOnly,
        sec.kSecValueData: NSData.dataWithBytes_length_(payload, len(payload)),
    }
    status, _ = sec.SecItemAdd(item, None)
    if status != sec.errSecSuccess:
        raise OSError(f"Keychain OSStatus {status}")


class LocalSetupController(PressSetupController):
    def __init__(self, *, save_local, **kwargs):
        super().__init__(**kwargs)
        self.save_local = save_local
        self.saved = False

    def device_info(self):
        return {"type": "device_info", "node_id": self._identity.setup_node_id,
                "version": self._version, "build_sha": "", **self._pairing.device_info(),
                "wifi": "none", "mgcommands": 1}

    def _handle_wifi_scan(self):
        self.send_status("error_wifi_unsupported")

    def _handle_provision(self, command):
        if self.saved:
            self.send_status("error_pairing_confirm_required")
            return
        if any(command.get(k, "") != "" for k in ("ssid", "password")):
            self.send_status("error_wifi_unsupported")
            return
        if command.get("token_type") != "device" or not all(
                isinstance(command.get(k), str) and command[k] for k in ("access_token", "refresh_token")):
            self.send_status("error_missing_credentials")
            return
        generation = self._pairing.mark_provisioning()
        if not generation:
            self.send_status("error_pairing_confirm_required")
            return
        node = self._identity.setup_node_id
        key = HKDF(algorithm=hashes.SHA256(), length=32, salt=b"mg token proof v1",
                   info=node.encode()).derive(command["access_token"].encode())
        record = {"node_id": node, "access_token": command["access_token"], "refresh_token": command["refresh_token"],
                  "proof_key": key.hex(), "setup_complete": True, "wifi_skipped": True}

        def save():
            self.save_local(node, record)
            self.saved = True
            return True

        try:
            committed = self._pairing.commit_provisioning(generation, save)
        except Exception:
            self.send_status("error_storage", generation)
            return
        if not committed:
            return
        self.send_status("auth_ok", generation)
        self._on_complete()
