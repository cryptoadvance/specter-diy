# detect if it's a hardware device or linuxport
import sys
import os
import pyb
import gc

simulator = (sys.platform in ["linux", "darwin"])


# Build metadata injected at boot time. Defaults represent the minimum
# information we can know without platform-specific boot scripts.
bootloader_locked = None
build_type = "unknown"

if simulator:
    build_type = "unix"
    bootloader_locked = False

try:
    import config
except:
    import config_default as config

if not simulator:
    import sdram
    import stm

    sdram.init()
else:
    _PREALLOCATED = bytes(0x100000)
    stm = None

# injected by the boot.py
i2c = None # I2C to talk to the battery


class CriticalErrorWipeImmediately(Exception):
    """
    This exception should be raised when device needs to be wiped
    because something terrible happened
    """

    pass


def maybe_mkdir(path):
    try:
        os.mkdir(path)
    except:
        pass
    if not simulator:
        os.sync()


SECURE_DELETE_CHUNK_SIZE = 4096
SD_ERASE_CHUNK_BLOCKS = 128


def _sync_strict():
    if hasattr(os, "sync"):
        os.sync()


def _validate_block_geometry(bdev):
    block_count = bdev.ioctl(4, None)
    block_size = bdev.ioctl(5, None)
    if (
        not isinstance(block_count, int)
        or isinstance(block_count, bool)
        or block_count <= 0
        or not isinstance(block_size, int)
        or isinstance(block_size, bool)
        or block_size <= 0
    ):
        raise RuntimeError("Invalid SD card block geometry")
    return block_count, block_size


class SDCard:
    _mounted = False

    def __init__(self, sd = None, led = None):
        self._sd = sd
        self._led = led
        if led is not None:
            led.off()

    @property
    def is_present(self):
        """
        Checks if SD card is inserted
        """
        # simulator
        if self._sd is None:
            return True
        return self._sd.present()

    def mount(self):
        """Mounts SD card"""
        if not self.is_present:
            raise RuntimeError("SD card is not present")
        if self._sd is None:
            return
        if self._led is not None:
            self._led.on()
        self._sd.power(True)
        os.mount(self._sd, "/sd")
        self._mounted = True

    def open(self, filename, *args, **kwargs):
        return open(
            fpath("/sd/" + filename.lstrip("/")),
            *args, **kwargs
        )

    def file_exists(self, filename) -> bool:
        return file_exists(fpath("/sd/" + filename.lstrip("/")))

    def unmount(self):
        """Unmounts SD card"""
        # sync file system before unmounting
        if not self._mounted:
            return
        self._mounted = False
        if self._sd is None:
            return
        os.sync()
        os.umount("/sd")
        self._sd.power(False)
        if self._led is not None:
            self._led.off()

    async def erase_and_format(self, sdpath=None, progress_cb=None):
        """Securely overwrite all SD card data with zeros and reformat as FAT."""
        import asyncio

        def _notify(fraction):
            if progress_cb is not None:
                try:
                    progress_cb(fraction)
                except Exception as e:
                    print("SD format progress error:", e)

        if not self.is_present:
            raise RuntimeError("SD card is not present")
        if self._mounted:
            self.unmount()

        if simulator:
            target = sdpath if sdpath is not None else fpath("/sd")
            _notify(0.0)
            secure_delete_tree(target, include_self=False)
            _notify(1.0)
            await asyncio.sleep(0)
            return True

        if self._led is not None:
            self._led.on()
        try:
            self._sd.power(True)
            block_count, block_size = _validate_block_geometry(self._sd)
            chunk_blocks = min(SD_ERASE_CHUNK_BLOCKS, block_count)
            buf = bytearray(chunk_blocks * block_size)
            mv = memoryview(buf)
            offset = 0
            _notify(0.0)
            while offset < block_count:
                n = min(chunk_blocks, block_count - offset)
                view = buf if n == chunk_blocks else mv[: n * block_size]
                self._sd.writeblocks(offset, view)
                offset += n
                _notify(offset / block_count)
                await asyncio.sleep(0)
            os.VfsFat.mkfs(self._sd)
            _notify(1.0)
            return True
        except RuntimeError:
            raise
        except Exception as e:
            raise RuntimeError("Failed to erase and format SD card: %s" % e)
        finally:
            try:
                self._sd.power(False)
            except Exception as e:
                print("SD power-off error:", e)
            if self._led is not None:
                self._led.off()

    def __enter__(self):
        self.mount()
        return self

    def __exit__(self, *args, **kwargs):
        self.unmount()


def fpath(fname):
    """A small function to avoid % storage_root everywhere"""
    return "%s%s" % (config.storage_root, fname)


if simulator:
    # create folders for simulator
    maybe_mkdir(config.storage_root)
    maybe_mkdir(fpath("/flash"))
    maybe_mkdir(fpath("/qspi"))
    maybe_mkdir(fpath("/sd"))
    sdcard = SDCard(None, None)
else:
    storage_root = ""
    sdcard = SDCard(pyb.SDCard(), pyb.LED(4))

def get_git_info():
    """Return repository metadata embedded into the firmware build."""

    repo = "unknown"
    branch = "unknown"
    commit = "unknown"

    try:
        from git_info import REPOSITORY, BRANCH, COMMIT

        if REPOSITORY:
            repo = REPOSITORY
        if BRANCH:
            branch = BRANCH
        if COMMIT:
            commit = COMMIT
    except:
        pass

    return repo, branch, commit


def get_version() -> str:
    # version is coming from boot.py if running on the hardware
    try:
        ver = version.split(">")[1].split("</")[0]
        major = int(ver[:2])
        minor = int(ver[2:5])
        patch = int(ver[5:8])
        rc = int(ver[8:])
        ver = "%d.%d.%d" % (major, minor, patch)
        if rc != 99:
            ver += "-rc%d" % rc
        return ver
    except:
        return "unknown"


def get_bootloader_lock_status() -> str:
    if bootloader_locked is True:
        return "locked"
    if bootloader_locked is False:
        return "unlocked"
    return "unknown"


def get_build_type() -> str:
    return build_type


def get_firmware_boot_mode() -> str:
    """Return boot mode based on the current vector table address."""

    if simulator:
        return "simulator"

    try:
        vtor = stm.mem32[0xE000ED08]
    except Exception:
        return "unknown"

    if vtor >= 0x08020000:
        return "bootloader"
    if vtor >= 0x08000000:
        return "open"
    return "unknown"


def get_flash_read_protection_status() -> str:
    """Return human readable read protection status."""

    if simulator:
        return "not applicable"

    try:
        option_control = stm.mem32[0x40023C14]
    except Exception:
        return "unknown"

    read_level = (option_control >> 8) & 0xFF

    if read_level == 0xAA:
        return "disabled"
    if read_level == 0xCC:
        return "enabled (level 2)"
    return "enabled (level 1)"


def get_flash_write_protection_status() -> str:
    """Return human readable write protection status."""

    if simulator:
        return "not applicable"

    try:
        option_control = stm.mem32[0x40023C14]
    except Exception:
        return "unknown"

    lower = (option_control >> 16) & 0xFFFF
    upper = 0xFFFF

    if stm is not None:
        try:
            option_control_1 = stm.mem32[0x40023C18]
            upper = option_control_1 & 0xFFFF
        except Exception:
            pass

    if lower == 0xFFFF and upper == 0xFFFF:
        return "disabled"
    return "enabled"

def mount_sdram():
    path = fpath("/ramdisk")
    if simulator:
        # not a real RAM on simulator
        maybe_mkdir(path)
        # cleanup
        delete_recursively(path)
    else:
        bdev = sdram.RAMDevice(512)
        os.VfsFat.mkfs(bdev)
        os.mount(bdev, path)
    return path

def get_preallocated_ram():
    """Returns pointer and size of preallocated memory"""
    if simulator:
        import ctypes
        return ctypes.addressof(_PREALLOCATED), len(_PREALLOCATED)
    else:
        return sdram.preallocated_ptr(), sdram.preallocated_size()

def sync():
    try:
        os.sync()
    except:
        pass


def file_exists(fname: str) -> bool:
    try:
        with open(fname, "rb"):
            pass
        return True
    except:
        return False


def secure_delete_file(path):
    """Overwrite file contents with zeros in-place, sync, and unlink."""
    if not path:
        raise RuntimeError("Path is not specified")
    st = os.stat(path)
    if st[0] & 0x4000:
        raise OSError("Path is a directory: %s" % path)
    size = st[6]
    with open(path, "r+b") as f:
        if size > 0:
            buf = bytearray(min(size, SECURE_DELETE_CHUNK_SIZE))
            mv = memoryview(buf)
            remaining = size
            while remaining > 0:
                to_write = min(remaining, len(buf))
                written = f.write(buf if to_write == len(buf) else mv[:to_write])
                if written is None or written <= 0:
                    raise OSError("Short write while overwriting %s" % path)
                remaining -= written
            f.flush()
            if hasattr(os, "fsync") and hasattr(f, "fileno"):
                os.fsync(f.fileno())
    _sync_strict()
    os.remove(path)
    _sync_strict()


def secure_delete_tree(path, include_self=False):
    """Recursively overwrite and delete all files and directories under path."""
    if path is None:
        raise RuntimeError("Path is not specified")
    path = path.rstrip("/")
    errors = []
    for entry in os.ilistdir(path):
        name = entry[0]
        if name in (".", ".."):
            continue
        f = "%s/%s" % (path, name)
        if entry[1] == 0x8000:
            try:
                secure_delete_file(f)
            except Exception as e:
                errors.append((f, e))
        elif entry[1] == 0x4000:
            try:
                secure_delete_tree(f, include_self=True)
            except Exception as e:
                errors.append((f, e))
        else:
            try:
                os.remove(f)
            except Exception as e:
                errors.append((f, e))
    if errors:
        raise RuntimeError(
            "Failed to securely delete %d item(s) in %s: %s"
            % (len(errors), path, errors[0][1])
        )
    remaining = [e[0] for e in os.ilistdir(path) if e[0] not in (".", "..")]
    if len(remaining) == 0:
        if include_self:
            os.rmdir(path)
            _sync_strict()
        return True
    raise RuntimeError("Failed to delete folder %s" % path)


def delete_recursively(path, include_self=False):
    # remove trailing slash
    if path is None:
        raise RuntimeError("Path is not specified")
    path = path.rstrip("/")
    files = os.ilistdir(path)
    for _file in files:
        if _file[0] in [".", ".."]:
            continue
        f = "%s/%s" % (path, _file[0])
        # regular file
        if _file[1] == 0x8000:
            os.remove(f)
        # directory
        elif _file[1] == 0x4000:
            delete_recursively(f)
            os.rmdir(f)

    files = os.ilistdir(path)
    num_of_files = sum(1 for _ in files)
    if (num_of_files == 2 and simulator) or num_of_files == 0:
        """
        Directory is empty - it contains exactly 2 directories -
        current directory and parent directory (unix) or
        0 directories (stm32)
        """
        if include_self:
            os.rmdir(path)
        return True
    raise RuntimeError("Failed to delete folder %s" % path)


if not simulator:
    stlk = pyb.UART("YB", 9600)

def enable_usb():
    pyb.usb_mode("VCP")

def disable_usb():
    pyb.usb_mode(None)

def set_usb_mode(dev=False, usb=False):
    if simulator:
        print("dev:", dev, ", usb:", usb)
    # now get correct mode
    if usb: # and not dev:
        pyb.usb_mode("VCP")
        if not simulator:
            os.dupterm(None, 0)
            os.dupterm(None, 1)
    # elif usb and dev:
    #     pyb.usb_mode("VCP+MSC")
    #     if not simulator:
    #         # duplicate repl to stlink
    #         # as usb is busy for communication
    #         os.dupterm(stlk, 0)
    #         os.dupterm(None, 1)
    # elif not usb and dev:
    #     pyb.usb_mode("VCP+MSC")
    #     usb = pyb.USB_VCP()
    #     if not simulator:
    #         os.dupterm(None, 0)
    #         os.dupterm(usb, 1)
    else:
        pyb.usb_mode(None)
        if not simulator:
            os.dupterm(None, 0)
            os.dupterm(None, 1)


def reboot():
    if simulator:
        sys.exit()
    else:
        pyb.hard_reset()


def wipe():
    """
    Blocks map in disco board
    0: MBR
    1   - 255:   reserved
    256 - 447:   internal flash
    448 - 33215: QSPI
    """
    # delete files normally in simulator
    try:
        delete_recursively(fpath("/flash"))
        delete_recursively(fpath("/qspi"))
    except:
        pass
    # on real hardware overwrite flash with random data
    if not simulator:
        os.umount("/flash")
        os.umount("/qspi")
        f = pyb.Flash()
        block_size = f.ioctl(5, None)
        # wipe internal flash with random bytes
        for i in range(256, 450):
            b = os.urandom(block_size)
            f.writeblocks(i, b)
            del b
            gc.collect()
    # mpy will reformat fs on reboot
    reboot()


def usb_connected():
    if simulator:
        return True
    return bool(pyb.Pin.board.USB_VBUS.value())

BATTERY_TABLE = [
    (4.2,  100),
    (4.0,  75),
    (3.85, 50),
    (3.75, 35),
    (3.6,  0),
]

def get_battery_status():
    # simulator or no i2c
    if i2c is None:
        return None, None
    try:
        # check if battery monitor exists
        if 112 not in i2c.scan():
            return None, None
        voltage = int.from_bytes(i2c.mem_read(2, 112, 8),'little')*2.44e-3
        level = 0
        for i, (v, lvl) in enumerate(BATTERY_TABLE):
            if voltage > v:
                # max voltage
                if i == 0:
                    level = lvl
                    break
                # linear interpolation
                prevV, prevLvl = BATTERY_TABLE[i-1]
                level = int(lvl + (prevLvl-lvl)*(voltage-v)/(prevV-v))
                break
        charging = (int.from_bytes(i2c.mem_read(2, 112, 6),'little') < 8192)
        return level, charging
    except Exception as e:
        print(e)
        return None, None
