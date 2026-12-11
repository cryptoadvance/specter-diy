from .core import Host, HostError
from platform import fpath
import os
import platform
from binascii import hexlify
import lvgl as lv
from gui.common import add_button
from gui.decorators import on_release
from gui.screens.settings import HostSettings
from gui.screens import Alert, Prompt
from helpers import a2b_base64_stream

DELETE_FILE_ACTION = "__delete_file__"
FORMAT_SD_ACTION = "__format_sd__"

class SDHost(Host):
    """
    SDHost class.
    Manages communication with SD card:
    - loading unsigned transaction and authentications
    - saving signed transaction to the card
    """

    button = "Open SD card file"
    settings_button = "SD card"

    def __init__(self, path, sdpath=fpath("/sd")):
        super().__init__(path)
        self.sdpath = sdpath
        self.f = None
        self.fram = self.path + "/data"
        self.sd_file = self.sdpath + "/signed.psbt"

    def reset_and_mount(self):
        if self.f is not None:
            self.f.close()
            os.remove(self.fram)
            self.f = None
        if not platform.sdcard.is_present:
            raise HostError("SD card is not inserted")
        platform.sdcard.mount()

    def copy(self, fin, fout):
        b = bytearray(100)
        while True:
            l = fin.readinto(b)
            if l == 0:
                break
            fout.write(b, l)

    async def get_data(self, raw=False, chunk_timeout=0.1):
        """
        Loads host command from the SD card.
        """
        self.reset_and_mount()
        try:
            sd_file = await self.select_file([".psbt", ".txt", ".json"])
            if sd_file is None:
                return
            self.sd_file = sd_file
            with open(self.fram, "wb") as fout:
                with open(self.sd_file, "rb") as fin:
                    # check sign prefix for txs
                    start = fin.read(5)
                    if self.sd_file.endswith(".psbt") and start != b"sign ":
                        fout.write(b"sign ")
                    fout.write(start)
                    self.copy(fin, fout)
            self.f = open(self.fram,"rb")
        finally:
            platform.sdcard.unmount()
        return self.f

    def truncate(self, fname):
        if len(fname) <= 33:
            return fname
        return fname[:18]+"..."+fname[-12:]

    def _safe_sd_filepath(self, fname):
        if not fname or fname in (".", "..") or "/" in fname or "\\" in fname:
            raise HostError("Invalid SD card filename")
        root = self.sdpath.rstrip("/")
        return root + "/" + fname

    def _list_matching_files(self, extensions):
        files = []
        seen = set()
        for entry in os.ilistdir(self.sdpath):
            if entry[1] != 0x8000:
                continue
            name = entry[0]
            lower = name.lower()
            if any(lower.endswith(ext) for ext in extensions) and name not in seen:
                seen.add(name)
                files.append(name)
        files.sort()
        return files

    async def delete_file(self, files):
        if len(files) == 0:
            return None
        buttons = [
            (self._safe_sd_filepath(f), self.truncate(f))
            for f in files
        ]
        buttons += [
            (None, None),
            (None, "Danger zone"),
            (FORMAT_SD_ACTION, lv.SYMBOL.TRASH + " Format entire SD card"),
        ]
        choice = await self.manager.gui.menu(
            buttons,
            title="Delete SD card file",
            note="Select a file to securely overwrite and delete.",
            last=(None, "Cancel"),
        )
        if choice is None:
            return None
        if choice == FORMAT_SD_ACTION:
            if await self.format_sd_card():
                return FORMAT_SD_ACTION
            return None
        root_prefix = self.sdpath.rstrip("/") + "/"
        basename = choice.split("/")[-1]
        if not choice.startswith(root_prefix) or basename in ("", ".", "..") or "/" in choice[len(root_prefix):] or "\\" in choice[len(root_prefix):]:
            raise HostError("Invalid SD card file path")
        confirm = await self.manager.gui.prompt(
            "Delete file?",
            "Securely overwrite and delete %s from the SD card?\n\nThis cannot be undone." % basename,
        )
        if not confirm:
            return None
        try:
            platform.secure_delete_file(choice)
        except Exception as e:
            raise HostError("Failed to delete %s:\n%s" % (basename, e))
        await self.manager.gui.alert(
            "Deleted",
            "%s was securely deleted from the SD card." % basename,
        )
        return choice

    async def format_sd_card(self, show_screen=None):
        if not platform.sdcard.is_present:
            if show_screen is not None:
                await show_screen(Alert("Error!", "\n\nSD card is not inserted.", button_text="Close"))
                return False
            raise HostError("SD card is not inserted")

        msg = (
            "This will securely overwrite and erase ALL data on the SD card, "
            "including transactions, wallet descriptors, and backups.\n\n"
            "This cannot be undone."
        )
        if show_screen is not None:
            confirm = await show_screen(
                Prompt(
                    "Format SD card?",
                    msg,
                    confirm_text="Format",
                    cancel_text="Cancel",
                    warning="ALL SD CARD DATA WILL BE LOST!",
                )
            )
        else:
            confirm = await self.manager.gui.prompt("Format SD card?", msg)
        if not confirm:
            return False

        loader_shown = False
        if self.manager is not None and hasattr(self.manager.gui, "show_loader"):
            self.manager.gui.show_loader(
                title="Formatting SD card...",
                text="Overwriting and formatting SD card.\nDo not remove the card.",
            )
            loader_shown = True
        try:
            await platform.sdcard.erase_and_format(sdpath=self.sdpath)
        except Exception as e:
            if show_screen is not None:
                await show_screen(
                    Alert("Error!", "\n\nFailed to format SD card:\n%s" % e, button_text="Close")
                )
                return False
            raise HostError("Failed to format SD card:\n%s" % e)
        finally:
            if loader_shown and hasattr(self.manager.gui, "hide_loader"):
                self.manager.gui.hide_loader()

        if show_screen is not None:
            await show_screen(
                Alert(
                    "Success!",
                    "\n\nSD card was securely wiped and formatted.",
                    button_text="Close",
                )
            )
        else:
            await self.manager.gui.alert(
                "SD card formatted",
                "All data on the SD card was securely wiped and formatted.",
            )
        return True

    async def settings_menu(self, show_screen, keystore):
        title = self.settings_button or "SD card"
        controls = [{
            "label": "Enable " + title,
            "hint": "This setting will completely enable or disable this communication channel and remove corresponding button from the main menu",
            "value": self.settings["enabled"],
        }]
        scr = HostSettings(controls, title=title)
        format_y = getattr(scr, "next_y", 200) + 30
        add_button(
            lv.SYMBOL.TRASH + " Format SD card",
            on_release(lambda: scr.set_value(FORMAT_SD_ACTION)),
            scr=getattr(scr, "page", scr),
            y=format_y,
        )
        res = await show_screen(scr)
        if res == FORMAT_SD_ACTION:
            await self.format_sd_card(show_screen=show_screen)
            return await self.settings_menu(show_screen, keystore)
        if res:
            self.settings["enabled"] = res[0]
            self.save_settings(keystore)
            await show_screen(Alert("Success!", "\n\nSettings updated!", button_text="Close"))

    async def select_file(self, extensions):
        deleted_any = False
        while True:
            files = self._list_matching_files(extensions)

            if len(files) == 0:
                if deleted_any:
                    return None
                raise HostError("\n\nNo matching files found on the SD card\nAllowed: %s" % ", ".join(extensions))

            buttons = []
            for ext in extensions:
                title = [(None, ext+" files")]
                barr = [
                    (self._safe_sd_filepath(f), self.truncate(f))
                    for f in files
                    if f.lower().endswith(ext)
                ]
                if len(barr) == 0:
                    buttons += [(None, "%s files - No files" % ext)]
                else:
                    buttons += title + barr
            buttons += [
                (None, None),
                (None, "SD card management"),
                (DELETE_FILE_ACTION, lv.SYMBOL.TRASH + " Delete file..."),
                (FORMAT_SD_ACTION, lv.SYMBOL.TRASH + " Format SD card"),
            ]

            fname = await self.manager.gui.menu(buttons, title="Select a file", last=(None, "Cancel"))
            if fname == DELETE_FILE_ACTION:
                res = await self.delete_file(files)
                if res == FORMAT_SD_ACTION:
                    return None
                if res is not None:
                    deleted_any = True
                continue
            if fname == FORMAT_SD_ACTION:
                if await self.format_sd_card():
                    return None
                continue
            return fname

    def completed_filename(self, filename):
        suffix = "" if self.parent is None else ("."+hexlify(self.parent.fingerprint).decode())
        if filename.endswith(".psbt"):
            return filename.replace(".psbt", ".signed%s.psbt" % suffix)
        arr = filename.split(".")
        if len(arr) == 1:
            arr.append("completed%s" % suffix)
        else:
            arr = arr[:-1] + ["completed%s" % suffix, arr[-1]]
        return ".".join(arr)


    async def send_data(self, stream, *args, **kwargs):
        """
        Saves transaction in base64 encoding to SD card
        as psbt.signed.<suffix> file
        Returns a success message to display
        """
        new_fname = self.completed_filename(self.sd_file)
        self.reset_and_mount()
        try:
            if platform.file_exists(new_fname):
                confirm = await self.manager.gui.prompt("Overwrite?",
                    "File %s exists. Overwrite?" % new_fname.split("/")[-1]
                )
                if not confirm:
                    platform.sdcard.unmount()
                    return
            if isinstance(stream, str):
                with open(stream, "rb") as fin:
                    with open(new_fname, "wb") as fout:
                        self.copy(fin, fout)
            else:
                with open(new_fname, "wb") as fout:
                    self.copy(stream, fout)
                stream.seek(0)
        finally:
            platform.sdcard.unmount()
        show_qr = await self.manager.gui.prompt("Success!", "\n\nProcessed request is saved to\n\n%s\n\nShow as QR code?" % new_fname.split("/")[-1])
        if show_qr:
            await self._show_qr(stream, *args, **kwargs)

    @property
    def tmpfile(self):
        return self.path+"/tmp"

    async def _show_qr(self, stream, meta, *args, **kwargs):
        # if it's str - it's a file
        if isinstance(stream, str):
            with open(stream, "rb") as f:
                await self._show_qr(f, meta, *args, **kwargs)
            return
        qrfmt = 1 # always offer simple text animation for qr codes
        start = stream.read(4)
        stream.seek(-len(start), 1)
        if start in [b"cHNi", b"cHNl"]: # convert from base64 for QR encoder
            with open(self.tmpfile, "wb") as f:
                a2b_base64_stream(stream, f)
            with open(self.tmpfile, "rb") as f:
                await self._show_qr(f, meta, *args, **kwargs)
                return
        if start in [b"psbt", b"pset"]:
            # psbt has more options for QR format
            qrfmt = await self.manager.gui.menu(buttons=[
                (1, "Text"),
                (2, "Crypto-psbt"),
                (3, "Legacy BCUR"),
            ], title="What format to use?")

        title = meta.get("title", "Your data:")
        note = meta.get("note")
        msg = ""
        # if qrfmt == 0: # not psbt
        #     res = stream.read().decode()
        #     msg = meta.get("message", res)
        #     await self.manager.gui.qr_alert(title, msg, res, note=note, qr_width=480)
        EncoderCls = None
        if qrfmt == 1:
            from qrencoder import Base64QREncoder as EncoderCls
        elif qrfmt == 2: # we need binary
            from qrencoder import CryptoPSBTEncoder as EncoderCls
        elif qrfmt == 3:
            from qrencoder import LegacyBCUREncoder as EncoderCls
        if EncoderCls is not None:
            with EncoderCls(stream, tempfile=self.path+"/qrtmp") as enc:
                await self.manager.gui.qr_alert(title, msg, enc, note=note, qr_width=480)
