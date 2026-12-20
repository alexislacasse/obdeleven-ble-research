# Firmware images

Third-party binaries, included so the emulators and tests can run. They are
**not** covered by this repository's MIT license and remain the property of
their respective owners. They are distributed here unmodified, for
interoperability research; if you are a rights holder and want them removed,
open an issue.

| File | What | Loaded at | SHA-256 |
|---|---|---|---|
| `gen2/OBDeleven_2nd_gen_App_FW_V29_RC1_Beta_Internal.hex` | 2nd-gen adapter application (STM32F105/107) | `0x08002000` | `7cd8ee4323bc28d27dd2680e1582535c52e3fb77815e135ef624ca242c6f6beb` |
| `gen3/ThirdGen-Application_Release_1.2.2_Hotfix_Public.hex` | 3rd-gen adapter application (STM32G0B1-class) | `0x08011000` | `778d642ed2fd3dcfa575b133c78c975dc2053c30a677f6f950a5a8a4ed22aa26` |
| `radio/bluespp-app-binaries_0.1.7.bauc` | BLE radio application, two bank images (BlueNRG-2) | `0x10064800` / `0x10072000` | `f56214ff3bfd2e7cf164f54f124534994d8c9612baa1baf37697d585cd1f2d62` |

The `.hex` files are Intel HEX. The emulators convert them to flat binaries in
`build/` on first use (`emu/hex2bin.py`). The radio image is not executed: its
behaviour was decompiled and re-implemented in Python (`emu/virtual_ble.py`).

The application images do not include the bootloaders that sit below them in
flash; the emulators start the applications directly.
