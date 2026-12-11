import asyncio
import os
import stat
import tempfile
import types
import unittest
from unittest.mock import patch

import platform
from hosts.core import HostError
from hosts.sd import DELETE_FILE_ACTION, FORMAT_SD_ACTION, SDHost
from keystore.core import KeyStoreError
from keystore.flash import FlashKeyStore
from keystore.sdcard import SDKeyStore


class DummyGUI:
    def __init__(self, menu_responses=None, delete_choice=None, prompt_responses=None):
        self.menus = []
        self.prompts = []
        self.alerts = []
        self.loaders = []
        self._menu_responses = list(menu_responses or [])
        self._delete_choice = delete_choice
        self._prompt_responses = list(prompt_responses if prompt_responses is not None else [True])

    async def menu(self, buttons, **kwargs):
        self.menus.append((buttons, kwargs))
        if kwargs.get("title") == "Delete SD card file":
            if callable(self._delete_choice):
                return self._delete_choice(buttons)
            if self._delete_choice is not None:
                return self._delete_choice
            return buttons[0][0]
        if self._menu_responses:
            return self._menu_responses.pop(0)
        return None

    async def prompt(self, title, msg):
        self.prompts.append((title, msg))
        if self._prompt_responses:
            return self._prompt_responses.pop(0)
        return False

    async def alert(self, title, msg):
        self.alerts.append((title, msg))

    def show_loader(self, text="", title=""):
        self.loaders.append(("show", title, text))

    def hide_loader(self):
        self.loaders.append(("hide",))


class DummyManager:
    def __init__(self, gui):
        self.gui = gui


class FakeBlockSD:
    def __init__(self, block_count=150, block_size=512, fail_at_offset=None, present=True):
        self.block_count = block_count
        self.block_size = block_size
        self.fail_at_offset = fail_at_offset
        self._present = present
        self.powered = False
        self.power_history = []
        self.storage = bytearray(b"PSBT_TX_AND_WALLET_DESCRIPTOR_SECRET" * ((block_count * block_size) // 36 + 1))[: block_count * block_size]
        self.writes = []

    def present(self):
        return self._present

    def power(self, state):
        self.powered = bool(state)
        self.power_history.append(bool(state))

    def ioctl(self, op, arg):
        if op == 4:
            return self.block_count
        if op == 5:
            return self.block_size
        raise ValueError("unexpected ioctl %r" % (op,))

    def writeblocks(self, offset, buf):
        if self.fail_at_offset is not None and offset >= self.fail_at_offset:
            raise OSError("SD write I/O failure")
        data = bytes(buf)
        start = offset * self.block_size
        end = start + len(data)
        if end > len(self.storage):
            raise OSError("write out of bounds")
        self.storage[start:end] = data
        self.writes.append((offset, len(data)))


class FakeLED:
    def __init__(self):
        self.events = []

    def on(self):
        self.events.append("on")

    def off(self):
        self.events.append("off")


class SDHostDeleteAndFormatTest(unittest.TestCase):
    def _make_host(self, tmp, gui):
        ram_dir = os.path.join(tmp, "ram")
        sd_dir = os.path.join(tmp, "sd")
        os.makedirs(ram_dir, exist_ok=True)
        os.makedirs(sd_dir, exist_ok=True)
        host = SDHost(ram_dir, sdpath=sd_dir)
        host.manager = DummyManager(gui)
        return host, sd_dir

    def test_select_file_menu_has_separate_management_section(self):
        with tempfile.TemporaryDirectory() as tmp:
            gui = DummyGUI(menu_responses=[None])
            host, sd_dir = self._make_host(tmp, gui)
            with open(os.path.join(sd_dir, "tx.psbt"), "wb") as f:
                f.write(b"psbt\xffunsigned")
            with open(os.path.join(sd_dir, "wallet.json"), "wb") as f:
                f.write(b'{"descriptor":"wpkh(xpub...)"}')

            selected = asyncio.run(host.select_file([".psbt", ".txt", ".json"]))
            self.assertIsNone(selected)

            buttons = gui.menus[0][0]
            self.assertIn((None, None), buttons)
            self.assertIn((None, "SD card management"), buttons)
            action_values = [b[0] for b in buttons]
            self.assertIn(DELETE_FILE_ACTION, action_values)
            self.assertIn(FORMAT_SD_ACTION, action_values)

    def test_delete_psbt_and_descriptor_overwrites_zero_bytes_before_unlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            gui = DummyGUI(
                menu_responses=[DELETE_FILE_ACTION, DELETE_FILE_ACTION, None],
                delete_choice=lambda btns: btns[0][0],
                prompt_responses=[True, True],
            )
            host, sd_dir = self._make_host(tmp, gui)
            psbt_path = os.path.join(sd_dir, "a_tx.psbt")
            desc_path = os.path.join(sd_dir, "b_wallet.json")
            keep_path = os.path.join(sd_dir, "c_keep.txt")
            with open(psbt_path, "wb") as f:
                f.write(b"SENSITIVE_PSBT_DATA" * 300)
            with open(desc_path, "wb") as f:
                f.write(b'{"descriptor":"wsh(sortedmulti(2,xpubA,xpubB))"}')
            with open(keep_path, "wb") as f:
                f.write(b"keep-me")

            observed_before_unlink = {}
            real_remove = os.remove

            def spy_remove(path):
                with open(path, "rb") as rf:
                    observed_before_unlink[os.path.basename(path)] = rf.read()
                real_remove(path)

            with patch("platform.os.remove", side_effect=spy_remove):
                selected = asyncio.run(host.select_file([".psbt", ".txt", ".json"]))

            self.assertIsNone(selected)
            self.assertFalse(os.path.exists(psbt_path))
            self.assertFalse(os.path.exists(desc_path))
            self.assertTrue(os.path.exists(keep_path))

            self.assertEqual(
                observed_before_unlink["a_tx.psbt"],
                b"\x00" * (len(b"SENSITIVE_PSBT_DATA") * 300),
            )
            self.assertEqual(
                observed_before_unlink["b_wallet.json"],
                b"\x00" * len(b'{"descriptor":"wsh(sortedmulti(2,xpubA,xpubB))"}'),
            )
            self.assertEqual(len(gui.alerts), 2)
            self.assertEqual(gui.alerts[0][0], "Deleted")
            self.assertEqual(gui.alerts[1][0], "Deleted")

    def test_delete_cancelled_preserves_file_and_contents(self):
        with tempfile.TemporaryDirectory() as tmp:
            gui = DummyGUI(
                menu_responses=[DELETE_FILE_ACTION, None],
                prompt_responses=[False],
            )
            host, sd_dir = self._make_host(tmp, gui)
            tx_path = os.path.join(sd_dir, "tx.psbt")
            payload = b"psbt\xfforiginal-bytes"
            with open(tx_path, "wb") as f:
                f.write(payload)

            selected = asyncio.run(host.select_file([".psbt"]))
            self.assertIsNone(selected)
            self.assertTrue(os.path.exists(tx_path))
            with open(tx_path, "rb") as f:
                self.assertEqual(f.read(), payload)
            self.assertEqual(gui.alerts, [])

    def test_deleting_last_file_returns_none_cleanly(self):
        with tempfile.TemporaryDirectory() as tmp:
            gui = DummyGUI(
                menu_responses=[DELETE_FILE_ACTION],
                prompt_responses=[True],
            )
            host, sd_dir = self._make_host(tmp, gui)
            only_path = os.path.join(sd_dir, "only.psbt")
            with open(only_path, "wb") as f:
                f.write(b"psbt\xfflast")

            selected = asyncio.run(host.select_file([".psbt"]))
            self.assertIsNone(selected)
            self.assertFalse(os.path.exists(only_path))

    def test_empty_sd_raises_host_error_on_initial_select(self):
        with tempfile.TemporaryDirectory() as tmp:
            gui = DummyGUI()
            host, sd_dir = self._make_host(tmp, gui)
            with open(os.path.join(sd_dir, "notes.bin"), "wb") as f:
                f.write(b"ignored")

            with self.assertRaises(HostError):
                asyncio.run(host.select_file([".psbt", ".txt", ".json"]))

    def test_normal_file_selection_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            sd_dir = os.path.join(tmp, "sd")
            os.makedirs(sd_dir, exist_ok=True)
            tx_path = sd_dir.rstrip("/") + "/spend.psbt"
            with open(tx_path, "wb") as f:
                f.write(b"psbt\xffspend")
            gui = DummyGUI(menu_responses=[tx_path])
            host = SDHost(os.path.join(tmp, "ram"), sdpath=sd_dir)
            host.manager = DummyManager(gui)

            selected = asyncio.run(host.select_file([".psbt"]))
            self.assertEqual(selected, tx_path)

    def test_delete_rejects_path_traversal_outside_sdpath(self):
        with tempfile.TemporaryDirectory() as tmp:
            outside_path = os.path.join(tmp, "wallet_config.json")
            with open(outside_path, "wb") as f:
                f.write(b"PROTECTED_WALLET_CONFIG")

            traversal = os.path.join(tmp, "sd") + "/../wallet_config.json"
            gui = DummyGUI(delete_choice=traversal, prompt_responses=[True])
            host, sd_dir = self._make_host(tmp, gui)
            with open(os.path.join(sd_dir, "tx.psbt"), "wb") as f:
                f.write(b"psbt")

            with self.assertRaises(HostError):
                asyncio.run(host.delete_file(["tx.psbt"]))

            with open(outside_path, "rb") as f:
                self.assertEqual(f.read(), b"PROTECTED_WALLET_CONFIG")

    def test_delete_readonly_file_raises_host_error_without_false_success(self):
        with tempfile.TemporaryDirectory() as tmp:
            gui = DummyGUI(
                menu_responses=[DELETE_FILE_ACTION],
                prompt_responses=[True],
            )
            host, sd_dir = self._make_host(tmp, gui)
            ro_path = os.path.join(sd_dir, "readonly.psbt")
            with open(ro_path, "wb") as f:
                f.write(b"readonly-psbt-secret")
            os.chmod(ro_path, stat.S_IREAD)
            try:
                with self.assertRaises(HostError):
                    asyncio.run(host.select_file([".psbt"]))
                self.assertEqual(gui.alerts, [])
                self.assertTrue(os.path.exists(ro_path))
            finally:
                os.chmod(ro_path, stat.S_IWRITE | stat.S_IREAD)

    def test_delete_missing_file_race_raises_host_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            gui = DummyGUI(prompt_responses=[True])
            host, sd_dir = self._make_host(tmp, gui)
            with self.assertRaises(HostError):
                asyncio.run(host.delete_file(["vanished.psbt"]))
            self.assertEqual(gui.alerts, [])

    def test_format_sd_wipes_all_files_and_subdirs_and_preserves_unrelated_wallet_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            wallet_cfg_dir = os.path.join(tmp, "flash_wallets")
            os.makedirs(wallet_cfg_dir, exist_ok=True)
            wallet_cfg = os.path.join(wallet_cfg_dir, "descriptor")
            with open(wallet_cfg, "wb") as f:
                f.write(b"ENCRYPTED_INTERNAL_WALLET_CONFIG")

            gui = DummyGUI(
                menu_responses=[FORMAT_SD_ACTION],
                prompt_responses=[True],
            )
            host, sd_dir = self._make_host(tmp, gui)
            sub_dir = os.path.join(sd_dir, "nested", "deeper")
            os.makedirs(sub_dir, exist_ok=True)
            files = {
                os.path.join(sd_dir, "tx.psbt"): b"PSBT_PAYLOAD" * 50,
                os.path.join(sd_dir, "wallet.json"): b'{"descriptor":"tr(xpub...)"}',
                os.path.join(sd_dir, "backup.dat"): b"RAW_BACKUP_BYTES",
                os.path.join(sub_dir, "old.txt"): b"OLD_TX_HISTORY",
            }
            for p, content in files.items():
                with open(p, "wb") as f:
                    f.write(content)

            wiped_bytes = {}
            real_remove = os.remove

            def spy_remove(path):
                with open(path, "rb") as rf:
                    wiped_bytes[os.path.abspath(path)] = rf.read()
                real_remove(path)

            with patch("platform.os.remove", side_effect=spy_remove):
                selected = asyncio.run(host.select_file([".psbt", ".txt", ".json"]))

            self.assertIsNone(selected)
            self.assertTrue(os.path.isdir(sd_dir))
            self.assertEqual(os.listdir(sd_dir), [])
            for p, content in files.items():
                self.assertEqual(wiped_bytes[os.path.abspath(p)], b"\x00" * len(content))

            with open(wallet_cfg, "rb") as f:
                self.assertEqual(f.read(), b"ENCRYPTED_INTERNAL_WALLET_CONFIG")
            self.assertEqual(gui.alerts[0][0], "SD card formatted")

    def test_format_sd_from_delete_submenu(self):
        with tempfile.TemporaryDirectory() as tmp:
            gui = DummyGUI(
                menu_responses=[DELETE_FILE_ACTION],
                delete_choice=FORMAT_SD_ACTION,
                prompt_responses=[True],
            )
            host, sd_dir = self._make_host(tmp, gui)
            with open(os.path.join(sd_dir, "tx.psbt"), "wb") as f:
                f.write(b"psbt\xffdata")
            with open(os.path.join(sd_dir, "extra.bin"), "wb") as f:
                f.write(b"extra-data")

            selected = asyncio.run(host.select_file([".psbt"]))
            self.assertIsNone(selected)
            self.assertEqual(os.listdir(sd_dir), [])

    def test_format_sd_cancelled_leaves_all_files_intact(self):
        with tempfile.TemporaryDirectory() as tmp:
            gui = DummyGUI(
                menu_responses=[FORMAT_SD_ACTION, None],
                prompt_responses=[False],
            )
            host, sd_dir = self._make_host(tmp, gui)
            p = os.path.join(sd_dir, "tx.psbt")
            with open(p, "wb") as f:
                f.write(b"UNTOUCHED_PSBT")

            selected = asyncio.run(host.select_file([".psbt"]))
            self.assertIsNone(selected)
            with open(p, "rb") as f:
                self.assertEqual(f.read(), b"UNTOUCHED_PSBT")

    def test_format_sd_missing_card_fails_cleanly(self):
        with tempfile.TemporaryDirectory() as tmp:
            gui = DummyGUI(prompt_responses=[True])
            host, _ = self._make_host(tmp, gui)
            fake_sd = types.SimpleNamespace(is_present=False)
            with patch.object(platform, "sdcard", fake_sd):
                with self.assertRaises(HostError):
                    asyncio.run(host.format_sd_card())

    def test_settings_menu_format_sd_and_toggle_save(self):
        with tempfile.TemporaryDirectory() as tmp:
            gui = DummyGUI()
            host, sd_dir = self._make_host(tmp, gui)
            with open(os.path.join(sd_dir, "descriptor.json"), "wb") as f:
                f.write(b'{"descriptor":"wpkh(...)"}')

            saved = []

            def fake_save_settings(ks):
                saved.append(dict(host.settings))

            host.save_settings = fake_save_settings

            responses = [FORMAT_SD_ACTION, True, None, [False], None]
            shown = []

            async def show_screen(scr):
                shown.append(type(scr).__name__)
                return responses.pop(0)

            with patch("hosts.sd.HostSettings", lambda controls, title="": types.SimpleNamespace(controls=controls, title=title, next_y=100, set_value=lambda v: None)), \
                 patch("hosts.sd.Prompt", lambda *a, **kw: types.SimpleNamespace(args=a, kwargs=kw)), \
                 patch("hosts.sd.Alert", lambda *a, **kw: types.SimpleNamespace(args=a, kwargs=kw)):
                asyncio.run(host.settings_menu(show_screen, object()))

            self.assertEqual(os.listdir(sd_dir), [])
            self.assertEqual(saved, [{"enabled": False}])


class PlatformSecureDeleteAndHardwareFormatTest(unittest.TestCase):
    def test_secure_delete_file_zero_byte_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            empty = os.path.join(tmp, "empty.psbt")
            with open(empty, "wb"):
                pass
            platform.secure_delete_file(empty)
            self.assertFalse(os.path.exists(empty))

    def test_secure_delete_file_rejects_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            sub = os.path.join(tmp, "dir")
            os.makedirs(sub)
            with self.assertRaises(OSError):
                platform.secure_delete_file(sub)
            self.assertTrue(os.path.isdir(sub))

    def test_secure_delete_file_handles_partial_writes_and_rejects_zero_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "multi.psbt")
            size = platform.SECURE_DELETE_CHUNK_SIZE * 2 + 123
            with open(path, "wb") as f:
                f.write(b"A" * size)

            real_open = open

            class PartialWriter:
                def __init__(self, inner, limit):
                    self._inner = inner
                    self._limit = limit

                def write(self, data):
                    chunk = bytes(data)[: self._limit]
                    return self._inner.write(chunk)

                def flush(self):
                    self._inner.flush()

                def fileno(self):
                    return self._inner.fileno()

                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    self._inner.close()

            observed = {}
            real_remove = os.remove

            def spy_remove(p):
                with real_open(p, "rb") as rf:
                    observed["bytes"] = rf.read()
                real_remove(p)

            with patch("builtins.open", side_effect=lambda p, m="r", *a, **kw: PartialWriter(real_open(p, m, *a, **kw), 500) if m == "r+b" else real_open(p, m, *a, **kw)), \
                 patch("platform.os.remove", side_effect=spy_remove):
                platform.secure_delete_file(path)

            self.assertEqual(observed["bytes"], b"\x00" * size)

            # Now verify a zero-byte short write raises and does NOT unlink
            path2 = os.path.join(tmp, "stalled.psbt")
            with open(path2, "wb") as f:
                f.write(b"SECRET")

            with patch("builtins.open", side_effect=lambda p, m="r", *a, **kw: PartialWriter(real_open(p, m, *a, **kw), 0) if m == "r+b" else real_open(p, m, *a, **kw)):
                with self.assertRaises(OSError):
                    platform.secure_delete_file(path2)
            self.assertTrue(os.path.exists(path2))

    def test_secure_delete_file_sync_failure_aborts_before_unlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "syncfail.psbt")
            with open(path, "wb") as f:
                f.write(b"SECRET_DATA")
            with patch.object(platform, "_sync_strict", side_effect=OSError("sync failed")):
                with self.assertRaises(OSError):
                    platform.secure_delete_file(path)
            self.assertTrue(os.path.exists(path))

    def test_secure_delete_tree_empty_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            sub = os.path.join(tmp, "empty_dir")
            os.makedirs(sub)
            self.assertTrue(platform.secure_delete_tree(sub, include_self=False))
            self.assertTrue(os.path.isdir(sub))
            self.assertTrue(platform.secure_delete_tree(sub, include_self=True))
            self.assertFalse(os.path.exists(sub))

    def test_secure_delete_tree_partial_failure_wipes_other_files_and_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            good1 = os.path.join(tmp, "a_good.psbt")
            locked = os.path.join(tmp, "b_locked.psbt")
            good2 = os.path.join(tmp, "c_good.json")
            for p, data in [(good1, b"TX1"), (locked, b"LOCKED"), (good2, b"DESC2")]:
                with open(p, "wb") as f:
                    f.write(data)
            os.chmod(locked, stat.S_IREAD)
            try:
                with self.assertRaises(RuntimeError):
                    platform.secure_delete_tree(tmp, include_self=False)
                self.assertFalse(os.path.exists(good1))
                self.assertFalse(os.path.exists(good2))
                self.assertTrue(os.path.exists(locked))
            finally:
                os.chmod(locked, stat.S_IWRITE | stat.S_IREAD)

    def test_hardware_erase_and_format_zeroes_all_blocks_and_calls_mkfs(self):
        bdev = FakeBlockSD(block_count=150, block_size=512)
        led = FakeLED()
        card = platform.SDCard(bdev, led)
        card._mounted = True
        unmount_calls = []
        card.unmount = lambda: (unmount_calls.append(True), setattr(card, "_mounted", False))

        mkfs_calls = []

        class FakeVfsFat:
            @staticmethod
            def mkfs(dev):
                # Verify every single sector was zeroed BEFORE mkfs runs
                assert dev.storage == b"\x00" * (150 * 512)
                mkfs_calls.append(dev)

        progress_values = []

        def flaky_progress(val):
            progress_values.append(val)
            if len(progress_values) == 2:
                raise ValueError("UI callback error")

        with patch.object(platform, "simulator", False), \
             patch.object(os, "VfsFat", FakeVfsFat, create=True):
            result = asyncio.run(card.erase_and_format(progress_cb=flaky_progress))

        self.assertTrue(result)
        self.assertEqual(unmount_calls, [True])
        self.assertEqual(len(mkfs_calls), 1)
        self.assertEqual(bdev.storage, b"\x00" * (150 * 512))
        self.assertEqual(bdev.writes, [(0, 128 * 512), (128, 22 * 512)])
        self.assertEqual(bdev.power_history, [True, False])
        self.assertFalse(bdev.powered)
        self.assertEqual(led.events, ["off", "on", "off"])
        self.assertEqual(progress_values[0], 0.0)
        self.assertEqual(progress_values[-1], 1.0)

    def test_hardware_erase_rejects_invalid_geometry_and_powers_off(self):
        for bad_count, bad_size in [(0, 512), (-1, 512), (True, 512), (10, 0), (10, -512), (10, None)]:
            bdev = FakeBlockSD(block_count=10, block_size=512)
            bdev.block_count = bad_count
            bdev.block_size = bad_size
            led = FakeLED()
            card = platform.SDCard(bdev, led)
            with patch.object(platform, "simulator", False):
                with self.assertRaises(RuntimeError):
                    asyncio.run(card.erase_and_format())
            self.assertFalse(bdev.powered)
            self.assertEqual(led.events[-1], "off")

    def test_hardware_erase_write_failure_powers_off_and_raises(self):
        bdev = FakeBlockSD(block_count=150, block_size=512, fail_at_offset=128)
        led = FakeLED()
        card = platform.SDCard(bdev, led)
        with patch.object(platform, "simulator", False):
            with self.assertRaises(RuntimeError):
                asyncio.run(card.erase_and_format())
        self.assertFalse(bdev.powered)
        self.assertEqual(led.events[-1], "off")


class KeyStoreDeleteMnemonicRegressionTest(unittest.TestCase):
    def test_sd_keystore_delete_mnemonic_overwrites_and_propagates_errors(self):
        ks = SDKeyStore()
        with tempfile.TemporaryDirectory() as tmp:
            sd_dir = os.path.join(tmp, "sd")
            os.makedirs(sd_dir)
            secret_file = sd_dir + "/specterdiy1234.seed"
            with open(secret_file, "wb") as f:
                f.write(b"ENCRYPTED_MNEMONIC_SECRET")

            mount_events = []

            class SpySDCard:
                is_present = True

                def mount(self):
                    mount_events.append("mount")

                def unmount(self):
                    mount_events.append("unmount")

            async def fake_select():
                return secret_file

            ks.select_file = fake_select

            # Failure must raise KeyStoreError and still unmount
            with patch.object(SDKeyStore, "sdpath", new_callable=lambda: property(lambda self: sd_dir)), \
                 patch.object(platform, "sdcard", SpySDCard()), \
                 patch.object(platform, "secure_delete_file", side_effect=OSError("card pulled")):
                with self.assertRaises(KeyStoreError):
                    asyncio.run(ks.delete_mnemonic())
            self.assertEqual(mount_events, ["mount", "unmount"])

            # Missing file must also unmount
            mount_events.clear()
            missing = sd_dir + "/specterdiy1234.missing"

            async def fake_select_missing():
                return missing

            ks.select_file = fake_select_missing
            with patch.object(SDKeyStore, "sdpath", new_callable=lambda: property(lambda self: sd_dir)), \
                 patch.object(platform, "sdcard", SpySDCard()):
                with self.assertRaises(KeyStoreError):
                    asyncio.run(ks.delete_mnemonic())
            self.assertEqual(mount_events, ["mount", "unmount"])

            # Success must zero bytes before unlink and unmount cleanly
            mount_events.clear()
            ks.select_file = fake_select
            seen_bytes = {}
            real_remove = os.remove

            def spy_remove(p):
                with open(p, "rb") as rf:
                    seen_bytes["data"] = rf.read()
                real_remove(p)

            with patch.object(SDKeyStore, "sdpath", new_callable=lambda: property(lambda self: sd_dir)), \
                 patch.object(platform, "sdcard", SpySDCard()), \
                 patch("platform.os.remove", side_effect=spy_remove):
                res = asyncio.run(ks.delete_mnemonic())
            self.assertTrue(res)
            self.assertEqual(mount_events, ["mount", "unmount"])
            self.assertEqual(seen_bytes["data"], b"\x00" * len(b"ENCRYPTED_MNEMONIC_SECRET"))
            self.assertFalse(os.path.exists(secret_file))

    def test_flash_keystore_delete_mnemonic_overwrites_and_propagates_errors(self):
        ks = FlashKeyStore()
        with tempfile.TemporaryDirectory() as tmp:
            secret_file = os.path.join(tmp, "reckless.seed")
            with open(secret_file, "wb") as f:
                f.write(b"ENCRYPTED_FLASH_SECRET")

            async def fake_select():
                return secret_file

            ks.select_file = fake_select

            with patch.object(platform, "secure_delete_file", side_effect=OSError("flash write error")):
                with self.assertRaises(KeyStoreError):
                    asyncio.run(ks.delete_mnemonic())

            seen_bytes = {}
            real_remove = os.remove

            def spy_remove(p):
                with open(p, "rb") as rf:
                    seen_bytes["data"] = rf.read()
                real_remove(p)

            with patch("platform.os.remove", side_effect=spy_remove):
                res = asyncio.run(ks.delete_mnemonic())
            self.assertTrue(res)
            self.assertEqual(seen_bytes["data"], b"\x00" * len(b"ENCRYPTED_FLASH_SECRET"))
            self.assertFalse(os.path.exists(secret_file))


if __name__ == "__main__":
    unittest.main()
