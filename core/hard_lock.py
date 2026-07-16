<<<<<<< HEAD
"""HardLock - Keyboard and mouse input blocking at device level."""

import atexit
import logging
import ctypes
from ctypes import wintypes, byref, sizeof, c_ulong, c_bool, POINTER
from typing import Optional, List
import time

logger = logging.getLogger("BambiBrowser.HardLock")

# Windows API structures and constants
class RAWINPUTDEVICELIST(ctypes.Structure):
    _fields_ = [
        ("hDevice", wintypes.HANDLE),
        ("dwType", wintypes.DWORD),
    ]

class RAWINPUTDEVICE(ctypes.Structure):
    _fields_ = [
        ("usUsagePage", wintypes.USHORT),
        ("usUsage", wintypes.USHORT),
        ("dwFlags", wintypes.DWORD),
        ("hwndTarget", wintypes.HWND),
    ]

# Device types
RIM_TYPEMOUSE = 0
RIM_TYPEKEYBOARD = 1
RIM_TYPEHID = 2

# Flags
RIDEV_REMOVE = 0x00000001
RIDEV_EXCLUDE = 0x00000010

# ---------------------------------------------------------------------------
# Structures for SetupDi / CM keyboard device enumeration
# ---------------------------------------------------------------------------

class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]

class _SP_DEVINFO_DATA(ctypes.Structure):
    _fields_ = [
        ("cbSize",    wintypes.DWORD),
        ("ClassGuid", _GUID),
        ("DevInst",   wintypes.DWORD),
        ("Reserved",  ctypes.c_size_t),
    ]

# {4D36E96B-E325-11CE-BFC1-08002BE10318}  — Keyboard device class
_KEYBOARD_CLASS_GUID = _GUID(
    Data1=0x4D36E96B,
    Data2=0xE325,
    Data3=0x11CE,
    Data4=(ctypes.c_ubyte * 8)(0xBF, 0xC1, 0x08, 0x00, 0x2B, 0xE1, 0x03, 0x18),
)

_DIGCF_PRESENT = 0x00000002
_CR_SUCCESS    = 0x00000000

# ---------------------------------------------------------------------------
# KeyboardDeviceDisabler
# ---------------------------------------------------------------------------

class KeyboardDeviceDisabler:
    """
    Disables every keyboard device node at the Windows driver level using
    CM_Disable_DevNode (cfgmgr32.dll).  This prevents *all* input from the
    physical hardware, including the Secure Attention Sequence (Ctrl+Alt+Del),
    because the kernel never receives events from a disabled device node.

    Requires the process to run as Administrator.
    An atexit handler re-enables the keyboards if the process exits while they
    are still disabled, so a crash does not leave the machine keyboard-less.
    """

    _INVALID_HANDLE = ctypes.c_size_t(-1).value

    def __init__(self):
        self._disabled: List[int] = []
        self.available            = False

        try:
            _setupapi  = ctypes.WinDLL("setupapi.dll")
            _cfgmgr32  = ctypes.WinDLL("cfgmgr32.dll")

            self._GetClassDevs = _setupapi.SetupDiGetClassDevsW
            self._GetClassDevs.argtypes = [
                POINTER(_GUID), wintypes.LPCWSTR, wintypes.HWND, wintypes.DWORD,
            ]
            self._GetClassDevs.restype = ctypes.c_void_p

            self._EnumDeviceInfo = _setupapi.SetupDiEnumDeviceInfo
            self._EnumDeviceInfo.argtypes = [
                ctypes.c_void_p, wintypes.DWORD, POINTER(_SP_DEVINFO_DATA),
            ]
            self._EnumDeviceInfo.restype = wintypes.BOOL

            self._DestroyDeviceInfoList = _setupapi.SetupDiDestroyDeviceInfoList
            self._DestroyDeviceInfoList.argtypes = [ctypes.c_void_p]
            self._DestroyDeviceInfoList.restype  = wintypes.BOOL

            self._GetDeviceID = _cfgmgr32.CM_Get_Device_IDW
            self._GetDeviceID.argtypes = [
                wintypes.DWORD, wintypes.LPWSTR, wintypes.ULONG, wintypes.ULONG,
            ]
            self._GetDeviceID.restype = wintypes.DWORD

            self._Disable = _cfgmgr32.CM_Disable_DevNode
            self._Disable.argtypes = [wintypes.DWORD, wintypes.ULONG]
            self._Disable.restype  = wintypes.DWORD

            self._Enable = _cfgmgr32.CM_Enable_DevNode
            self._Enable.argtypes = [wintypes.DWORD, wintypes.ULONG]
            self._Enable.restype  = wintypes.DWORD

            self.available = True
            logger.info("KeyboardDeviceDisabler: driver-level API ready")

        except Exception as e:
            logger.warning(f"KeyboardDeviceDisabler: API unavailable – {e}")

        atexit.register(self._atexit_restore)

    # ------------------------------------------------------------------

    def _enumerate(self) -> List[int]:
        """Return DevInst handles for all present keyboard device nodes."""
        devs: List[int] = []
        h = self._GetClassDevs(
            byref(_KEYBOARD_CLASS_GUID), None, None, _DIGCF_PRESENT,
        )
        if h is None or ctypes.c_size_t(h).value == self._INVALID_HANDLE:
            logger.error("KeyboardDeviceDisabler: SetupDiGetClassDevs failed")
            return devs
        try:
            i = 0
            while True:
                info = _SP_DEVINFO_DATA()
                info.cbSize = sizeof(_SP_DEVINFO_DATA)
                if not self._EnumDeviceInfo(h, i, byref(info)):
                    break
                buf = ctypes.create_unicode_buffer(256)
                if self._GetDeviceID(info.DevInst, buf, 256, 0) == _CR_SUCCESS:
                    logger.info(f"  keyboard device: {buf.value}")
                devs.append(info.DevInst)
                i += 1
        finally:
            self._DestroyDeviceInfoList(h)
        return devs

    def disable(self) -> bool:
        """Disable all keyboard devices at driver level. Returns True if any succeeded."""
        if not self.available:
            return False
        self._disabled = []
        keyboards = self._enumerate()
        if not keyboards:
            logger.warning("KeyboardDeviceDisabler: no keyboard devices found")
            return False
        for devinst in keyboards:
            ret = self._Disable(devinst, 0)
            if ret == _CR_SUCCESS:
                self._disabled.append(devinst)
                logger.info(f"KeyboardDeviceDisabler: device {devinst:#x} disabled")
            else:
                logger.warning(
                    f"KeyboardDeviceDisabler: CM_Disable_DevNode({devinst:#x}) = {ret:#x}"
                )
        logger.info(
            f"KeyboardDeviceDisabler: {len(self._disabled)}/{len(keyboards)} device(s) disabled"
        )
        return bool(self._disabled)

    def enable(self):
        """Re-enable all previously disabled keyboard devices."""
        for devinst in self._disabled:
            ret = self._Enable(devinst, 0)
            if ret == _CR_SUCCESS:
                logger.info(f"KeyboardDeviceDisabler: device {devinst:#x} re-enabled")
            else:
                logger.warning(
                    f"KeyboardDeviceDisabler: CM_Enable_DevNode({devinst:#x}) = {ret:#x}"
                )
        self._disabled.clear()

    def _atexit_restore(self):
        if self._disabled:
            logger.warning("KeyboardDeviceDisabler: atexit safety net – re-enabling keyboards")
            self.enable()


# ---------------------------------------------------------------------------
# BlockInput function
# ---------------------------------------------------------------------------

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32


class HardLock:
    """Atomic input lock - completely blocks keyboard and mouse at device level."""
    
    def __init__(self):
        self._locked = False
        self._block_input_active = False
        self._keyboard_hook_active = False
        self._mouse_hook_active = False
        self._lock_start_time = 0.0
        self._kbd_disable_active = False

        self._kbd_disabler = KeyboardDeviceDisabler()

        # Try to load Windows API functions
        try:
            self._BlockInput = user32.BlockInput
            self._BlockInput.argtypes = [c_bool]
            self._BlockInput.restype = c_bool
            
            self._GetRawInputDeviceList = user32.GetRawInputDeviceList
            self._GetRawInputDeviceList.argtypes = [POINTER(RAWINPUTDEVICELIST), POINTER(wintypes.UINT), wintypes.UINT]
            self._GetRawInputDeviceList.restype = wintypes.UINT
            
            self._RegisterRawInputDevices = user32.RegisterRawInputDevices
            self._RegisterRawInputDevices.argtypes = [POINTER(RAWINPUTDEVICE), wintypes.UINT, wintypes.UINT]
            self._RegisterRawInputDevices.restype = c_bool
            
            self._windows_api_available = True
            logger.info("Windows BlockInput API available")
        except Exception as e:
            logger.warning(f"Windows BlockInput API not available: {e}")
            self._windows_api_available = False
        
        # Fallback to Python libraries
        try:
            import keyboard
            self.keyboard = keyboard
            self._keyboard_available = True
            logger.info("Keyboard module loaded (fallback)")
        except ImportError:
            self._keyboard_available = False
            self.keyboard = None
        
        try:
            import mouse
            self.mouse = mouse
            self._mouse_available = True
            logger.info("Mouse module loaded (fallback)")
        except ImportError:
            self._mouse_available = False
            self.mouse = None
    
    @property
    def is_locked(self) -> bool:
        return self._locked
    
    @property
    def keyboard_available(self) -> bool:
        return self._windows_api_available or self._keyboard_available
    
    @property
    def mouse_available(self) -> bool:
        return self._windows_api_available or self._mouse_available
    
    def lock(self):
        """Enable atomic input lock - NO ESCAPE."""
        if self._locked:
            return

        self._locked = True
        self._lock_start_time = time.time()
        logger.info("🔒 HardLock enabled - NO ESCAPE, system input COMPLETELY BLOCKED")

        # Disable keyboard at driver level first — this stops Ctrl+Alt+Del too.
        if self._kbd_disabler.disable():
            self._kbd_disable_active = True

        if self._windows_api_available:
            try:
                result = self._BlockInput(True)
                if result:
                    self._block_input_active = True
                    logger.info("BlockInput activated")
                else:
                    logger.warning("BlockInput failed - might need admin rights")
                    self._apply_full_hooks()
            except Exception as e:
                logger.error(f"BlockInput error: {e}")
                self._apply_full_hooks()
        else:
            self._apply_full_hooks()
    
    def _apply_full_hooks(self):
        """Apply hooks that block EVERYTHING including Escape, Ctrl+Alt+Del, Win key."""
        logger.info("Applying FULL input lockdown - blocking ALL input")
        
        # Block ALL keyboard input including Escape and system keys
        if self._keyboard_available and self.keyboard:
            try:
                # Block ALL keys without exception
                self.keyboard.hook(lambda e: False, suppress=True)
                self._keyboard_hook_active = True
                logger.info("Full keyboard hook active - ALL keys blocked (including Escape)")
            except Exception as e:
                logger.error(f"Keyboard hook failed: {e}")
        
        # Block ALL mouse input
        if self._mouse_available and self.mouse:
            try:
                self.mouse.hook(lambda e: False)
                self._mouse_hook_active = True
                logger.info("Mouse hook active - ALL mouse input blocked")
            except Exception as e:
                logger.error(f"Mouse hook failed: {e}")
        
        # Disable system keys (Windows key, Alt+Tab, Ctrl+Alt+Del)
        try:
            # Disable Windows key and system hotkeys
            ctypes.windll.user32.SystemParametersInfoW(0x97, 1, 0, 0)  # SPI_SETSCREENSAVERRUNNING
            logger.info("System keys disabled")
        except:
            pass
        
        # Additional: Block Alt+Tab and other system combos via low-level hook
        try:
            from ctypes import wintypes, CFUNCTYPE, c_int
            
            WH_KEYBOARD_LL = 13
            LLKHF_ALTDOWN = 0x20
            
            self._low_level_hook = None
            
            def low_level_keyboard_handler(nCode, wParam, lParam):
                if nCode >= 0:
                    # Block all keys - no exceptions
                    return 1  # Block the key
                return ctypes.windll.user32.CallNextHookExW(None, nCode, wParam, lParam)
            
            self._low_level_keyboard_callback = CFUNCTYPE(c_int, c_int, wintypes.WPARAM, wintypes.LPARAM)(
                low_level_keyboard_handler
            )
            
            self._low_level_hook = ctypes.windll.user32.SetWindowsHookExW(
                WH_KEYBOARD_LL,
                self._low_level_keyboard_callback,
                kernel32.GetModuleHandleW(None),
                0
            )
            
            if self._low_level_hook:
                logger.info("Low-level keyboard hook active - system hotkeys blocked")
        except Exception as e:
            logger.warning(f"Low-level hook failed: {e}")
    
    def unlock(self):
        """Disable atomic input lock."""
        if not self._locked:
            return

        logger.info("Releasing HardLock...")

        # Re-enable keyboard devices first so the user can type again.
        if self._kbd_disable_active:
            self._kbd_disabler.enable()
            self._kbd_disable_active = False
        
        # Release BlockInput
        if self._block_input_active:
            try:
                self._BlockInput(False)
                self._block_input_active = False
                logger.info("BlockInput released")
            except Exception as e:
                logger.error(f"Failed to release BlockInput: {e}")
        
        # Re-enable Windows key and system keys
        try:
            ctypes.windll.user32.SystemParametersInfoW(0x97, 0, 0, 0)
            logger.info("System keys restored")
        except:
            pass
        
        # Remove low-level keyboard hook
        if hasattr(self, '_low_level_hook') and self._low_level_hook:
            try:
                ctypes.windll.user32.UnhookWindowsHookEx(self._low_level_hook)
                self._low_level_hook = None
                logger.info("Low-level keyboard hook removed")
            except Exception as e:
                logger.error(f"Failed to remove low-level hook: {e}")
        
        # Remove keyboard hooks
        if self._keyboard_hook_active and self.keyboard:
            try:
                self.keyboard.unhook_all()
                self._keyboard_hook_active = False
                logger.info("Keyboard hooks removed")
            except Exception as e:
                logger.error(f"Failed to remove keyboard hooks: {e}")
        
        # Remove mouse hooks
        if self._mouse_hook_active and self.mouse:
            try:
                self.mouse.unhook_all()
                self._mouse_hook_active = False
                logger.info("Mouse hooks removed")
            except Exception as e:
                logger.error(f"Failed to remove mouse hooks: {e}")
        
        self._locked = False
        logger.info("HardLock disabled - system input restored")
    
    def force_unlock(self):
        """Emergency unlock - for internal use only."""
        logger.warning("Emergency unlock triggered")
        self.unlock()
    
    def get_status(self) -> dict:
        """Get current status."""
        return {
            "locked":                    self._locked,
            "block_input_active":        self._block_input_active,
            "keyboard_hook_active":      self._keyboard_hook_active,
            "mouse_hook_active":         self._mouse_hook_active,
            "kbd_device_disabled":       self._kbd_disable_active,
            "kbd_device_api_available":  self._kbd_disabler.available,
            "keyboard_available":        self.keyboard_available,
            "mouse_available":           self.mouse_available,
            "windows_api":               self._windows_api_available,
            "lock_duration":             time.time() - self._lock_start_time if self._locked else 0,
=======
"""
HardLock – system‑wide input blocking at device level.
Now also suppresses Win key, Alt+Tab, and Ctrl+Esc via a low‑level keyboard hook.
"""
import ctypes
import logging
import time
import atexit
from ctypes import wintypes, byref, POINTER

logger = logging.getLogger("BambiBrowser.HardLock")

# Windows API constants
WH_KEYBOARD_LL = 13
WM_KEYDOWN = 0x0100
WM_SYSKEYDOWN = 0x0104
VK_LWIN = 0x5B
VK_RWIN = 0x5C
VK_TAB = 0x09
VK_ESCAPE = 0x1B
VK_CONTROL = 0x11
VK_MENU = 0x12  # Alt

# KBDLLHOOKSTRUCT structure
class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("vkCode", wintypes.DWORD),
        ("scanCode", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
    ]

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32

class HardLock:
    def __init__(self):
        self._locked = False
        self._block_input_active = False
        self._keyboard_hook_active = False
        self._mouse_hook_active = False
        self._low_level_hook = None
        self._hook_callback = None
        self._lock_start_time = 0.0

        try:
            self._BlockInput = user32.BlockInput
            self._BlockInput.argtypes = [ctypes.c_bool]
            self._BlockInput.restype = ctypes.c_bool
            self._windows_api_available = True
        except Exception:
            self._windows_api_available = False
            logger.warning("BlockInput API not available")

        self._keyboard_available = False
        self._mouse_available = False
        try:
            import keyboard
            self.keyboard = keyboard
            self._keyboard_available = True
        except ImportError:
            pass
        try:
            import mouse
            self.mouse = mouse
            self._mouse_available = True
        except ImportError:
            pass

        atexit.register(self.unlock)

    @property
    def is_locked(self) -> bool:
        return self._locked

    def lock(self) -> None:
        if self._locked:
            return
        self._locked = True
        self._lock_start_time = time.time()
        logger.info("🔒 HardLock ENABLED – all input blocked (including Win key, Alt+Tab)")

        # Always install low‑level keyboard hook to catch system keys
        self._install_low_level_hook()

        # Use BlockInput for general input blocking
        if self._windows_api_available:
            try:
                if self._BlockInput(True):
                    self._block_input_active = True
                    logger.info("BlockInput activated")
                else:
                    logger.warning("BlockInput failed – using fallback hooks")
                    self._apply_full_hooks()
            except Exception as e:
                logger.error(f"BlockInput error: {e}")
                self._apply_full_hooks()
        else:
            self._apply_full_hooks()

    def unlock(self) -> None:
        if not self._locked:
            return
        logger.info("Releasing HardLock...")

        # Uninstall low‑level hook
        self._uninstall_low_level_hook()

        if self._block_input_active:
            try:
                self._BlockInput(False)
            except:
                pass
            self._block_input_active = False

        if self._keyboard_hook_active and hasattr(self, 'keyboard'):
            try:
                self.keyboard.unhook_all()
            except:
                pass
            self._keyboard_hook_active = False

        if self._mouse_hook_active and hasattr(self, 'mouse'):
            try:
                self.mouse.unhook_all()
            except:
                pass
            self._mouse_hook_active = False

        try:
            user32.SystemParametersInfoW(0x97, 0, 0, 0)  # SPI_SETSCREENSAVERRUNNING
        except:
            pass

        self._locked = False
        logger.info("🔓 HardLock released – input restored")

    def force_unlock(self) -> None:
        logger.warning("Emergency unlock triggered")
        self.unlock()

    # ------------------ Low‑level keyboard hook ------------------
    def _install_low_level_hook(self) -> None:
        """Install a low‑level keyboard hook that suppresses Win key, Alt+Tab, Ctrl+Esc."""
        if self._low_level_hook is not None:
            return  # already installed

        # Define the callback
        def low_level_handler(nCode, wParam, lParam):
            if nCode >= 0:
                # lParam is a pointer to KBDLLHOOKSTRUCT
                kb = KBDLLHOOKSTRUCT.from_address(lParam)
                vk = kb.vkCode

                # Suppress Windows key (left and right)
                if vk in (VK_LWIN, VK_RWIN):
                    return 1  # block the key

                # Suppress Alt+Tab (Alt down + Tab)
                if vk == VK_TAB:
                    if user32.GetAsyncKeyState(VK_MENU) & 0x8000:
                        return 1

                # Suppress Ctrl+Esc (opens Start menu)
                if vk == VK_ESCAPE:
                    if user32.GetAsyncKeyState(VK_CONTROL) & 0x8000:
                        return 1

            # Pass through to next hook
            return user32.CallNextHookExW(None, nCode, wParam, lParam)

        # Keep a reference to the callback to prevent GC
        from ctypes import CFUNCTYPE, c_int
        self._hook_callback = CFUNCTYPE(c_int, c_int, wintypes.WPARAM, wintypes.LPARAM)(low_level_handler)

        # Install the hook
        self._low_level_hook = user32.SetWindowsHookExW(
            WH_KEYBOARD_LL,
            self._hook_callback,
            kernel32.GetModuleHandleW(None),
            0
        )

        if self._low_level_hook:
            logger.info("Low‑level keyboard hook installed (blocks Win, Alt+Tab, Ctrl+Esc)")
        else:
            logger.warning("Failed to install low‑level keyboard hook")

    def _uninstall_low_level_hook(self) -> None:
        """Uninstall the low‑level keyboard hook."""
        if self._low_level_hook:
            try:
                user32.UnhookWindowsHookEx(self._low_level_hook)
            except:
                pass
            self._low_level_hook = None
            self._hook_callback = None
            logger.info("Low‑level keyboard hook removed")

    # ------------------ Fallback hooks (keyboard/mouse) ------------------
    def _apply_full_hooks(self) -> None:
        """Apply additional fallback hooks using keyboard/mouse libraries."""
        logger.info("Applying fallback hooks – full input lockdown")

        if self._keyboard_available and hasattr(self, 'keyboard'):
            try:
                self.keyboard.hook(lambda e: False, suppress=True)
                self._keyboard_hook_active = True
                logger.info("Keyboard hook active")
            except Exception as e:
                logger.error(f"Keyboard hook failed: {e}")

        if self._mouse_available and hasattr(self, 'mouse'):
            try:
                self.mouse.hook(lambda e: False)
                self._mouse_hook_active = True
                logger.info("Mouse hook active")
            except Exception as e:
                logger.error(f"Mouse hook failed: {e}")

    # ------------------ Status ------------------
    def get_status(self) -> dict:
        return {
            "locked": self._locked,
            "block_input_active": self._block_input_active,
            "keyboard_hook_active": self._keyboard_hook_active,
            "mouse_hook_active": self._mouse_hook_active,
            "keyboard_available": self._keyboard_available,
            "mouse_available": self._mouse_available,
            "windows_api": self._windows_api_available,
            "lock_duration": time.time() - self._lock_start_time if self._locked else 0,
            "low_level_hook_installed": self._low_level_hook is not None,
>>>>>>> main
        }